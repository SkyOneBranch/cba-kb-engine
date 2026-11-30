"""One-shot idempotent Data Plane refresh CLI & audit gate (REQ-252 P0-E3).

100% Python stdlib.
Assembles clean active staging (skipping historical *freeze*/REQ* archives),
promotes & clusters stories, applies social workbench & feed batches, bridges
and flattens collector-native nested stats/game_logs to PERS-*, rebuilds club
panorama cards + person cards + PUBLIC_SAFE static site for all configured
clubs, builds sharded & single bundles, runs deterministic cleanroom/stub/link/
media/tracking audits, and emits a redacted `refresh_receipt.json`.
"""
from __future__ import annotations

import csv
import fcntl
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
from tempfile import TemporaryDirectory
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .club_card_builder import build_club_panorama_card
from .club_sharding import build_sharded_bundle, refresh_attestation_key
from .common import atomic, publish_directory
from .demand_ledger import ingest_demand_receipts, normalize_demand_receipts
from .file_handoff import legacy_collector_digest, pin_snapshot, read_member, snapshot_paths, validate_originals, verified_snapshot
from .identity_links import EVIDENCE_RECEIPT, IdentityLinks, evidence_row_fingerprint, jsonl_bytes, jsonl_rows, original_verified
from .official_events import OfficialEvents
from .kc_visibility import project_bio_without_evidence_digests
from .mcp_tools import _normalize_and_bridge_stats_records, _parse_json_or_jsonl_bytes
from .person_card_builder import _build_candidate_pool, build_person_card
from .social_workbench import apply_social_workbench_csv, ingest_social_feed_batch
from .static_site_builder import _assert_no_redacted_links, build_multi_club_public_site
from .story_record import cluster_and_merge_stories, is_hollow_story_template
from .stub_hygiene import assert_no_synthetic_stubs

REFRESH_RECEIPT_SCHEMA = "cba-kb.instance-refresh-receipt.v1"

_FORBIDDEN_MEDIA_EXTS = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".mp3", ".wav", ".m4a", ".aac")
_FORBIDDEN_SECRET_NAMES = ("mcp_acl", ".credentials", "client_secret", "token.json")
_TRACKING_PATTERNS = ("xsec_token=", "utm_", "share_id=", "sec_uid=")
_BARE_PLAYER_RE = re.compile(r"(?:>|\s)PLAYER(?:<|\s|$)")


def _should_skip_source_rel(rel: str) -> bool:
    parts = PurePosixPath(rel.replace("\\", "/")).parts
    for p in parts[:-1]:
        low = p.lower()
        if "freeze" in low or low.startswith("req") or low in (".git", "__pycache__", ".credentials", "inbox", "raw"):
            return True
    name_low = parts[-1].lower()
    if any(name_low.endswith(ext) for ext in _FORBIDDEN_MEDIA_EXTS):
        return True
    if name_low.endswith(".shard-attestation-key") or any(kw in name_low for kw in _FORBIDDEN_SECRET_NAMES):
        return True
    return False


