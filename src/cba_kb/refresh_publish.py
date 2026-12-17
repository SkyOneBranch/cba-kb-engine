"""Content gates, durable refresh transactions, and shareable receipts."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from .common import _fsync_parent_dir, atomic, canonical_json_bytes
from .file_handoff import read_member, snapshot_paths
from .refresh_inputs import tree_hash, trusted_controls, _instant, _valid_id

PROTECTED_CLUBS = {"ORG-CBA-GUANGDONG", "ORG-CBA-SHENZHEN"}
RECEIPT = "refresh_receipt.json"
RECEIPT_SCHEMA = "cba-kb.instance-refresh-receipt.v2"
INVENTORY = "refresh_content_index.json"
REGISTRATIONS = "refresh_registration_state.json"


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def engine_sha():
    head = os.environ.get("CBA_KB_ENGINE_SHA")
    if not head:
        root = Path(__file__).resolve().parents[2]
        try:
            if (root / ".git").exists():
                head = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True,
                    check=True, timeout=5,
                ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    if not head or not re.fullmatch(r"[0-9a-f]{40}", head):
        return None
    return head


def read_json(path, default):
    return json.loads(read_member(path.parent, path.name)) if path.exists() or path.is_symlink() else default


def write_json(path, value):
    atomic(path, canonical_json_bytes(value, trailing_newline=True))


def digest_tree(root, *, omit_receipt=False):
    if not root.is_dir():
        return None
    return tree_hash({
        name: sha256(read_member(root, name)).hexdigest()
        for name in snapshot_paths(root)
        if (not omit_receipt or name != RECEIPT) and not name.endswith(".shard-attestation-key")
    })


def history_digest(history):
    if not history:
        return None
    hashes = sorted(item.digest() for item in history)
    return hashes[0] if len(hashes) == 1 else sha256(canonical_json_bytes(hashes)).hexdigest()


class _Page(HTMLParser):
    _BLOCK_TAGS = {
        "article", "aside", "br", "dd", "div", "dt", "footer", "h1", "h2", "h3", "h4",
        "h5", "h6", "header", "hr", "li", "main", "nav", "p", "section", "td", "th",
    }

    def __init__(self, text):
        super().__init__()
        self.links = set()
        self.text = []
        self._in_script = False
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        if tag in self._BLOCK_TAGS:
            self.text.append("\n")
        if tag in {"script", "style"}:
            self._in_script = True
        if tag in {"a", "link"}:
            self.links.update(value for name, value in attrs if name == "href" and value)

    def handle_endtag(self, tag):
        if tag in self._BLOCK_TAGS:
            self.text.append("\n")
        if tag in {"script", "style"}:
            self._in_script = False

    def handle_data(self, text):
        if not self._in_script:
            self.text.append(text)

    def contains(self, phrases, links):
        text = "".join(self.text)
        return all(phrase in text for phrase in phrases) and set(links) <= self.links


def site_pages(root):
    pages = {}
    broken = 0
    if not root.is_dir():
        return pages, broken
    resolved_root = root.resolve()
    for name in snapshot_paths(root):
        if not name.endswith(".html"):
            continue
        page = root / name
        parsed = _Page(read_member(root, name).decode("utf-8"))
        pages[name] = parsed
        for href in parsed.links:
            try:
                parts = urlsplit(href)
                if parts.scheme or parts.netloc or not parts.path:
                    continue
                path = unquote(parts.path)
                target = ((root / path.lstrip("/")) if path.startswith("/") else (page.parent / path)).resolve()
                if (not target.is_relative_to(resolved_root)
                        or not (target.is_file() or (target / "index.html").is_file())):
                    broken += 1
            except (ValueError, OSError):
                broken += 1
    return pages, broken


def story_inventory(stories, pages):
    result = {}
    for story in stories:
        orgs = set(story.get("organization_ids") or [])
        policy = story.get("visibility_policy") or {}
        source = story.get("canonical_source") or {}
        if not isinstance(policy, dict) or policy.get("public_export_allowed") is not True:
            continue
        if not isinstance(source, dict) or source.get("source_kind") == "unreferenced_encyclopedia":
            continue
        identifier, title = story.get("story_id"), story.get("title")
        if not identifier or not title:
            continue
        url = source.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            url = None
        for org in orgs:
            if not _valid_id(org):
                continue
            path = f"clubs/{org.lower()}/index.html"
            if path in pages:
                key = f"story:{identifier}:{path}"
                result[key] = dict(
                    path=path, phrases=[title], links=[url] if url else [], domain="story",
                    record_id=identifier, orgs=sorted(orgs), protected=bool(orgs & PROTECTED_CLUBS),
                )
        for person in story.get("participants") or []:
            uid = person.get("person_uid")
            if _valid_id(uid, "PERS-"):
                path = f"persons/{uid.lower()}.html"
                if path in pages:
                    result[f"story:{identifier}:{path}"] = dict(
                        path=path, phrases=[title], links=[], domain="story", record_id=identifier,
                        orgs=sorted(orgs), protected=bool(orgs & PROTECTED_CLUBS),
                    )
    return result


def portal_inventory(club_entries, person_cards, roster, notices, pages):
    """Record stable identities only where the corresponding public projection exists."""
    inventory = {}
    affiliations = defaultdict(set)
    for row in roster:
        if row.get("person_uid") and row.get("organization_id"):
            affiliations[row["person_uid"]].add(row["organization_id"])

    def add(path, domain, identity, orgs, *, phrases=(), links=()):
        page = pages.get(path)
        if not page or not identity or not (phrases or links) or not page.contains(phrases, links):
            return
        key = f"{domain}:{identity}:{path}"
        inventory[key] = dict(
            path=path, phrases=list(phrases), links=list(links), domain=domain,
            record_id=identity, orgs=sorted(orgs), protected=bool(PROTECTED_CLUBS.intersection(orgs)),
        )

    for entry in club_entries:
        card = entry["club_card"]
        org = card["organization_id"]
        path = f"clubs/{entry['org_slug']}/index.html"
        add(path, "club", org, {org}, phrases=[card["club_name"]])
        for season, kinds in card["roster_by_season"].items():
            for kind, rows in kinds.items():
                for row in rows:
                    identifier = row.get("person_uid") or row.get("player_uid") or row.get("record_key")
                    name = row.get("player") or row.get("player_name") or row.get("player_zh") or row.get("player_en")
                    if identifier and name:
                        key = registration_record_id(org, season, kind.upper(), identifier)
                        add(path, "registration", key, {org}, phrases=[season, name])
        for staff in card.get("coaching_staff", []):
            name = staff.get("person_name")
            if name:
                key = tuple(str(staff.get(field) or "") for field in ("season", "person_uid", "league_listed_role"))
                add(path, "staff", identifier_hash([org, *key, name if not key[1] else ""]), {org}, phrases=[name])
        for account in (card.get("social_section") or {}).get("accounts", []):
            url, identifier = account.get("clean_profile_url"), account.get("account_handle_or_id")
            if url and identifier:
                add(path, "social_account", identifier, {org}, links=[url])
        for post in (card.get("social_section") or {}).get("posts", []):
            url, identifier = post.get("clean_post_url"), post.get("post_id")
            if url and identifier:
                add(path, "social_post", identifier, {org}, links=[url])
        for ref in card.get("citations", []):
            url = ref.get("url")
            if not url:
                continue
            # Story, roster registration, and notice links are accounted for by their underlying domain keys.
            if any((story.get("canonical_source") or {}).get("url") == url
                   for story in card.get("projected_stories", []) if isinstance(story.get("canonical_source"), dict)):
                continue
            if any(
                row.get("source_url") == url
                for kinds in (card.get("roster_by_season") or {}).values()
                for rows in kinds.values()
                for row in rows
                if isinstance(row, dict)
            ):
                continue
            if any(notice.get("source_url") == url for notice in notices):
                continue
            add(path, "reference", identifier_hash(url), {org}, links=[url])

    for card in person_cards:
        uid = card.get("person_uid")
        if not _valid_id(uid, "PERS-"):
            continue
        orgs = affiliations[uid]
        for tenure in (card.get("person") or {}).get("role_tenures") or ():
            org = tenure.get("organization_id")
            if org:
                orgs.add(org)
        path = f"persons/{uid.lower()}.html"
        add(path, "person", uid, orgs, phrases=[card["person_name"]])
        career = card.get("career_season_stats") or {}
        for lane in ("regular_season_rows", "playoffs_rows", "unclassified_phase_rows"):
            for row in career.get(lane, []):
                season = row.get("season")
                if season:
                    identity = row.get("record_id") or identifier_hash([uid, lane, season, row.get("scope"), row.get("team_id") or row.get("team_name")])
                    add(path, "season_stats", identity, orgs, phrases=[season])
        bio = card.get("bio_profile") or {}
        for field in ("birth_place", "nationality", "position", "current_role"):
            if isinstance(bio.get(field), str) and bio[field]:
                add(path, "bio", f"{uid}:{field}", orgs, phrases=[bio[field]])

    for notice in notices:
        orgs = set(notice.get("organization_ids") or [])
        for org in orgs:
            if _valid_id(org, "ORG-"):
                path = f"clubs/{org.lower()}/index.html"
                add(path, "official_event", notice.get("event_id"), {org}, links=[notice["source_url"]])
    return inventory


def identifier_hash(value):
    return sha256(canonical_json_bytes(value)).hexdigest()


def registration_record_id(org, season, kind, uid):
    return identifier_hash([org, season, kind, uid])


def registration_anchoring_merges(club_entries, *, revoked_bridges=()):
    """Build deterministic old->new registration key migrations after identity anchoring or revocation."""
    revoked_uids_by_rk = defaultdict(set)
    for rev in revoked_bridges or ():
        if not isinstance(rev, dict):
            continue
        rk_val = str(rev.get("record_key") or "").strip()
        prev_uid = str(rev.get("target_uid") or rev.get("person_uid") or "").strip()
        if rk_val and prev_uid:
            revoked_uids_by_rk[rk_val].add(prev_uid)

    merges = []
    seen = set()
    for entry in club_entries or ():
        card = (entry or {}).get("club_card") or {}
        org = str(card.get("organization_id") or "").strip()
        if not org:
            continue
        for season, kinds in (card.get("roster_by_season") or {}).items():
            for kind, rows in (kinds or {}).items():
                kind_u = str(kind or "").upper()
                for row in rows or ():
                    if not isinstance(row, dict):
                        continue
                    name = row.get("player") or row.get("player_name") or row.get("player_zh") or row.get("player_en")
                    if not name:
                        continue
                    uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
                    rk = str(row.get("record_key") or "").strip()
                    if uid and rk and uid != rk:
                        old_id = registration_record_id(org, season, kind_u, rk)
                        new_id = registration_record_id(org, season, kind_u, uid)
                        pair = ("ANCHORED", old_id, new_id)
                        if old_id != new_id and pair not in seen:
                            seen.add(pair)
                            merges.append(
                                dict(
                                    disposition="ANCHORED",
                                    source_keys=[old_id],
                                    target_key=new_id,
                                    reason="TEN_YEAR_IDENTITY_ANCHORED",
                                )
                            )
                    elif not uid and rk and rk in revoked_uids_by_rk:
                        new_id = registration_record_id(org, season, kind_u, rk)
                        for prev_uid in sorted(revoked_uids_by_rk[rk]):
                            if prev_uid == rk:
                                continue
                            old_id = registration_record_id(org, season, kind_u, prev_uid)
                            pair = ("UNMERGED", old_id, new_id)
                            if old_id != new_id and pair not in seen:
                                seen.add(pair)
                                merges.append(
                                    dict(
                                        disposition="UNMERGED",
                                        source_keys=[old_id],
                                        target_key=new_id,
                                        reason="TEN_YEAR_IDENTITY_REVOKED",
                                    )
                                )
    return merges


def story_merges(raw, clustered):
    groups = defaultdict(list)
    for row in raw:
        if row.get("event_cluster_key") and row.get("story_id"):
            groups[row["event_cluster_key"]].append(row["story_id"])
    merges = []
    for row in clustered:
        cluster = row.get("event_cluster_key")
        keys = sorted(set(groups.get(cluster, [])))
        if len(keys) > 1:
            merges.append(dict(disposition="DEDUPED", source_keys=keys, target_key=row["story_id"],
                               reason="SAME_EVENT_CLUSTER"))
    return merges


def applies(operation, domain, record_id, orgs):
    op_domain = operation["domain"]
    domain_matches = (op_domain == domain) or (domain == "person" and op_domain == "persons")
    return (domain_matches and record_id == operation["record_id"]
            and operation["organization_id"] in orgs)


def audit_content(previous, inventory, pages, merges, revocations, disposals=(), *, legacy_inventory=None):
    old = read_json(previous / INVENTORY, legacy_inventory or {})
    rows = list(merges)
    merged_to = {key: record["target_key"] for record in merges for key in record["source_keys"]}
    for key, record in old.items():
        if not record["protected"]:
            continue
        identifier = record["record_id"]
        page = pages.get(record["path"])
        current = inventory.get(key)
        if any(applies(op, record["domain"], identifier, record["orgs"]) for op in revocations):
            disposition, reason, target = "RESTRICTED", "PUBLIC_RIGHTS_REVOKED", None
        elif operation := next((op for op in disposals if applies(
            op, record["domain"], identifier, record["orgs"]
        )), None):
            disposition, reason, target = "WITHDRAWN", operation.get("reason", "SOURCE_DELETED"), None
        elif current and page and page.contains(current["phrases"], current["links"]):
            disposition, reason, target = ("RETAINED", "SAME_RECORD", key) if record == current else (
                "UPDATED", "RENDERED_REVISION", key
            )
        elif (identifier in merged_to and any(
            r["record_id"] == merged_to[identifier] and r["path"] == record["path"]
            and page and page.contains(r["phrases"], r["links"]) for r in inventory.values()
        )):
            continue
        else:
            raise ValueError("PROTECTED_CONTENT_GAP")
        rows.append(dict(disposition=disposition, source_keys=[key], target_key=target, reason=reason))
    for key, record in inventory.items():
        if key not in old:
            rows.append(dict(disposition="ADDED", source_keys=[], target_key=key, reason="NEW_RECORD"))

    return rows


def persist_operations(path, source, filename, *, observed_until: str | None = None):
    data = read_json(path, {})
    now_instant = _instant(utc_now())
    cutoff_instant = now_instant
    if observed_until and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(observed_until)[:10]):
        horizon_instant = _instant(f"{str(observed_until)[:10]}T23:59:59+00:00")
        if horizon_instant > cutoff_instant:
            cutoff_instant = horizon_instant
    for row in trusted_controls(source, filename):
        schema = {"public_rights_revocations.jsonl": "cba-kb.public-rights-revocation.v1",
                  "source_deletions.jsonl": "cba-kb.source-deletion.v1"}[filename]
        if (row.get("schema") != schema or not _valid_id(row.get("operation_id"))
                or not _valid_id(row.get("organization_id"), "ORG-")
                or not isinstance(row.get("domain"), str) or not isinstance(row.get("record_id"), str)):
            raise ValueError("INVALID_REFRESH_CONTROL")
        if filename == "public_rights_revocations.jsonl":
            channels = row.get("channels")
            if (not isinstance(channels, list) or not channels
                    or any(channel not in ("public_site", "mcp_public") for channel in channels)):
                raise ValueError("INVALID_REFRESH_CONTROL")
        try:
            when = _instant(row["operated_at"])
        except (KeyError, ValueError):
            raise ValueError("INVALID_REFRESH_CONTROL") from None
        if when > cutoff_instant:
            continue
        operation = {key: row[key] for key in ("operation_id", "domain", "record_id", "organization_id")}
        operation["operated_at"] = when
        if filename == "public_rights_revocations.jsonl":
            operation["channels"] = sorted(set(channels))
        operation["authority_proof_sha256"] = row["raw_sha256"]
        existing = data.get(operation["operation_id"], operation)
        if existing != operation:
            raise ValueError("REFRESH_CONTROL_CONFLICT")
        data[operation["operation_id"]] = operation
    if data:
        write_json(path, data)
    return list(data.values())


class RefreshPublication:
    def __init__(self, target):
        self.target = target
        self.journal = target.with_name(f".{target.name}.refresh-transaction")
        self.restricted = target.with_name(f".{target.name}.restricted-refresh")
        self.recovery = self._recover()
        self.started = utc_now()
        self.run_id = uuid4().hex
        self.before = digest_tree(target, omit_receipt=True)
        prior = read_json(target / RECEIPT, {})
        if prior.get("schema") == RECEIPT_SCHEMA and prior.get("replacement", {}).get("stage") == "CONFIRMED":
            if prior.get("outputs", {}).get("readback_tree_sha256") != self.before:
                raise ValueError("PROTECTED_BASELINE_DIGEST_MISMATCH")

    def _recover(self):
        record = read_json(self.journal, {})
        if not record:
            return None
        current = digest_tree(self.target, omit_receipt=True)
        if current == record["candidate"]:
            outcome = "CANDIDATE_COMMITTED"
        elif current == record["previous"]:
            outcome = "PREVIOUS_RETAINED"
        else:
            raise ValueError("PUBLISH_RESULT_UNCONFIRMED")
        return dict(status="CONFIRMED", outcome=outcome, readback_tree_sha256=current)

    def previous(self):
        if self.target.is_dir():
            return self.target
        return self.restricted / "previous"

    def block_public(self):
        if not self.target.is_dir():
            return
        self.restricted.mkdir(mode=0o700, exist_ok=True)
        details = self.restricted.stat(follow_symlinks=False)
        if self.restricted.is_symlink() or details.st_uid != os.geteuid() or details.st_mode & 0o077:
            raise ValueError("PUBLIC_SCOPE_ISOLATION_FAILED")
        target = self.restricted / "previous"
        if target.exists() or target.is_symlink():
            raise ValueError("PUBLIC_SCOPE_ISOLATION_FAILED")
        self.target.rename(target)
        _fsync_parent_dir(self.restricted)
        _fsync_parent_dir(self.target.parent)
        self.before = None

    def publish(self, candidate, data, implementation, *, attestation_key=None):
        candidate_sha = digest_tree(candidate, omit_receipt=True)
        data["outputs"]["candidate_tree_sha256"] = candidate_sha
        write_json(candidate / RECEIPT, data)
        write_json(self.journal, {"previous": self.before, "candidate": candidate_sha, "run_id": self.run_id})
        try:
            implementation(candidate, self.target)
            readback = digest_tree(self.target, omit_receipt=True)
            if readback != candidate_sha:
                raise ValueError("PUBLISH_READBACK_MISMATCH")
            shards_dir = self.target / "shards"
            if (shards_dir / "shard_manifest.json").is_file():
                from .mcp_tools import KnowledgeDataset

                KnowledgeDataset.from_sharded_dir(shards_dir, attestation_key=attestation_key)
            data["outputs"]["readback_tree_sha256"] = readback
            data["replacement"]["stage"] = "CONFIRMED"
            data["utc_finished"] = utc_now()
            if isinstance(data.get("import_stages"), dict):
                data["import_stages"]["ACTIVATED"] = {
                    "status": "PASSED",
                    "passed": True,
                    "readback_verified": True,
                    "readback_tree_sha256": readback,
                    "shard_manifest_sha256": data.get("shard_manifest_sha256"),
                }
            write_json(self.target / RECEIPT, data)
            self.journal.unlink()
            _fsync_parent_dir(self.journal.parent)
        except Exception:
            raise ValueError("PUBLISH_RESULT_UNCONFIRMED") from None
        if self.restricted.is_dir() and not self.restricted.is_symlink():
            shutil.rmtree(self.restricted)
        return data


def receipt_fields(transaction, source, history, candidate, data, rows, tier_checks):
    previous_exists = transaction.before is not None
    history_sha = history_digest(history)
    outcomes = {
        key: {"status": "PENDING", "scope": "LOCAL_REFRESH", "reason": reason}
        for key, reason in {
            "engineering": "EXACT_HEAD_CI_PENDING", "file_contract": "PRODUCER_CONFIRMATION_PENDING",
            "real_import": "REAL_IMPORT_RECEIPT_REQUIRED", "content_fidelity": "PRIVATE_COMPARISON_REQUIRED",
            "production_deployment": "PRODUCTION_RECEIPT_REQUIRED", "data_coverage": "PRIVATE_COVERAGE_REQUIRED",
            "joint_e2e": "JOINT_RECEIPT_REQUIRED",
        }.items()
    }
    sha = engine_sha()
    return dict(data,
        schema=RECEIPT_SCHEMA, engine_sha=sha, engine_sha_reason=None if sha else "BUILD_SHA_NOT_CONFIGURED",
        contract_versions={"collector_snapshot": source.version}, run_id=transaction.run_id,
        utc_started=transaction.started, utc_finished=None, scope={"kind": "LOCAL_REFRESH"},
        inputs={
            "batch_id": source.batch_id, "source_manifest_sha256": source.manifest_sha,
            "collector_legacy_sha256": data.get("collector_manifest_sha256"),
            "source_tree_before_sha256": source.digest(), "source_tree_after_sha256": source.digest(),
            "prior_output_tree_sha256": transaction.before,
            "history_tree_sha256": history_sha, "history_tree_before_sha256": history_sha,
            "history_tree_after_sha256": history_sha, "history_reason": None if history else "NOT_PROVIDED",
        },
        outputs={
            "public_site_tree_sha256": digest_tree(candidate / "public_site"),
            "cards_tree_sha256": digest_tree(candidate / "cards"),
            "shard_manifest_sha256": data["shard_manifest_sha256"],
            "single_bundle_sha256": data["single_bundle_sha256"],
            "candidate_tree_sha256": None, "readback_tree_sha256": None,
        },
        security={"source_integrity": "PASS", "public_redaction": "PASS", "tier_checks": tier_checks},
        content={"disposition_counts": dict(Counter(row["disposition"] for row in rows)),
                 "broken_links": 0, "critical_gaps": 0},
        replacement={
            "status": "LOCAL_REPLACEMENT" if previous_exists else "CANDIDATE_ONLY",
            "reason": "LOCAL_BASELINE_VERIFIED" if previous_exists else "NO_PROTECTED_BASELINE",
            "entered_publish": True, "stage": "PUBLISH_STARTED", "recovery": transaction.recovery,
        },
        outcomes=outcomes,
        import_stages=data.get("import_stages"),
        unsupported_domains=data.get("unsupported_domains", []),
        noop_business_short_circuit=bool(data.get("noop_business_short_circuit", False)),
    )
