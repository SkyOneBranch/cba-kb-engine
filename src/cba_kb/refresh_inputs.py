"""Immutable refresh inputs, historical assembly, and Collector projections."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from hashlib import sha256
import csv
import io
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from .common import atomic, canonical_json_bytes
from .file_handoff import original_digest, read_member, snapshot_paths, verified_snapshot
from .identity_links import jsonl_bytes
from .mcp_tools import _parse_json_or_jsonl_bytes
from .social_workbench import clean_social_url_and_share_text

CONTROLS = {"coverage_scope.json", "public_rights_revocations.jsonl", "source_deletions.jsonl"}
COLLECTOR_ROWS = {"registration_roster.jsonl", "social_accounts.jsonl"}
_HISTORY_ARRAYS = {
    "organization_profiles.json": ("organizations", "organization_id"),
    "person_registry.json": ("persons", "person_uid"),
    "person_bio_profiles.json": ("profiles", "person_uid"),
    "bio_profiles.json": ("profiles", "person_uid"),
    "social_profiles.json": ("profiles", None),
}
_HISTORY_TABLES = {
    "club_season_roster_ledger", "master_rows", "foreign_rows", "registration_time_slices",
    "staff_snapshots", "team_staff_snapshots", "story_records", "official_events", "social_posts",
    "overseas_tenures", "person_overseas_tenures", "youth_national_tenures", "ruleset_versions",
    "identity_links", "identity_unmerge_ledger", "career_stats",
}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_SEASON = re.compile(r"(\d{4})-(\d{4})")
_CBA_HOSTS = {"cbaleague.com", "www.cbaleague.com", "server.cbaleague.com", "data-server.cbaleague.com"}


def tree_hash(index):
    return sha256(canonical_json_bytes(index)).hexdigest()


@dataclass(frozen=True)
class RefreshInput:
    path: Path
    files: dict[str, bytes]
    manifest_sha: str | None
    version: str
    batch_id: str | None

    def digest(self):
        return tree_hash({name: sha256(blob).hexdigest() for name, blob in self.files.items()})

    def assert_unchanged(self):
        names = sorted(snapshot_paths(self.path))
        if set(names) != self.files.keys() or any(
            read_member(self.path, name) != self.files[name] for name in names
        ):
            raise ValueError("REFRESH_INPUT_CHANGED")


def read_input(root):
    paths = sorted(snapshot_paths(root))
    manifest_sha, verified = verified_snapshot(root, paths)
    files = {name: verified[name] if name in verified else read_member(root, name) for name in paths}
    manifest = json.loads(files["manifest.json"]) if manifest_sha else {}
    return RefreshInput(
        root, files, manifest_sha,
        manifest.get("contract_version") or manifest.get("schema_version") or "legacy",
        manifest.get("batch_id"),
    )


def json_objects(blob, error):
    if blob is None:
        return []
    try:
        rows = [json.loads(line) for line in blob.splitlines() if line.strip()]
    except (ValueError, UnicodeError):
        raise ValueError(error) from None
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError(error)
    return rows


def _valid_id(value, prefix=""):
    return isinstance(value, str) and value.startswith(prefix) and _ID.fullmatch(value) is not None


def _valid_season(value):
    match = _SEASON.fullmatch(value) if isinstance(value, str) else None
    return bool(match and int(match[2]) == int(match[1]) + 1)


def _instant(value):
    if not isinstance(value, str):
        raise ValueError("INVALID_EFFECTIVE_TIME")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("INVALID_EFFECTIVE_TIME")
    return instant.astimezone(timezone.utc).isoformat()


def _registration_time(value):
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return date.fromisoformat(value).isoformat()
    return _instant(value)


def _same_registration_time(left, right):
    if left is None or right is None:
        return left == right
    return left == right or ((len(left) == 10 or len(right) == 10) and left[:10] == right[:10])


def _registration_order(row):
    return row.get("effective_at") or "", row.get("published_at") or ""


def _legacy_registration_time(row):
    try:
        return _registration_time(row.get("effective_at") or row.get("published_at") or row.get("known_time"))
    except ValueError:
        return None


def _url_host(value):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme == "https" and not url.username and not url.password and url.port in (None, 443):
            return url.hostname
    except ValueError:
        pass
    return None


def _authority(url, *, control=False):
    host = _url_host(url)
    if host is None:
        return False
    settings = os.environ.get("CBA_KB_REFRESH_AUTHORITY_HOSTS", "")
    configured = {part.strip().lower() for part in settings.split(",") if part.strip()}
    # .test is reserved for offline transport fixtures. It never grants trust
    # to an unconfigured production source.
    if configured:
        return host in configured
    if host.endswith(".test"):
        return True
    return not control and host in _CBA_HOSTS


def trusted_controls(source, name):
    blob = source.files.get(name)
    if blob is None or source.manifest_sha is None:
        return []
    code = "INVALID_REFRESH_CONTROL"
    if name == "coverage_scope.json":
        try:
            document = json.loads(blob)
            rows = document["scopes"]
            if document["schema"] != "cba-kb.coverage-scope.v1" or not isinstance(rows, list):
                raise ValueError(code)
        except (ValueError, KeyError, TypeError, UnicodeError):
            raise ValueError(code) from None
    else:
        rows = json_objects(blob, code)
    return [
        row for row in rows if isinstance(row, dict)
        and _authority(row.get("source_url"), control=True)
        and verified_evidence(source, row.get("raw_sha256"))
    ]


def verified_evidence(source, digest):
    return isinstance(digest, str) and any(
        original_digest(name) == digest and sha256(blob).hexdigest() == digest
        for name, blob in source.files.items() if name.startswith("evidence/")
    )


def _is_historical(name):
    path = Path(name)
    return (
        name in _HISTORY_ARRAYS or path.stem in _HISTORY_TABLES
        or path.name.startswith("season_stats") or "game_logs" in path.parts[:-1]
        or (path.parts[0] == "clubs" and path.name in {"club_pack.json", "club_context.json"})
        or (path.suffix == ".csv" and ("注册" in name or path.stem in {"master", "foreign_rows", "master_rows"}))
    )


def _array_values(doc, field):
    rows = doc.get(field, []) if isinstance(doc, dict) else doc
    if field == "profiles" and isinstance(rows, dict):
        return [dict(value, person_uid=value.get("person_uid") or key)
                for key, value in rows.items() if isinstance(value, dict)]
    return rows if isinstance(rows, list) else []


def _history_key(name, row, field):
    if field and row.get(field):
        return row[field]
    if name == "social_profiles.json":
        subject = row.get("organization_id") or row.get("person_uid")
        return (subject, row.get("platform"), row.get("account_handle_or_id") or row.get("clean_profile_url"))
    return canonical_json_bytes(row)


def _merge_array(name, old, new):
    field, key = _HISTORY_ARRAYS[name]
    rows = {}
    for doc in (json.loads(old), json.loads(new)):
        for row in _array_values(doc, field):
            if not isinstance(row, dict):
                continue
            identifier = _history_key(name, row, key)
            previous = rows.get(identifier, {})
            merged = {**previous, **row}
            for histories in ("record_links", "role_tenures", "aliases", "provider_player_ids", "linked_player_uids"):
                if histories in previous and histories in row:
                    members = {canonical_json_bytes(x): x for x in previous[histories] + row[histories]}
                    merged[histories] = list(members.values())
            rows[identifier] = merged
    doc = json.loads(new)
    return canonical_json_bytes({**(doc if isinstance(doc, dict) else {}), field: list(rows.values())})


def _row_key(name, row):
    path = Path(name)
    stem = path.stem
    if stem == "official_events":
        return (row.get("event_id"), row.get("revision_id")) if row.get("event_id") else None
    if stem == "social_posts":
        return (row.get("platform"), row.get("post_id")) if row.get("post_id") else None
    if stem == "story_records":
        return row.get("story_id")
    if stem in {"master_rows", "foreign_rows"}:
        return row.get("record_key")
    return row.get("record_id")


def _merge_csv(old, new):
    rows = {}
    columns = {}
    for blob in (old, new):
        reader = csv.DictReader(io.StringIO(blob.decode("utf-8-sig"), newline=""))
        for row in reader:
            if None in row:
                raise ValueError("INVALID_HISTORICAL_CSV")
            rows[row.get("record_key") or canonical_json_bytes(row)] = row
        columns.update(dict.fromkeys(reader.fieldnames or ()))
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=list(columns), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows.values())
    return stream.getvalue().encode("utf-8")


def assemble_business_files(latest, history, previous):
    """Keep previous business inputs and merge named domains from read-only roots."""
    files = {}
    for source in (*previous, *history, latest.files):
        for name, blob in source.items():
            if source is not latest.files and not _is_historical(name):
                continue
            old = files.get(name)
            if old is not None and old != blob and name in _HISTORY_ARRAYS:
                blob = _merge_array(name, old, blob)
            elif old is not None and old != blob and _is_historical(name) and Path(name).suffix == ".csv":
                blob = _merge_csv(old, blob)
            elif old is not None and old != blob and _is_historical(name) and Path(name).suffix in {".json", ".jsonl"}:
                if Path(name).name not in {"club_pack.json", "club_context.json"}:
                    existing = {}
                    for row in _parse_json_or_jsonl_bytes(old) + _parse_json_or_jsonl_bytes(blob):
                        existing[_row_key(name, row) or canonical_json_bytes(row)] = row
                    blob = (jsonl_bytes(list(existing.values())) if name.endswith(".jsonl")
                            else canonical_json_bytes(list(existing.values())))
            files[name] = blob
    grouped = defaultdict(list)
    for name, value in files.items():
        if Path(name).stem == "story_records":
            grouped["story_records.jsonl"].extend(_parse_json_or_jsonl_bytes(value))
    if grouped:
        for name in ("story_records.json", "story_records.jsonl"):
            files.pop(name, None)
        files["story_records.jsonl"] = jsonl_bytes(list({
            row.get("story_id") or canonical_json_bytes(row): row
            for row in grouped["story_records.jsonl"]
        }.values()))
    return files


def registration_rows(source, people, orgs, quarantine):
    owner_by_id = defaultdict(set)
    for uid, profile in people.items():
        ids = list(profile.get("provider_player_ids") or [])
        for link in profile.get("record_links") or []:
            key = link.get("record_key", "") if isinstance(link, dict) else ""
            if isinstance(key, str) and key.startswith("cba_player_id:") and link.get("link_status", "same") == "same":
                ids.append(key.partition(":")[2])
        for pid in ids:
            owner_by_id[str(pid)].add(uid)
    output = []
    for row in json_objects(source.files.get("registration_roster.jsonl"), "REGISTRATION_INPUT_INVALID"):
        uid, org = row.get("person_uid"), row.get("organization_id")
        pid = row.get("provider_player_id")
        if type(pid) not in (str, int):
            pid = None
        verified_owners = owner_by_id.get(str(pid), set())
        if not uid and len(verified_owners) == 1:
            uid = next(iter(verified_owners))
        if (not _valid_id(uid, "PERS-") or not _valid_id(org, "ORG-") or org not in orgs
                or (verified_owners and verified_owners != {uid})):
            quarantine["REGISTRATION_IDENTITY_OR_SCOPE"] += 1
            continue
        kind, season = row.get("registration_type"), row.get("season")
        role = str(row.get("role") or "").upper()
        name = row.get("canonical_name")
        if (kind not in {"DOMESTIC", "FOREIGN", "STAFF"} or not _valid_season(season)
                or not role or (kind == "STAFF") == (role == "PLAYER")
                or not isinstance(name, str) or not name.strip()):
            quarantine["REGISTRATION_FIELD_INVALID"] += 1
            continue
        try:
            published = _registration_time(row.get("published_at"))
            effective = _registration_time(row.get("effective_at")) or published
        except ValueError:
            quarantine["REGISTRATION_TIME_INVALID"] += 1
            continue
        status = str(row.get("status") or "REGISTERED").upper()
        if status not in {"ACTIVE", "REGISTERED", "CANCELLED", "CANCELED", "WAIVED", "TRANSFERRED", "DELETED"}:
            quarantine["REGISTRATION_STATUS_UNKNOWN"] += 1
            continue
        url = row.get("source_url")
        evidenced = verified_evidence(source, row.get("raw_sha256"))
        rights = row.get("rights")
        visible = row.get("visibility")
        public = evidenced and source.manifest_sha is not None and _authority(url) and (
            (isinstance(rights, dict) and rights.get("public_export_allowed") is True and visible == "public_safe")
            or ("rights" not in row and "visibility" not in row)
        )
        if not public:
            quarantine["REGISTRATION_PUBLIC_RIGHTS_UNVERIFIED"] += 1
        try:
            valid_to = _registration_time(row.get("valid_to"))
        except ValueError:
            quarantine["REGISTRATION_TIME_INVALID"] += 1
            continue
        if valid_to and (not effective or valid_to <= effective or _same_registration_time(valid_to, effective)):
            quarantine["REGISTRATION_INVALID_INTERVAL"] += 1
            continue
        if status not in {"REGISTERED", "ACTIVE"} and (not effective or not evidenced or not _authority(url)):
            quarantine["REGISTRATION_OPERATION_UNVERIFIED"] += 1
            continue
        output.append(dict(
            person_uid=uid, organization_id=org, season=season, role=role, registration_type=kind,
            canonical_name=name.strip(), source_url=url if _url_host(url) else None,
            effective_at=effective, published_at=published, valid_to=valid_to, status=status,
            public=public, producer_player_id=str(pid) if isinstance(pid, (str, int)) and pid else None,
            evidence_sha256=row.get("raw_sha256") if evidenced else None,
            record_id=row.get("record_id") if _valid_id(row.get("record_id")) else None,
        ))
    return output


def registration_scope(row):
    return tuple(row.get(k) for k in ("organization_id", "season", "role", "registration_type"))


def registration_key(row):
    return (*registration_scope(row), row.get("person_uid"))


def _calendar_cutoff(value):
    try:
        return _instant(value)
    except ValueError:
        return datetime.combine(date.fromisoformat(value), time.max, timezone.utc).isoformat()


def _staff_evidence_key(row):
    if (row.get("registration_type") != "STAFF" or row.get("status") not in {"REGISTERED", "ACTIVE"}
            or not row.get("public") or not row.get("evidence_sha256") or not row.get("source_url")):
        return None
    return canonical_json_bytes({key: value for key, value in row.items() if key != "person_uid"})


def _replayed_staff_assertions(old, incoming):
    identities = []
    for rows in (old, incoming):
        grouped = defaultdict(set)
        for row in rows:
            key = _staff_evidence_key(row)
            if key is not None:
                grouped[key].add(row["person_uid"])
        identities.append(grouped)
    previous, current = identities
    # The same singleton evidence can be replayed with a regenerated identifier.
    # Do not merge identity records or suppress two IDs asserted in the same batch.
    return {key for key, uids in current.items() if len(uids) == len(previous.get(key, ())) == 1
            and uids != previous[key]}


def registration_projection(old, incoming, legacy, scopes, observed_until, quarantine, identity_links=None):
    cutoff = _calendar_cutoff(observed_until)
    replayed = _replayed_staff_assertions(old, incoming)
    retained_staff = [row for row in old if _staff_evidence_key(row) in replayed]
    if replayed:
        quarantine["STAFF_ASSERTION_REPLAY"] += len(replayed)
        incoming = [row for row in incoming if _staff_evidence_key(row) not in replayed]
    facts = {canonical_json_bytes(row): row for row in [*old, *incoming]}
    blocked = {}
    for scope in scopes:
        if scope.get("domain") != "registration" or scope.get("status") != "AUTHORITATIVE_COMPLETE":
            continue
        try:
            until = _instant(scope.get("effective_at"))
        except ValueError:
            quarantine["COVERAGE_TIME_INVALID"] += 1
            continue
        if until > cutoff or not all(registration_scope(scope)):
            continue
        incoming_keys = {registration_key(row) for row in [*incoming, *retained_staff]
                         if row["public"] and (not row.get("effective_at") or row["effective_at"] <= until)}
        for row in [*old, *legacy]:
            key = registration_key(row)
            when = _legacy_registration_time(row)
            if (registration_scope(row) == registration_scope(scope) and key not in incoming_keys
                    and when and when <= until and (len(when) != 10 or when != until[:10])):
                closed = dict(row, status="CANCELLED", effective_at=until, published_at=until,
                              valid_to=None, reason="AUTHORITATIVE_ABSENCE")
                facts[canonical_json_bytes(closed)] = closed

    by_key = defaultdict(list)
    for row in facts.values():
        if all(value <= cutoff for value in _registration_order(row)):
            by_key[registration_key(row)].append(row)
    current = {}
    for key, revisions in by_key.items():
        newest = max(revisions, key=_registration_order)
        moment = newest.get("effective_at")
        latest = [row for row in revisions if
                  _same_registration_time(row.get("effective_at"), moment) and (
                      _registration_order(row) == _registration_order(newest)
                      or (moment and (len(moment) == 10 or len(row["effective_at"]) == 10))
                  )]
        allowed = [row for row in latest if row["status"] in {"REGISTERED", "ACTIVE"}]
        if any(row.get("reason") == "AUTHORITATIVE_ABSENCE" for row in latest):
            blocked[key] = "AUTHORITATIVE_ABSENCE"
            continue
        if len(allowed) != len(latest):
            if allowed:
                quarantine["REGISTRATION_CONFLICT"] += 1
                blocked[key] = "REGISTRATION_CONFLICT"
            else:
                reasons = {
                    row.get("reason") or ("SOURCE_DELETED" if row["status"] == "DELETED" else "REGISTRATION_CANCELLED")
                    for row in latest
                }
                blocked[key] = next(iter(reasons)) if len(reasons) == 1 else "REGISTRATION_CANCELLED"
            continue
        if len({(row["canonical_name"], row["public"]) for row in allowed}) != 1:
            quarantine["REGISTRATION_CONFLICT"] += 1
            blocked[key] = "REGISTRATION_CONFLICT"
            continue
        row = max(allowed, key=canonical_json_bytes)
        if row.get("valid_to") and row["valid_to"] <= cutoff:
            blocked[key] = "REGISTRATION_INTERVAL_ENDED"
        elif not row["public"]:
            # An untrusted revision may not erase an independently authorized assertion.
            valid = [prior for prior in revisions if prior["public"] and prior["status"] in {"REGISTERED", "ACTIVE"}
                     and (not prior.get("valid_to") or prior["valid_to"] > cutoff)]
            if valid:
                current[key] = max(valid, key=_registration_order)
            else:
                blocked[key] = "REGISTRATION_RIGHTS_UNVERIFIED"
        elif (identity_links and row.get("producer_player_id")
              and identity_links.manages("CBA_PLAYER_ID", row["producer_player_id"])
              and identity_links.lookup("CBA_PLAYER_ID", row["producer_player_id"]) != {row["person_uid"]}):
            blocked[key] = "IDENTITY_UNMERGED"
        else:
            current[key] = row
    positions = defaultdict(list)
    for key, row in current.items():
        positions[(row["season"], row["role"], row["person_uid"])].append(key)
    for keys in positions.values():
        newest = max(keys, key=lambda key: _registration_order(current[key]))
        when = current[newest]["effective_at"]
        tied = [key for key in keys if _same_registration_time(current[key]["effective_at"], when)]
        if len({key[0] for key in tied}) > 1:
            quarantine["REGISTRATION_CONFLICT"] += len(tied)
            tied = []
        for key in keys:
            if key not in tied:
                blocked[key] = "REGISTRATION_TRANSFERRED" if tied else "REGISTRATION_CONFLICT"
                del current[key]
    return list(facts.values()), current, blocked


def collector_accounts(source, orgs, people, quarantine):
    profiles = []
    for row in json_objects(source.files.get("social_accounts.jsonl"), "SOCIAL_ACCOUNTS_INPUT_INVALID"):
        if row.get("status") != "VERIFIED":
            quarantine["SOCIAL_SLOT_NOT_VERIFIED"] += 1
            continue
        org, person = row.get("organization_id"), row.get("person_uid")
        platform = {"DOUYIN": "DOUYIN", "XHS": "XIAOHONGSHU", "XIAOHONGSHU": "XIAOHONGSHU"}.get(row.get("platform"))
        url = clean_social_url_and_share_text(row.get("profile_url") or "")
        host = _url_host(url)
        rights = row.get("rights")
        has_rights = isinstance(rights, dict) and rights.get("public_export_allowed") is True
        operator = row.get("operator_type") if person else "CLUB_OFFICIAL_BLUE_V"
        correct_subject = ((not person and org in orgs and row.get("badge") == "OFFICIAL_CLUB_BLUE_V")
                           or (person in people and operator in {"ATHLETE_SELF", "COACH_SELF"}))
        try:
            verified_at = _instant(row.get("verified_at"))
        except ValueError:
            verified_at = None
        expected_hosts = {"DOUYIN": {"www.douyin.com", "douyin.com"},
                          "XIAOHONGSHU": {"www.xiaohongshu.com", "xiaohongshu.com"}}
        if (source.manifest_sha is None or not correct_subject or not has_rights or row.get("visibility") != "public_safe"
                or host not in expected_hosts.get(platform, ()) or not verified_at
                or not isinstance(row.get("platform_uid"), str) or not row["platform_uid"]
                or not verified_evidence(source, row.get("raw_sha256"))):
            quarantine["SOCIAL_PUBLIC_RIGHTS_OR_PROOF_UNVERIFIED"] += 1
            continue
        profiles.append(dict(
            person_uid=person or org, organization_id=org, platform=platform,
            account_handle_or_id=row["platform_uid"], clean_profile_url=url,
            verification_badge=row.get("badge") or "", operator_type=operator,
            account_status="HUMAN_VERIFIED", verification_source="COLLECTOR_VERIFIED",
            verified_at=verified_at,
        ))
    return profiles


def deduplicate_stats(rows, *, games=False, merges=None):
    dimensions = ("person_uid", "competition", "season")
    dimensions += (("game_id", "team_id") if games else ("match_type", "scope", "team_id"))
    dimensions += ("semantic_grain",)
    records = {}
    for row in rows:
        grain = tuple(row.get(name) for name in dimensions)
        identifier = row.get("record_id")
        if identifier:
            # IDs are only interchangeable within the same fact. Keep unresolved legacy keys.
            identity = grain if grain[0] else (row.get("player_name"), *grain[1:])
            key = ("record", identifier, identity)
        elif all(value is not None for value in grain):
            key = ("grain", grain)
        else:
            key = canonical_json_bytes(row)
        records[key] = row
    for key, row in list(records.items()):
        if (not isinstance(key, tuple) or key[0] != "record" or key not in records
                or not row.get("person_uid") or any(value is None for value in key[2])):
            continue
        target_id = row.get("supersedes_record_id")
        target_key = ("record", target_id, key[2])
        target = records.get(target_key) if target_id and target_id != key[1] else None
        if target:
            # Supersession cannot remove an unrelated or differently scoped historical fact.
            del records[target_key]
            if merges is not None:
                merges.append((target, row))
    return list(records.values())