def _read_json_if_exists(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _promote_and_cluster_stories(staging: Path) -> int:
    story_files = [p for p in (staging / "story_records.jsonl", staging / "story_records.json") if p.is_file()]
    if not story_files:
        return 0
    raw_stories: List[Dict[str, Any]] = []
    for sf in story_files:
        raw_stories.extend(_parse_json_or_jsonl_bytes(sf.read_bytes()))

    promoted: List[Dict[str, Any]] = []
    for s in raw_stories:
        item = dict(s)
        status = str(item.get("review_status") or item.get("verification_status") or item.get("status") or "").strip().upper()
        if status == "SOURCED_CANDIDATE":
            has_anchor = bool(item.get("quote_anchors") or item.get("quote_anchor") or item.get("canonical_source"))
            hollow = any(is_hollow_story_template(item.get(k)) for k in ("title", "summary", "organization_summary"))
            if has_anchor and not hollow:
                item["review_status"] = "VERIFIED"
                if "verification_status" in item:
                    item["verification_status"] = "VERIFIED"
        promoted.append(item)

    clustered = cluster_and_merge_stories(promoted)
    out_jsonl = staging / "story_records.jsonl"
    atomic(out_jsonl, "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in clustered).encode("utf-8"))
    if (staging / "story_records.json").is_file() and staging / "story_records.json" != out_jsonl:
        (staging / "story_records.json").unlink()
    return len(clustered)


def _discover_configured_clubs(staging: Path, organizations: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    orgs_by_id: Dict[str, Dict[str, Any]] = {}
    for o in organizations:
        if isinstance(o, Mapping) and o.get("organization_id"):
            orgs_by_id[str(o["organization_id"]).strip()] = dict(o)

    discovered: List[Dict[str, Any]] = []
    clubs_dir = staging / "clubs"
    if clubs_dir.is_dir():
        for sub in sorted(clubs_dir.iterdir()):
            if not sub.is_dir():
                continue
            oid = sub.name
            pack_path = sub / "club_pack.json"
            ctx_path = sub / "club_context.json"
            prof = dict(orgs_by_id.get(oid) or {})
            if pack_path.is_file():
                pack = json.loads(pack_path.read_text(encoding="utf-8"))
                if isinstance(pack, Mapping):
                    prof.setdefault("organization_id", str(pack.get("organization_id") or oid))
                    prof.setdefault("canonical_name", str(pack.get("canonical_name") or oid))
                    prof.setdefault("short_name", str(pack.get("short_name") or pack.get("canonical_name") or oid))
            elif ctx_path.is_file():
                ctx = json.loads(ctx_path.read_text(encoding="utf-8"))
                if isinstance(ctx, Mapping):
                    prof.setdefault("organization_id", str(ctx.get("organization_id") or oid))
                    prof.setdefault("canonical_name", str(ctx.get("club_name") or oid))
                    prof.setdefault("short_name", str(ctx.get("club_name") or oid))
            else:
                prof.setdefault("organization_id", oid)
                prof.setdefault("canonical_name", oid)
                prof.setdefault("short_name", oid)
            discovered.append(prof)
    elif orgs_by_id:
        for oid in sorted(orgs_by_id):
            discovered.append(orgs_by_id[oid])
    return discovered


def _load_table_rows(staging: Path, json_names: Sequence[str], csv_globs: Sequence[str]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for name in json_names:
        p = staging / name
        if p.is_file():
            rows.extend(_parse_json_or_jsonl_bytes(p.read_bytes()))
    if not rows:
        for pat in csv_globs:
            for cp in sorted(staging.glob(pat)):
                if cp.is_file():
                    with cp.open("r", encoding="utf-8-sig", newline="") as fh:
                        rows.extend(dict(r) for r in csv.DictReader(fh))
    return rows


def _write_single_bundle_tarball(staging: Path, dest_tar: Path) -> str:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for path in sorted(staging.rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                rel = path.relative_to(staging).as_posix()
                data = path.read_bytes()
                ti = tarfile.TarInfo(name=rel)
                ti.size = len(data)
                ti.mtime = 0
                ti.uid = 0
                ti.gid = 0
                ti.mode = 0o644
                ti.type = tarfile.REGTYPE
                tf.addfile(ti, io.BytesIO(data))
    payload = buf.getvalue()
    dest_tar.parent.mkdir(parents=True, exist_ok=True)
    atomic(dest_tar, payload)
    return hashlib.sha256(payload).hexdigest()


def _run_deterministic_audits(
    *,
    staging: Path,
    public_site_dir: Path,
    shards_dir: Path,
    broken_links_total: int,
    reject_synthetic_stubs: bool,
) -> Dict[str, Any]:
    if reject_synthetic_stubs:
        assert_no_synthetic_stubs(staging, label="staging")
        assert_no_synthetic_stubs(public_site_dir, label="public_site")
        assert_no_synthetic_stubs(shards_dir, label="shards")

    for root in (staging, public_site_dir, shards_dir):
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            low = p.name.lower()
            if any(low.endswith(ext) for ext in _FORBIDDEN_MEDIA_EXTS):
                raise ValueError(f"AUDIT_FORBIDDEN_MEDIA_FILE:{p.name}")
            if any(kw in low for kw in _FORBIDDEN_SECRET_NAMES):
                raise ValueError(f"AUDIT_FORBIDDEN_SECRET_FILE:{p.name}")
            if low.endswith((".html", ".md", ".json", ".jsonl")):
                text = p.read_text(encoding="utf-8", errors="replace")
                text_low = text.lower()
                for tp in _TRACKING_PATTERNS:
                    if tp in text_low:
                        raise ValueError(f"AUDIT_TRACKING_PARAM_LEAK:{tp}@{p.name}")
                if low.endswith((".html", ".md")) and _BARE_PLAYER_RE.search(text):
                    raise ValueError(f"AUDIT_BARE_ENGLISH_PLAYER:{p.name}")
                if p.is_relative_to(public_site_dir) or p.is_relative_to(staging):
                    _assert_no_redacted_links(text, label=p.name)
                if (
                    p.is_relative_to(public_site_dir / "persons")
                    and low.endswith(".html")
                    and 'class="infobox"' not in text
                    and "<h2" not in text_low
                ):
                    raise ValueError(f"AUDIT_MINIMAL_PERSON_STUB:{p.name}")

    if broken_links_total > 0:
        raise ValueError(f"AUDIT_BROKEN_INTERNAL_LINKS:{broken_links_total}")

    return {
        "cleanroom_ok": True,
        "anti_stub_ok": bool(reject_synthetic_stubs),
        "broken_links": 0,
        "bare_english_player": 0,
        "tracking_params": 0,
        "audio_video_files": 0,
    }


def _verified_notices(staging: Path) -> tuple[IdentityLinks | None, list[dict]]:
    evidence_dir = staging / "evidence"
    inputs = {}
    if evidence_dir.is_dir():
        for relative in snapshot_paths(evidence_dir):
            inputs[f"evidence/{relative}"] = read_member(evidence_dir, relative)
    validate_originals(inputs)
    fingerprints = []
    for filename, field in (
        ("official_events.jsonl", "raw_sha256"), ("identity_links.jsonl", "evidence_sha256"),
        ("ruleset_versions.jsonl", "evidence_sha256"),
    ):
        path = staging / filename
        if not path.is_file():
            continue
        inputs[filename] = path.read_bytes()
        fingerprints.extend(
            evidence_row_fingerprint(row) for row in jsonl_rows(inputs[filename])
            if original_verified(inputs, row.get(field))
        )
    audit = staging / "identity_unmerge_ledger.jsonl"
    if audit.is_file():
        inputs[audit.name] = audit.read_bytes()
    if fingerprints:
        atomic(staging / EVIDENCE_RECEIPT, json.dumps(sorted(set(fingerprints))).encode())
    if evidence_dir.is_dir():
        shutil.rmtree(evidence_dir)
    links = IdentityLinks(inputs) if "identity_links.jsonl" in inputs or audit.name in inputs else None
    return links, OfficialEvents(inputs).select({}, "public")[0]


def _append_notices(card: dict, notices: list[dict]) -> None:
    if notices:
        lines = ["", "## 官方通告", ""]
        for notice in notices:
            summary = str(notice["summary"]).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
            summary = " ".join(summary.splitlines())
            url = notice["source_url"].replace("(", "%28").replace(")", "%29")
            lines.append(f'- {summary} [公告来源]({url})')
        card["markdown"] = card["markdown"].rstrip() + "\n" + "\n".join(lines) + "\n"
        payload = card["markdown"].encode("utf-8")
        card["card_sha256"] = hashlib.sha256(payload).hexdigest()
        if card.get("card_path"):
            atomic(Path(card["card_path"]), payload)


def refresh_instance_shards(
    instance_dir: Path | str,
    output_dir: Path | str,
    *,
    reject_synthetic_stubs: bool = True,
    build_single_bundle: bool = True,
    reference_year: int = 2026,
) -> Dict[str, Any]:
    """Build a complete replacement before updating the committed output."""
    inst = Path(instance_dir)
    out = Path(output_dir)
    if not inst.is_dir():
        raise ValueError("INSTANCE_DIR_NOT_FOUND")
    if inst.resolve() == out.resolve() or out.resolve() in inst.resolve().parents:
        raise ValueError("INVALID_REFRESH_OUTPUT")
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise ValueError("INVALID_REFRESH_OUTPUT")
    inst, out = pin_snapshot(inst.absolute()), out.resolve()
    if inst == out or inst in out.parents and (inst / "manifest.json").exists():
        raise ValueError("INVALID_REFRESH_OUTPUT")
    configured_key = os.environ.get("CBA_KB_SHARD_ATTESTATION_KEY_FILE")
    if configured_key and inst.resolve() in Path(configured_key).resolve().parents:
        raise ValueError("ATTESTATION_KEY_INSIDE_SOURCE")
    out.parent.mkdir(parents=True, exist_ok=True)
    lock_path = out.with_name(f".{out.name}.refresh-lock")
    descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        backup = out.with_name(f".{out.name}.previous-refresh")
        if backup.exists():
            if out.exists():
                shutil.rmtree(backup)
            else:
                backup.rename(out)
        with TemporaryDirectory(prefix=f".{out.name}.candidate-", dir=out.parent) as scratch:
            candidate = Path(scratch)
            result = _build_refresh_output(
                inst, candidate, previous=out,
                reject_synthetic_stubs=reject_synthetic_stubs,
                build_single_bundle=build_single_bundle, reference_year=reference_year,
                attestation_key=refresh_attestation_key(out, create=True),
            )
            publish_directory(candidate, out)
            return result


def _build_refresh_output(
    inst: Path,
    out: Path,
    *,
    previous: Path,
    attestation_key: bytes,
    reject_synthetic_stubs: bool,
    build_single_bundle: bool,
    reference_year: int,
) -> dict:
    paths = sorted(snapshot_paths(inst, exclude=(out, previous)))
    source_manifest, verified = verified_snapshot(inst, paths)

    def source_bytes(relative):
        return verified[relative] if source_manifest else read_member(inst, relative)

    legacy_name = "collector_shard_manifest.json"
    collector_manifest = legacy_collector_digest(source_bytes(legacy_name) if legacy_name in paths else None)
    demand_name = "demand_receipts.jsonl"
    previous_demand = previous / "staging" / demand_name
    normalized_receipts = None
    quarantine = {}
    old_receipts = (
        ingest_demand_receipts(normalize_demand_receipts(previous_demand.read_bytes()))[0]
        if previous_demand.is_file() else b""
    )
    if demand_name in paths:
        new_receipts, quarantine = ingest_demand_receipts(source_bytes(demand_name))
        normalized_receipts = normalize_demand_receipts(old_receipts + b"\n" + new_receipts)
    elif old_receipts:
        normalized_receipts = normalize_demand_receipts(old_receipts)

    staging = out / "staging"
    staging.mkdir(parents=True, exist_ok=True)

    # Copy only verified snapshot bytes. Inbox feeds use a private scratch directory.
    copied_files = 0
    feeds_dir = out / ".incoming-social-feeds"
    for rel in paths:
        if rel.startswith("inbox/social_feeds/"):
            target = feeds_dir / rel.removeprefix("inbox/social_feeds/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source_bytes(rel))
            continue
        if (
            rel in (EVIDENCE_RECEIPT, ".identity-links.lock", "manifest.json", "shard_manifest.json")
            or Path(rel).name.endswith(".refresh-lock") or _should_skip_source_rel(rel)
        ):
            continue
        dest = staging / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(normalized_receipts if rel == demand_name else source_bytes(rel))
        copied_files += 1

    if normalized_receipts is not None:
        atomic(staging / demand_name, normalized_receipts)

    audit_path = staging / "identity_unmerge_ledger.jsonl"
    previous_staging = previous / "staging"
    audits = []
    for path in (previous_staging / audit_path.name, audit_path):
        if path.is_file():
            audits.extend(jsonl_rows(path.read_bytes()))
    for path in (previous_staging / "identity_links.jsonl", staging / "identity_links.jsonl"):
        if path.is_file():
            audits.extend(
                row for row in jsonl_rows(path.read_bytes())
                if row.get("status") == "UNMERGED" or "operated_at" in row
            )
    if audits:
        unique = {evidence_row_fingerprint(row): row for row in audits}
        atomic(audit_path, jsonl_bytes(list(unique.values())))

    identity_links, notices = _verified_notices(staging)

    # 2. Story candidate promotion & clustering
    story_count = _promote_and_cluster_stories(staging)

    # 3. Social workbench & feed batch application
    wb_csv = staging / "social_accounts_workbench.csv"
    profiles_out = staging / "social_profiles.json"
    if wb_csv.is_file():
        apply_social_workbench_csv(wb_csv, output_path=profiles_out, reject_synthetic_stubs=reject_synthetic_stubs)
    if feeds_dir.is_dir():
        ingest_social_feed_batch(
            feeds_dir,
            output_posts_path=staging / "social_posts.jsonl",
            profiles_path=profiles_out if profiles_out.is_file() else None,
            reject_synthetic_stubs=reject_synthetic_stubs,
        )

        shutil.rmtree(feeds_dir)

    # 4. Deterministic season_stats & game_logs PERS-* bridge & flatten
    reg_doc = _read_json_if_exists(staging / "person_registry.json", {})
    persons = reg_doc.get("persons") if isinstance(reg_doc, dict) else (reg_doc if isinstance(reg_doc, list) else [])
    org_doc = _read_json_if_exists(staging / "organization_profiles.json", {})
    organizations = org_doc.get("organizations") if isinstance(org_doc, dict) else (org_doc if isinstance(org_doc, list) else [])

    raw_season_stats: List[Dict[str, Any]] = []
    for sf in sorted(staging.glob("season_stats*.json*")):
        raw_season_stats.extend(_parse_json_or_jsonl_bytes(sf.read_bytes()))
        sf.unlink()

    raw_game_logs: List[Dict[str, Any]] = []
    glogs_dir = staging / "game_logs"
    if glogs_dir.is_dir():
        for gf in sorted(glogs_dir.glob("*.json*")):
            raw_game_logs.extend(_parse_json_or_jsonl_bytes(gf.read_bytes()))
            gf.unlink()

    norm_season, norm_games = _normalize_and_bridge_stats_records(
        raw_season_stats, raw_game_logs, persons, organizations, identity_links
    )
    if norm_season:
        atomic(
            staging / "season_stats.jsonl",
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in norm_season).encode("utf-8"),
        )
    if norm_games:
        glogs_dir.mkdir(parents=True, exist_ok=True)
        atomic(
            glogs_dir / "game_logs.jsonl",
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in norm_games).encode("utf-8"),
        )

    # 5. Rebuild club panorama cards + full person cards + shared PUBLIC_SAFE static site
    clubs = _discover_configured_clubs(staging, organizations)
    checkpoint = _read_json_if_exists(staging / "operational_checkpoint.json", {})
    observed_until = str(checkpoint.get("observed_until") or "2026-11-28")
    target_season = str(checkpoint.get("target_season") or "2026-2027")
    stories = _parse_json_or_jsonl_bytes((staging / "story_records.jsonl").read_bytes()) if (staging / "story_records.jsonl").is_file() else []
    roster_ledger = _parse_json_or_jsonl_bytes((staging / "club_season_roster_ledger.jsonl").read_bytes()) if (staging / "club_season_roster_ledger.jsonl").is_file() else []
    master_rows = _load_table_rows(staging, ("master_rows.json", "master_rows.jsonl"), ("*注册权威总表*.csv", "master_rows.csv"))
    foreign_rows = _load_table_rows(staging, ("foreign_rows.json", "foreign_rows.jsonl"), ("*外籍球员注册*.csv", "foreign_rows.csv"))
    identity_registry = _read_json_if_exists(staging / "identity_registry.json", None)
    bio_profiles = _read_json_if_exists(staging / "person_bio_profiles.json", None) or _read_json_if_exists(staging / "bio_profiles.json", None)
    overseas_tenures = _load_table_rows(staging, ("overseas_tenures.json", "overseas_tenures.jsonl"), ())
    youth_tenures = _load_table_rows(staging, ("youth_national_tenures.json", "youth_national_tenures.jsonl"), ())
    staff_snapshots = _load_table_rows(staging, ("staff_snapshots.json", "staff_snapshots.jsonl"), ())
    social_profiles_doc = _read_json_if_exists(staging / "social_profiles.json", {})
    social_posts = _load_table_rows(staging, ("social_posts.jsonl", "social_posts.json"), ())

    cards_dir = out / "cards"
    public_site_root = out / "public_site"
    broken_links_total = 0
    club_ids: List[str] = []

    all_org_tokens: set[str] = set()
    club_tokens_by_oid: Dict[str, set[str]] = {}
    for org in clubs:
        oid = str(org.get("organization_id") or "").strip()
        if not oid:
            continue
        toks = {
            str(x).strip().casefold()
            for x in (oid, org.get("canonical_name"), org.get("short_name"), *(org.get("aliases") or ()))
            if x and str(x).strip()
        }
        club_tokens_by_oid[oid] = toks
        all_org_tokens.update(toks)

    end_year = int(target_season.split("-")[0])
    previous_season = f"{end_year - 1}-{end_year}"
    active_seasons = {target_season, previous_season}
    historic_uids_by_org = defaultdict(set)
    for row in roster_ledger:
        if row.get("season") == previous_season and row.get("person_uid"):
            historic_uids_by_org[row.get("organization_id")].add(row["person_uid"])
    retired = {
        person.get("person_uid") for person in persons if isinstance(person, Mapping)
        and (tenures := [row for row in person.get("role_tenures") or [] if isinstance(row, Mapping)])
        and all((row.get("season_end") or "") < previous_season and row.get("season_end") for row in tenures)
    }
    retired.difference_update(row.get("person_uid") for row in roster_ledger if row.get("season") in active_seasons)
    notices_by_person, notices_by_org = defaultdict(list), defaultdict(list)
    for notice in notices:
        for uid in notice["person_uids"]:
            notices_by_person[uid].append(notice)
        for oid in notice["organization_ids"]:
            notices_by_org[oid].append(notice)

    # Collect union of all person queries across person_registry, master_rows, foreign_rows, roster_ledger, staff_snapshots
    person_queries: List[str] = []
    seen_queries: set[str] = set()

    def _add_query(q: Any) -> None:
        sq = str(q or "").strip()
        # Rebuild previously published historical cards from current, audited inputs.
        old_page = previous / "public_site" / "persons" / f"{sq.lower()}.html"
        published = bool(re.fullmatch(r"PERS-[A-Za-z0-9-]+", sq) and old_page.is_file() and not old_page.is_symlink())
        if sq and (sq not in retired or published) and sq.casefold() not in seen_queries:
            seen_queries.add(sq.casefold())
            person_queries.append(sq)

    for p in persons:
        if isinstance(p, Mapping):
            _add_query(p.get("person_uid") or p.get("canonical_name"))
    for row in master_rows:
        if isinstance(row, Mapping):
            _add_query(row.get("player_uid") or row.get("player") or row.get("player_name"))
    for row in foreign_rows:
        if isinstance(row, Mapping):
            _add_query(row.get("player_uid") or row.get("player_zh") or row.get("player_en"))
    for row in roster_ledger:
        if isinstance(row, Mapping):
            _add_query(row.get("person_uid") or row.get("player_name") or row.get("canonical_name"))
    for row in staff_snapshots:
        if isinstance(row, Mapping):
            _add_query(row.get("person_uid") or row.get("person_name") or row.get("canonical_name"))

    all_person_cards: List[Dict[str, Any]] = []
    seen_built_keys: set[str] = set()
    unresolved_person_queries: List[Dict[str, str]] = []
    registry_query_set = {
        str(p.get("person_uid") or p.get("canonical_name") or "").strip().casefold()
        for p in persons
        if isinstance(p, Mapping) and (p.get("person_uid") or p.get("canonical_name"))
    }
    person_registry_arg = (
        dict(reg_doc)
        if isinstance(reg_doc, Mapping) and reg_doc.get("schema")
        else {"schema": "cba-kb.person-registry.v1", "persons": persons}
    )
    exact_candidates = defaultdict(list)
    for candidate in _build_candidate_pool(
        master_rows=master_rows, foreign_rows=foreign_rows, identity_registry=identity_registry,
        person_registry=person_registry_arg, season=target_season, roster_ledger=roster_ledger,
    ):
        uid = candidate.get("person_uid")
        if uid:
            exact_candidates[uid].append(candidate)
    registry_by_uid = {row.get("person_uid"): row for row in persons if isinstance(row, Mapping)}
    roster_by_person, roster_by_name = defaultdict(list), defaultdict(list)
    for row in roster_ledger:
        if row.get("person_uid"):
            roster_by_person[row["person_uid"]].append(row)
        else:
            name = str(row.get("player_name") or row.get("canonical_name") or "").strip().casefold()
            roster_by_name[name].append(row)

    for q in person_queries:
        candidates = exact_candidates.get(q, [])
        resolved = candidates[0] if q.startswith("PERS-") and len(candidates) == 1 else None
        local_registry, local_roster = person_registry_arg, roster_ledger
        if resolved is not None and q in registry_by_uid:
            local_registry = {**person_registry_arg, "persons": [registry_by_uid[q]]}
            name = str(resolved.get("player_name") or "").strip().casefold()
            local_roster = roster_by_person[q] + roster_by_name[name]
        pcard = build_person_card(
            q,
            season=target_season,
            master_rows=master_rows,
            foreign_rows=foreign_rows,
            identity_registry=identity_registry,
            season_stats_records=norm_season,
            game_stats_records=norm_games,
            person_registry=local_registry,
            story_records=stories,
            person_bio_profiles=bio_profiles if isinstance(bio_profiles, Mapping) else None,
            overseas_tenures=overseas_tenures or None,
            youth_national_tenures=youth_tenures or None,
            social_profiles=social_profiles_doc if social_profiles_doc else None,
            social_posts=social_posts or None,
            roster_ledger=local_roster or None,
            resolved_candidate=resolved,
            visibility="public_safe",
            card_style="wiki_v241",
            output_dir=cards_dir / "persons",
        )
        if pcard.get("status") != "BUILT":
            status_val = str(pcard.get("status") or "UNKNOWN")
            if q.casefold() in registry_query_set:
                raise ValueError(f"REFRESH_PERSON_CARD_BUILD_FAILED:{q}:{status_val}")
            unresolved_person_queries.append({"query": q, "status": status_val})
            continue
        dedup_key = str(pcard.get("person_uid") or pcard.get("person_name") or "").strip().casefold()
        if dedup_key and dedup_key in seen_built_keys:
            continue
        if dedup_key:
            seen_built_keys.add(dedup_key)
        _append_notices(pcard, notices_by_person.get(pcard.get("person_uid"), []))
        all_person_cards.append(pcard)

    club_entries: List[Dict[str, Any]] = []
    for org in clubs:
        oid = str(org.get("organization_id") or "").strip()
        cname = str(org.get("short_name") or org.get("canonical_name") or oid).strip()
        if not oid:
            continue
        club_ids.append(oid)
        club_card = build_club_panorama_card(
            cname,
            organization_profile=org,
            master_rows=master_rows,
            foreign_rows=foreign_rows,
            staff_snapshots=staff_snapshots,
            story_records=stories,
            roster_ledger=roster_ledger,
            visibility="public_safe",
            card_style="wiki_v241",
            person_registry=person_registry_arg,
            social_profiles=social_profiles_doc if social_profiles_doc else None,
            social_posts=social_posts or None,
            output_dir=cards_dir / oid,
            observed_until=observed_until,
        )
        _append_notices(club_card, notices_by_org.get(oid, []))
        org_tokens = club_tokens_by_oid[oid]
        departed_uids: set[str] = set()
        active_uids: set[str] = set()
        for row in roster_ledger:
            if not isinstance(row, Mapping):
                continue
            if str(row.get("season") or "").strip() != target_season:
                continue
            r_club_tokens = {
                str(row.get(k) or "").strip().casefold()
                for k in ("organization_id", "club", "organization_name")
                if row.get(k)
            }
            if not (r_club_tokens & org_tokens):
                continue
            r_uid = str(row.get("person_uid") or "").strip()
            if not r_uid:
                continue
            r_status = str(row.get("status") or "").strip().upper()
            r_mov = str(row.get("movement_category") or "").strip().upper()
            if r_status in {"DEPARTED_OR_TRANSFERRED", "DEPARTED", "WAIVED", "TRANSFERRED"} or r_mov in {
                "DEPARTED_OR_TRANSFERRED",
                "DEPARTED",
                "WAIVED",
                "TRANSFERRED",
            }:
                departed_uids.add(r_uid)
            elif r_status in {"ACTIVE", "RETAINED", "JOINED", "REGISTERED"}:
                active_uids.add(r_uid)

        for pcard in all_person_cards:
            puid = str(pcard.get("person_uid") or "").strip()
            if not puid or puid in departed_uids:
                continue
            reg_p = pcard.get("registration_profile") if isinstance(pcard.get("registration_profile"), Mapping) else {}
            p_sub = pcard.get("person") if isinstance(pcard.get("person"), Mapping) else {}
            cur_club = str(reg_p.get("current_club") or p_sub.get("current_club") or "").strip().casefold()
            if cur_club in org_tokens:
                active_uids.add(puid)

        club_entries.append({
            "club_card": club_card,
            "org_slug": oid.lower(),
            "active_person_uids": sorted(active_uids),
            "historical_person_uids": sorted(historic_uids_by_org[oid] - active_uids),
        })

    if club_entries:
        site_receipt = build_multi_club_public_site(
            club_entries=club_entries,
            person_cards=all_person_cards,
            output_dir=public_site_root,
            site_title="CBA-KB 公开百科门户",
            observed_until=observed_until,
            story_records=stories,
        )
        broken_links_total += int(site_receipt.get("broken_internal_links") or 0)

    # Card construction has already consumed the original biography provenance.
    for name in ("person_bio_profiles.json", "bio_profiles.json"):
        path = staging / name
        if path.is_file():
            bio = json.loads(path.read_bytes())
            projected = project_bio_without_evidence_digests(bio)
            if projected != bio:
                atomic(path, json.dumps(projected, ensure_ascii=False).encode("utf-8"))

    # 6. Build sharded bundle + optional single tarball
    shards_dir = out / "shards"
    build_sharded_bundle(
        staging, shards_dir, reject_synthetic_stubs=reject_synthetic_stubs, attestation_key=attestation_key,
    )
    single_sha: Optional[str] = None
    if build_single_bundle:
        single_sha = _write_single_bundle_tarball(staging, out / "instance_bundle.tar.gz")

    # 7. Deterministic audits (fail-closed)
    audit_summary = _run_deterministic_audits(
        staging=staging,
        public_site_dir=public_site_root,
        shards_dir=shards_dir,
        broken_links_total=broken_links_total,
        reject_synthetic_stubs=reject_synthetic_stubs,
    )

    # 8. Redacted refresh receipt
    receipt = {
        "schema": REFRESH_RECEIPT_SCHEMA,
        "release_id": str(checkpoint.get("release_id") or "unknown"),
        "observed_until": observed_until,
        "copied_files": copied_files,
        "story_count": story_count,
        "season_stats_count": len(norm_season),
        "game_logs_count": len(norm_games),
        "clubs": club_ids,
        "shard_manifest_sha256": hashlib.sha256((shards_dir / "shard_manifest.json").read_bytes()).hexdigest(),
        "single_bundle_sha256": single_sha,
        "audit_passed": True,
        "audits": audit_summary,
        "unresolved_person_queries": unresolved_person_queries,
        "reference_year": reference_year,
    }
    if source_manifest is not None:
        receipt["source_manifest_sha256"] = source_manifest
    if quarantine:
        receipt["demand_receipts_quarantined"] = quarantine
    if collector_manifest is not None:
        receipt["collector_manifest_sha256"] = collector_manifest
    atomic(
        out / "refresh_receipt.json",
        (json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return receipt
