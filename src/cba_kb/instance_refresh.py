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
from datetime import datetime, timezone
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
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .canonical_projection import (
    AtomicContractGroup,
    CanonicalRegistrationFact,
    PublishedProjectionView,
    build_lineage_accounting_ledger,
    classify_person_age_status,
    display_role_zh,
    extract_atomic_contract_group,
    ingest_ten_year_domestic_corpus,
    is_minor_person,
    normalize_coach_role_code,
    normalize_registration_status_zh,
    validate_display_slot_value,
    validate_public_html_visible_text,
)
from .club_card_builder import build_club_panorama_card
from .club_sharding import (
    build_sharded_bundle, local_public_rights_generation, refresh_attestation_key, refresh_rights_path,
)
from .common import atomic, canonical_json_bytes, publish_directory
from .demand_ledger import ingest_demand_receipts, normalize_demand_receipts
from .file_handoff import legacy_collector_digest, pin_snapshot, read_member, snapshot_paths, validate_originals
from .identity_links import EVIDENCE_RECEIPT, IdentityLinks, evidence_row_fingerprint, jsonl_bytes, jsonl_rows, original_verified
from .official_events import OfficialEvents
from .kc_visibility import project_bio_without_evidence_digests
from .mcp_tools import (
    _normalize_and_bridge_stats_records, _parse_json_or_jsonl_bytes, project_public_stat_row,
    record_visible_to_tier, stat_visible_to_tier,
)
from .refresh_inputs import (
    COLLECTOR_ROWS, CONTROLS, OPERATIONAL_METADATA_FILES, _url_host, assemble_business_files, collector_accounts,
    deduplicate_stats, inspect_domain_admission, json_objects, read_input, registration_key, registration_projection,
    registration_rows, resolve_identity_merges, rewrite_rows_uid, tree_hash, trusted_controls, verified_evidence,
)
from .refresh_publish import (
    INVENTORY, RECEIPT, REGISTRATIONS, RefreshPublication, applies, audit_content, digest_tree, identifier_hash,
    persist_operations, portal_inventory, read_json, receipt_fields, registration_record_id, site_pages,
    story_inventory, story_merges, utc_now, write_json,
)
from .person_card_builder import _build_candidate_pool, build_person_card
from .social_workbench import apply_social_workbench_csv, ingest_social_feed_batch
from .static_site_builder import _assert_no_redacted_links, build_multi_club_public_site
from .story_record import cluster_and_merge_stories, is_hollow_story_template
from .stub_hygiene import assert_no_synthetic_stubs

_FORBIDDEN_MEDIA_EXTS = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".mp3", ".wav", ".m4a", ".aac")
_FORBIDDEN_SECRET_NAMES = ("mcp_acl", ".credentials", "client_secret", "token.json")
_TRACKING_PATTERNS = ("xsec_token=", "utm_", "share_id=", "sec_uid=")
_BARE_PLAYER_RE = re.compile(r"(?:>|\s)PLAYER(?:<|\s|$)")


def _should_skip_source_rel(rel: str | Path) -> bool:
    parts = PurePosixPath(str(rel).replace("\\", "/")).parts
    for p in parts[:-1]:
        low = p.lower()
        if "freeze" in low or low.startswith("req") or low in (
            ".git", "__pycache__", ".credentials", "inbox", "raw",
            "briefing", "briefing_state", "research_agent",
        ):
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


def _promote_and_cluster_stories(staging: Path) -> tuple[list, list]:
    story_files = [p for p in (staging / "story_records.jsonl", staging / "story_records.json") if p.is_file()]
    if not story_files:
        return [], []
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
    return clustered, story_merges(promoted, clustered)


def _discover_configured_clubs(staging: Path, organizations: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    orgs_by_id: Dict[str, Dict[str, Any]] = {}
    for o in organizations:
        if isinstance(o, Mapping) and o.get("organization_id"):
            orgs_by_id[str(o["organization_id"]).strip()] = dict(o)

    discovered: List[Dict[str, Any]] = []
    clubs_dir = staging / "clubs"
    if clubs_dir.is_dir():
        seen_oids: set[str] = set()
        for sub in sorted(clubs_dir.iterdir()):
            if not sub.is_dir():
                continue
            oid = sub.name
            seen_oids.add(oid)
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
        # Also include provisioned historical dissolved clubs (e.g. ORG-CBA-BAYI)
        # that do not have an active clubs/<oid>/ directory.
        for oid in sorted(orgs_by_id):
            if oid in seen_oids:
                continue
            org = orgs_by_id[oid]
            if str(org.get("status") or "").upper() == "HISTORICAL_DISSOLVED":
                discovered.append(org)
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
                    and 'class="wiki-infobox"' not in text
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


def _verified_notices(
    staging: Path,
    *,
    source: Any = None,
    history: Sequence[Any] = (),
) -> tuple[IdentityLinks | None, list[dict]]:
    evidence_dir = staging / "evidence"
    inputs = {}
    if evidence_dir.is_dir():
        for relative in snapshot_paths(evidence_dir):
            inputs[f"evidence/{relative}"] = read_member(evidence_dir, relative)
    validate_originals(inputs)

    collector_digests: set[str] = set()
    instance_digests: set[str] = set()
    for item in history:
        for rel in getattr(item, "files", {}) or {}:
            if rel.startswith("evidence/"):
                stem = Path(rel).stem.lower()
                if len(stem) == 64:
                    collector_digests.add(stem)
    if source is not None:
        is_collector_src = getattr(source, "manifest_sha", None) is not None
        target_set = collector_digests if is_collector_src else instance_digests
        for rel in getattr(source, "files", {}) or {}:
            if rel.startswith("evidence/"):
                stem = Path(rel).stem.lower()
                if len(stem) == 64:
                    target_set.add(stem)

    collector_raw_verified: list[str] = []
    instance_seed_verified: list[str] = []
    for filename, field in (
        ("official_events.jsonl", "raw_sha256"),
        ("identity_links.jsonl", "evidence_sha256"),
        ("ruleset_versions.jsonl", "evidence_sha256"),
    ):
        path = staging / filename
        if not path.is_file():
            continue
        inputs[filename] = path.read_bytes()
        for row in jsonl_rows(inputs[filename]):
            digest = str(row.get(field) or "").strip().lower()
            if original_verified(inputs, row.get(field)):
                fp = evidence_row_fingerprint(row)
                if digest in instance_digests and digest not in collector_digests:
                    instance_seed_verified.append(fp)
                else:
                    collector_raw_verified.append(fp)

    collector_raw_verified = sorted(set(collector_raw_verified))
    instance_seed_verified = sorted(set(instance_seed_verified) - set(collector_raw_verified))
    fingerprints = sorted(set(collector_raw_verified) | set(instance_seed_verified))
    if fingerprints:
        atomic(staging / EVIDENCE_RECEIPT, json.dumps(fingerprints).encode("utf-8"))
    attestation_doc = {
        "schema": "cba-kb.trusted-seed-attestation.v1",
        "collector_raw_verified": collector_raw_verified,
        "instance_seed_verified": instance_seed_verified,
        "total_verified": len(fingerprints),
    }
    atomic(
        staging / "trusted_seed_attestation.json",
        (json.dumps(attestation_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    if evidence_dir.is_dir():
        shutil.rmtree(evidence_dir)
    audit = staging / "identity_unmerge_ledger.jsonl"
    if audit.is_file():
        inputs[audit.name] = audit.read_bytes()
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


def _append_registration_sources(card, rows):
    sources = sorted({
        (row["season"], row["source_url"])
        for row in rows if row.get("collector_registration") and row.get("source_url")
    })
    if not sources:
        return
    lines = ["", "## 注册资料来源", ""]
    for season, url in sources:
        safe_url = url.replace("(", "%28").replace(")", "%29").replace("<", "%3C").replace(">", "%3E")
        lines.append(f"- [{season} 注册资料]({safe_url})")
    card["markdown"] = card["markdown"].rstrip() + "\n" + "\n".join(lines) + "\n"
    payload = card["markdown"].encode("utf-8")
    card["card_sha256"] = hashlib.sha256(payload).hexdigest()
    if card.get("card_path"):
        atomic(Path(card["card_path"]), payload)


def public_refresh_error(message):
    if re.fullmatch(r"[A-Z][A-Z0-9_]*(?::[0-9]+)?", message):
        return message
    code = message.split(":", 1)[0]
    return code if re.fullmatch(r"[A-Z][A-Z0-9_]+", code) else "REFRESH_INPUT_INVALID"


def _refresh_candidate_inputs(instance_dir, output_dir, history_dirs):
    out = Path(output_dir)
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise ValueError("INVALID_REFRESH_OUTPUT")
    out = out.resolve()
    source_paths = [Path(instance_dir).absolute(), *(Path(root).absolute() for root in history_dirs)]
    pinned = []
    admitted_roots = []
    for root in source_paths:
        resolved_root = root.resolve()
        if any(resolved_root.is_relative_to(other) or other.is_relative_to(resolved_root)
               for other in (out, *admitted_roots)):
            raise ValueError("REFRESH_INPUT_OUTPUT_OVERLAP")
        admitted_roots.append(resolved_root)
        source = pin_snapshot(root)
        resolved = source.resolve()
        if any(resolved.is_relative_to(other) or other.is_relative_to(resolved) for other in (out, *pinned)):
            raise ValueError("REFRESH_INPUT_OUTPUT_OVERLAP")
        configured_key = os.environ.get("CBA_KB_SHARD_ATTESTATION_KEY_FILE")
        if configured_key and Path(configured_key).resolve().is_relative_to(resolved):
            raise ValueError("ATTESTATION_KEY_INSIDE_SOURCE")
        pinned.append(resolved)
    return out, pinned


def _old_business(previous):
    staging = previous / "staging"
    if not staging.is_dir():
        return {}
    # A prior current snapshot is not an authorized historical event feed.
    return {name: read_member(staging, name) for name in snapshot_paths(staging)
            if Path(name).stem not in {"official_events", "identity_links", "ruleset_versions"}}


def _anchor_ten_year_registrations(
    master_rows: List[Dict[str, Any]],
    *,
    persons: List[Dict[str, Any]],
    roster_ledger: Sequence[Mapping[str, Any]],
    season_stats: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    organizations: Sequence[Mapping[str, Any]],
) -> int:
    """Three-tier deterministic cross-season registration anchoring.

    Tier 1: Same-(name, season, org_id) corroboration against season_stats / game_logs.
    Tier 2: Bidirectional same-club continuation & former_club transfer-chain propagation.
    Tier 3: Same-season same-name collision or uncorroborated island circuit breaker (stays None).
    """
    from .club_registry import ClubRegistry

    registry = ClubRegistry(organizations)
    persons_by_uid = {
        str(p.get("person_uid") or "").strip(): p
        for p in persons
        if isinstance(p, dict) and str(p.get("person_uid") or "").strip()
    }

    def _norm_nm(val: Any) -> str:
        return re.sub(r"[\s·•.\-_]+", "", str(val or "").strip()).casefold()

    def _start_yr(s: str) -> Optional[int]:
        m = re.match(r"^(\d{4})-", str(s or "").strip())
        return int(m.group(1)) if m else None

    def _canon_oid(tok: Any, season: str = "") -> str:
        raw = str(tok or "").strip()
        if not raw:
            return ""
        res = registry.resolve_strict(raw, season=season or None)
        if res.is_resolved and res.organization_id:
            return res.organization_id
        return ""

    # Detect same-season same-name collisions across ALL sources (Tier 3 circuit breaker)
    name_season_counts: Counter = Counter()
    uids_by_name_season: Dict[Tuple[str, str], set[str]] = defaultdict(set)
    for r in master_rows:
        if not isinstance(r, Mapping):
            continue
        nm = _norm_nm(r.get("player") or r.get("player_name"))
        ss = str(r.get("season") or "").strip()
        if nm and ss:
            name_season_counts[(nm, ss)] += 1
            uid = str(r.get("person_uid") or "").strip()
            if uid.startswith("PERS-"):
                uids_by_name_season[(nm, ss)].add(uid)

    # Build Tier 1 stats corroboration index: (norm_name, season, org_id) -> set(person_uid)
    stats_anchor_by_key: Dict[Tuple[str, str, str], set[str]] = defaultdict(set)
    stats_by_name_season: Dict[Tuple[str, str], set[Tuple[str, str]]] = defaultdict(set)
    for st in (*season_stats, *game_logs):
        if not isinstance(st, Mapping):
            continue
        uid = str(st.get("person_uid") or "").strip()
        if not uid.startswith("PERS-"):
            continue
        p_obj = persons_by_uid.get(uid)
        nm = _norm_nm(st.get("player_name") or (p_obj.get("canonical_name") if p_obj else ""))
        ss = str(st.get("season") or "").strip()
        oid = _canon_oid(st.get("organization_id") or st.get("club"), ss)
        if nm and ss:
            uids_by_name_season[(nm, ss)].add(uid)
        if nm and ss and oid:
            stats_anchor_by_key[(nm, ss, oid)].add(uid)
            stats_by_name_season[(nm, ss)].add((uid, oid))

    for rl in roster_ledger:
        if not isinstance(rl, Mapping):
            continue
        uid = str(rl.get("person_uid") or "").strip()
        if not uid.startswith("PERS-"):
            continue
        p_obj = persons_by_uid.get(uid)
        nm = _norm_nm(rl.get("canonical_name") or rl.get("player") or (p_obj.get("canonical_name") if p_obj else ""))
        ss = str(rl.get("season") or "").strip()
        if nm and ss:
            uids_by_name_season[(nm, ss)].add(uid)

    collided_keys = {k for k, cnt in name_season_counts.items() if cnt > 1} | {
        k for k, uids in uids_by_name_season.items() if len(uids) > 1
    }

    # Seed known_anchors: norm_name -> {season: set((person_uid, org_id))}
    known_anchors: Dict[str, Dict[str, set[Tuple[str, str]]]] = defaultdict(lambda: defaultdict(set))
    for (nm, ss), pairs in stats_by_name_season.items():
        if (nm, ss) not in collided_keys and len(pairs) == 1:
            known_anchors[nm][ss].update(pairs)
    for rl in roster_ledger:
        if not isinstance(rl, Mapping):
            continue
        uid = str(rl.get("person_uid") or "").strip()
        if not uid.startswith("PERS-"):
            continue
        p_obj = persons_by_uid.get(uid)
        nm = _norm_nm(rl.get("canonical_name") or rl.get("player") or (p_obj.get("canonical_name") if p_obj else ""))
        ss = str(rl.get("season") or "").strip()
        oid = _canon_oid(rl.get("organization_id") or rl.get("club"), ss)
        if nm and ss and oid and (nm, ss) not in collided_keys:
            known_anchors[nm][ss].add((uid, oid))

    # Index master_rows by (norm_name, season) for Tier 2 reverse former_club lookups
    rows_by_name_season: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for r in master_rows:
        if not isinstance(r, dict):
            continue
        nm = _norm_nm(r.get("player") or r.get("player_name"))
        ss = str(r.get("season") or "").strip()
        oid = _canon_oid(r.get("organization_id") or r.get("club_official"), ss)
        if oid and not r.get("organization_id"):
            r["organization_id"] = oid
        uid = str(r.get("person_uid") or "").strip()
        if uid.startswith("PERS-") and nm and ss and oid and (nm, ss) not in collided_keys:
            known_anchors[nm][ss].add((uid, oid))
        if nm and ss:
            rows_by_name_season[(nm, ss)].append(r)

    def _bind_row(r: Dict[str, Any], uid: str, tier: str) -> None:
        r["person_uid"] = uid
        r["player_uid"] = uid
        r["identity_track"] = "VERIFIED_PERS"
        r["anchoring_tier"] = tier

    newly_bound = 0
    # Tier 1 pass
    for r in master_rows:
        if not isinstance(r, dict):
            continue
        if str(r.get("person_uid") or "").strip().startswith("PERS-"):
            continue
        nm = _norm_nm(r.get("player") or r.get("player_name"))
        ss = str(r.get("season") or "").strip()
        if not nm or not ss or (nm, ss) in collided_keys:
            continue
        oid = _canon_oid(r.get("organization_id") or r.get("club_official"), ss)
        if not oid:
            continue
        cands = stats_anchor_by_key.get((nm, ss, oid), set())
        if len(cands) == 1:
            uid = next(iter(cands))
            _bind_row(r, uid, "CORROBORATED_BY_SEASON_STATS")
            known_anchors[nm][ss].add((uid, oid))
            newly_bound += 1

    # Tier 2 order-independent 2-phase candidate propagation:
    # Phase 1: collect all reachable UIDs per unbound row until fixed point (never bind mid-loop).
    # Phase 2: commit ONLY rows with exactly 1 reachable candidate UID.
    unbound_rows: List[Tuple[int, Dict[str, Any], str, str, int, str, str]] = []
    id_to_idx: Dict[int, int] = {}
    row_candidates: Dict[int, set[str]] = {}
    for idx, r in enumerate(master_rows):
        if not isinstance(r, dict):
            continue
        if str(r.get("person_uid") or "").strip().startswith("PERS-"):
            continue
        nm = _norm_nm(r.get("player") or r.get("player_name"))
        ss = str(r.get("season") or "").strip()
        yr = _start_yr(ss)
        if not nm or not ss or yr is None or (nm, ss) in collided_keys:
            continue
        oid = _canon_oid(r.get("organization_id") or r.get("club_official"), ss)
        if not oid:
            continue
        former_oid = _canon_oid(r.get("former_club_raw") or r.get("former_club"), ss)
        unbound_rows.append((idx, r, nm, ss, yr, oid, former_oid))
        id_to_idx[id(r)] = idx
        row_candidates[idx] = set()

    reachable_anchors: Dict[str, Dict[str, set[Tuple[str, str]]]] = defaultdict(lambda: defaultdict(set))
    for nm_k, ss_map in known_anchors.items():
        for ss_k, pairs_k in ss_map.items():
            reachable_anchors[nm_k][ss_k].update(pairs_k)

    for _ in range(15):
        changed = False
        for idx, r, nm, ss, yr, oid, former_oid in unbound_rows:
            matched_uids: set[str] = set()

            prev_ss = f"{yr - 1}-{yr}"
            if (nm, prev_ss) not in collided_keys:
                for prev_uid, prev_oid in reachable_anchors.get(nm, {}).get(prev_ss, set()):
                    if prev_oid == oid or (former_oid and former_oid == prev_oid):
                        matched_uids.add(prev_uid)

            next_ss = f"{yr + 1}-{yr + 2}"
            next_pairs = reachable_anchors.get(nm, {}).get(next_ss, set())
            if next_pairs and (nm, next_ss) not in collided_keys:
                next_rows = rows_by_name_season.get((nm, next_ss), [])
                for next_uid, next_oid in next_pairs:
                    if next_oid == oid:
                        matched_uids.add(next_uid)
                        continue
                    has_direct_former_match = any(
                        (
                            str(nr.get("person_uid") or "").strip() == next_uid
                            or next_uid in row_candidates.get(id_to_idx.get(id(nr), -1), ())
                        )
                        and _canon_oid(nr.get("organization_id") or nr.get("club_official"), next_ss) == next_oid
                        and _canon_oid(nr.get("former_club_raw") or nr.get("former_club"), next_ss) == oid
                        for nr in next_rows
                    )
                    if has_direct_former_match:
                        matched_uids.add(next_uid)

            new_uids = matched_uids - row_candidates[idx]
            if new_uids:
                row_candidates[idx].update(new_uids)
                for u in new_uids:
                    reachable_anchors[nm][ss].add((u, oid))
                changed = True
        if not changed:
            break

    for idx, r, nm, ss, _yr, oid, _former_oid in unbound_rows:
        cands = row_candidates[idx]
        if len(cands) == 1:
            uid = next(iter(cands))
            _bind_row(r, uid, "CORROBORATED_BY_TRANSFER_CHAIN")
            known_anchors[nm][ss].add((uid, oid))
            newly_bound += 1

    # Backfill role_tenures for newly anchored rows
    touched_uids: set[str] = set()
    for r in master_rows:
        if not isinstance(r, Mapping):
            continue
        uid = str(r.get("person_uid") or "").strip()
        if not uid.startswith("PERS-"):
            continue
        p_obj = persons_by_uid.get(uid)
        if p_obj is None:
            continue
        ss = str(r.get("season") or "").strip()
        oid = _canon_oid(r.get("organization_id") or r.get("club_official"), ss)
        if not ss or not oid:
            continue
        club_disp = str(r.get("club_official") or r.get("organization_name") or oid).strip()
        tenures = p_obj.setdefault("role_tenures", [])
        exists = False
        for t in tenures:
            if not isinstance(t, Mapping):
                continue
            t_raw_oid = str(t.get("organization_id") or "").strip()
            t_token = (
                t_raw_oid
                if t_raw_oid and t_raw_oid.upper() not in _PLACEHOLDER_OIDS
                else (t.get("organization_name") or t.get("club"))
            )
            if (
                _canon_oid(t_token, ss) == oid
                and str(t.get("season_start") or "") <= ss <= str(t.get("season_end") or t.get("season_start") or "")
            ):
                exists = True
                break
        if not exists:
            tenures.append(
                {
                    "organization_id": oid,
                    "organization_name": club_disp,
                    "club": club_disp,
                    "season_start": ss,
                    "season_end": ss,
                    "role": "PLAYER",
                    "display_status": str(r.get("display_status") or "注册完成"),
                }
            )
            touched_uids.add(uid)

    for uid in touched_uids:
        p_obj = persons_by_uid.get(uid)
        if p_obj is not None:
            _normalize_role_tenures(p_obj, organizations=organizations)
    return newly_bound


def _parse_iso_epoch(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _is_valid_ledger_dir(candidate: Path, out_resolved: Path) -> Optional[tuple[Path, Mapping[str, Any], float]]:
    if candidate.is_symlink() or not candidate.is_dir():
        return None
    try:
        cand_res = candidate.resolve(strict=True)
    except OSError:
        return None
    if cand_res == out_resolved or cand_res.is_relative_to(out_resolved) or out_resolved.is_relative_to(cand_res):
        return None

    staging_dir = cand_res / "staging"
    shards_dir = cand_res / "shards"
    if staging_dir.is_symlink() or shards_dir.is_symlink() or not staging_dir.is_dir() or not shards_dir.is_dir():
        return None
    try:
        staging_res = staging_dir.resolve(strict=True)
        shards_res = shards_dir.resolve(strict=True)
    except OSError:
        return None
    if not staging_res.is_relative_to(cand_res) or not shards_res.is_relative_to(cand_res):
        return None

    cp_path = staging_res / "operational_checkpoint.json"
    man_path = shards_res / "shard_manifest.json"
    if cp_path.is_symlink() or man_path.is_symlink() or not cp_path.is_file() or not man_path.is_file():
        return None
    try:
        if not cp_path.resolve(strict=True).is_relative_to(cand_res) or not man_path.resolve(strict=True).is_relative_to(cand_res):
            return None
    except OSError:
        return None

    for opt_name in (
        "changes_ledger.json",
        "story_records.jsonl",
        "master_rows.jsonl",
        "foreign_rows.jsonl",
        "official_events.jsonl",
        "season_stats.jsonl",
        "career_stats.json",
    ):
        opt_path = staging_res / opt_name
        if opt_path.exists() or opt_path.is_symlink():
            if opt_path.is_symlink() or not opt_path.is_file():
                return None
            try:
                if not opt_path.resolve(strict=True).is_relative_to(cand_res):
                    return None
            except OSError:
                return None

    try:
        cp_obj = json.loads(cp_path.read_text(encoding="utf-8"))
        man_obj = json.loads(man_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cp_obj, Mapping) or not isinstance(man_obj, Mapping):
        return None
    try:
        mtime = max(cand_res.stat().st_mtime, cp_path.stat().st_mtime, man_path.stat().st_mtime)
    except OSError:
        mtime = 0.0
    return cand_res, cp_obj, mtime


def _resolve_ledger_previous_dir(
    out: Path,
    tx_previous: Path,
    explicit_previous_dir: Optional[Path | str],
) -> Optional[Path]:
    if tx_previous.is_dir() and not tx_previous.is_symlink():
        return tx_previous
    out_resolved = out.resolve(strict=False)
    if explicit_previous_dir is not None:
        exp = Path(explicit_previous_dir)
        if exp.is_symlink():
            return None
        tx_dir = exp / ".Transactions"
        probes: List[Path] = []
        if not tx_dir.is_symlink():
            probes.append(tx_dir / "previous")
        probes.append(exp)
        for probe in probes:
            valid = _is_valid_ledger_dir(probe, out_resolved)
            if valid is not None:
                return valid[0]
        return None
    if not out.parent.is_dir():
        return None
    candidates: List[tuple[tuple[float, float, str], Path]] = []
    for entry in out.parent.iterdir():
        if not (entry.name.startswith("v2") and entry.name.endswith("_refresh_out")):
            continue
        valid = _is_valid_ledger_dir(entry, out_resolved)
        if valid is None:
            continue
        cand_res, cp_obj, mtime = valid
        freshness = cp_obj.get("freshness") if isinstance(cp_obj.get("freshness"), Mapping) else {}
        parsed_ts = _parse_iso_epoch(cp_obj.get("refreshed_at") or freshness.get("checked_at"))
        primary_ts = parsed_ts if parsed_ts is not None else mtime
        candidates.append(((primary_ts, mtime, entry.name), cand_res))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def refresh_instance_shards(
    instance_dir: Path | str,
    output_dir: Path | str,
    *,
    history_dirs: Sequence[Path | str] = (),
    previous_output_dir: Optional[Path | str] = None,
    reject_synthetic_stubs: bool = True,
    build_single_bundle: bool = True,
    reference_year: int = 2026,
    local_archive_viewer: bool = True,
    counter_baselines: Optional[Mapping[str, int]] = None,
    enforce_production_floors: bool = False,
) -> Dict[str, Any]:
    """Build, audit, and read back a complete local publication."""
    if not Path(instance_dir).is_dir():
        raise ValueError("INSTANCE_DIR_NOT_FOUND")
    out, paths = _refresh_candidate_inputs(instance_dir, output_dir, history_dirs)
    out.parent.mkdir(parents=True, exist_ok=True)
    lock_path = out.with_name(f".{out.name}.refresh-lock")
    descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(descriptor, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        transaction = RefreshPublication(out)
        blocked_scope = transaction.restricted.is_dir() and not out.is_dir()
        try:
            source = read_input(paths[0])
            source_observed_horizon = _resolve_authoritative_observed_until(source, (), out, {})
            revocations = persist_operations(
                refresh_rights_path(out), source, "public_rights_revocations.jsonl",
                observed_until=source_observed_horizon,
            )
            operation_ids = sorted(row["operation_id"] for row in revocations)
            if operation_ids and out.is_dir() and operation_ids != read_json(out / "refresh_applied_revocations.json", []):
                transaction.block_public()
                blocked_scope = True
            history = [read_input(root) for root in paths[1:]]
            deletions = persist_operations(
                out.with_name(f".{out.name}.refresh-deletions"), source, "source_deletions.jsonl",
                observed_until=source_observed_horizon,
            )
            previous = transaction.previous()
            ledger_previous = _resolve_ledger_previous_dir(out, previous, previous_output_dir)
            with TemporaryDirectory(prefix=f".{out.name}.candidate-", dir=out.parent) as scratch:
                candidate = Path(scratch)
                files = assemble_business_files(source, [item.files for item in history], [_old_business(previous)])
                key = refresh_attestation_key(out, create=True)
                result, rows, tier_checks = _build_refresh_output(
                    source, files, candidate, previous=previous, ledger_previous=ledger_previous, history=history,
                    public_rights_generation=local_public_rights_generation(out), revocations=revocations, deletions=deletions, reject_synthetic_stubs=reject_synthetic_stubs,
                    build_single_bundle=build_single_bundle, reference_year=reference_year, attestation_key=key,
                    local_archive_viewer=local_archive_viewer,
                    counter_baselines=counter_baselines,
                    enforce_production_floors=enforce_production_floors,
                )
                if operation_ids:
                    write_json(candidate / "refresh_applied_revocations.json", operation_ids)
                for item in [source, *history]:
                    item.assert_unchanged()
                receipt = receipt_fields(transaction, source, history, candidate, result, rows, tier_checks)
                return transaction.publish(candidate, receipt, publish_directory)
        except Exception as exc:
            if blocked_scope and not out.exists():
                raise ValueError("PUBLIC_SCOPE_BLOCKED") from None
            if isinstance(exc, json.JSONDecodeError):
                raise ValueError("REFRESH_JSON_INVALID") from None
            raise


def _legacy_registration(row):
    kind = row.get("registration_type")
    if kind not in {"DOMESTIC", "FOREIGN", "STAFF"}:
        category = str(row.get("movement_category") or "")
        kind = "FOREIGN" if "FOREIGN" in category or row.get("contract_type") == "外援" else "DOMESTIC"
    return dict(
        row, organization_id=row.get("organization_id") or row.get("club"),
        role=row.get("role") or "PLAYER", registration_type=kind,
        canonical_name=row.get("canonical_name") or row.get("player_name") or "",
        public=True,
    )


def _tenure_key(tenure):
    season = tenure.get("season")
    return (
        tenure.get("organization_id"), tenure.get("role"),
        tenure.get("season_start") or season, tenure.get("season_end") or season,
        tenure.get("valid_from"), tenure.get("valid_to"),
    )


def _parse_season_years(val: Any) -> tuple[int, int] | None:
    m = re.fullmatch(r"(\d{4})[-–](\d{4})", str(val or "").strip())
    if not m:
        return None
    y1, y2 = int(m.group(1)), int(m.group(2))
    return (y1, y2) if y2 >= y1 else None


def _merge_evidence_refs(existing: Sequence[Any], incoming: Sequence[Any]) -> list[Any]:
    merged: list[Any] = []
    seen: set[Any] = set()
    for ref in (*existing, *incoming):
        if isinstance(ref, Mapping):
            key: Any = (
                str(ref.get("source_url") or "").strip(),
                str(ref.get("label") or ref.get("source_title") or "").strip(),
                str(ref.get("source_kind") or "").strip(),
                tuple(sorted(str(x) for x in (ref.get("fields") or ()))),
            )
        else:
            key = str(ref)
        if key not in seen:
            seen.add(key)
            merged.append(ref)
    return merged


_PLACEHOLDER_OIDS = frozenset({"", "ORG-UNKNOWN", "UNKNOWN", "UNDECIDED"})


def _normalize_role_tenures(person, *, organizations: Optional[Sequence[Mapping[str, Any]]] = None):
    raw_tenures = person.get("role_tenures") or []
    if not raw_tenures:
        person["role_tenures"] = []
        return
    from .club_registry import ClubRegistry
    builtin_reg = ClubRegistry.builtin()
    registry = ClubRegistry(organizations=organizations) if organizations else builtin_reg

    def _resolve_token(tok: str, season_hint: Optional[str]) -> str:
        if not tok:
            return ""
        res = registry.resolve_strict(tok, season=season_hint)
        if res.status == "RESOLVED" and res.organization_id:
            return res.organization_id
        if registry is not builtin_reg:
            res_b = builtin_reg.resolve_strict(tok, season=season_hint)
            if res_b.status == "RESOLVED" and res_b.organization_id:
                return res_b.organization_id
        return ""

    grouped: dict[tuple[str, str, str], list[tuple[int, int, dict]]] = defaultdict(list)
    non_season: dict[Any, dict] = {}
    for row_idx, row in enumerate(raw_tenures):
        if not isinstance(row, Mapping):
            continue
        row_copy = dict(row)
        s_start = row_copy.get("season_start") or row_copy.get("season")
        s_end = row_copy.get("season_end") or row_copy.get("season") or s_start
        s_hint = str(s_start).strip() if s_start else None
        oid = str(row_copy.get("organization_id") or "").strip()
        if oid.upper() not in _PLACEHOLDER_OIDS:
            resolved = _resolve_token(oid, s_hint)
            if resolved:
                oid = resolved
                row_copy["organization_id"] = oid
        if oid.upper() in _PLACEHOLDER_OIDS:
            club_tok = str(row_copy.get("organization_name") or row_copy.get("club") or "").strip()
            resolved = _resolve_token(club_tok, s_hint)
            if resolved:
                oid = resolved
                row_copy["organization_id"] = oid
        role = str(row_copy.get("role") or "PLAYER").strip().upper()
        p1 = _parse_season_years(s_start)
        p2 = _parse_season_years(s_end)
        if oid and p1 is not None and p2 is not None and not row_copy.get("valid_from") and not row_copy.get("valid_to"):
            y_start = p1[0]
            y_end = max(p1[1], p2[1])
            raw_club_tok = str(row_copy.get("organization_name") or row_copy.get("club") or "").strip().casefold()
            if oid.upper() in _PLACEHOLDER_OIDS:
                sub_key = raw_club_tok if raw_club_tok else f"__unnamed_{row_idx}"
            else:
                sub_key = ""
            grouped[(oid, role, sub_key)].append((y_start, y_end, row_copy))
        else:
            key = _tenure_key(row_copy)
            if not all(key[:4]):
                key = evidence_row_fingerprint(row_copy)
            prev = non_season.get(key)
            if prev is None:
                non_season[key] = row_copy
            else:
                merged_refs = _merge_evidence_refs(prev.get("evidence_refs") or (), row_copy.get("evidence_refs") or ())
                combined = {**prev, **row_copy}
                if merged_refs:
                    combined["evidence_refs"] = merged_refs
                non_season[key] = combined

    # Absorb residual ORG-UNKNOWN tenures ONLY when club name strictly resolves to c_oid or matches c_name cleanly
    placeholder_keys = [k for k in grouped if k[0].upper() in _PLACEHOLDER_OIDS]
    for p_key in placeholder_keys:
        p_oid, p_role, _ = p_key
        remaining_items: list[tuple[int, int, dict]] = []
        for y_start, y_end, p_row in grouped[p_key]:
            p_raw_name = str(p_row.get("organization_name") or p_row.get("club") or "").strip()
            p_name = p_raw_name.casefold()
            p_season_hint = str(p_row.get("season_start") or p_row.get("season") or "").strip() or None
            p_resolved_oid = _resolve_token(p_raw_name, p_season_hint) if p_raw_name else ""
            absorbed = False
            for (c_oid, c_role, _), c_items in grouped.items():
                if c_oid.upper() in _PLACEHOLDER_OIDS or c_role != p_role:
                    continue
                for idx_c, (cy_start, cy_end, c_row) in enumerate(c_items):
                    if cy_start <= y_end and y_start <= cy_end:
                        c_name = str(c_row.get("organization_name") or c_row.get("club") or "").strip().casefold()
                        matches_concrete = bool(
                            (p_resolved_oid and p_resolved_oid == c_oid)
                            or (p_name and c_name and p_name == c_name)
                        )
                        if matches_concrete:
                            c_items[idx_c] = (
                                min(cy_start, y_start),
                                max(cy_end, y_end),
                                {
                                    **c_row,
                                    **(
                                        {"evidence_refs": _merge_evidence_refs(c_row.get("evidence_refs") or (), p_row.get("evidence_refs") or ())}
                                        if (c_row.get("evidence_refs") or p_row.get("evidence_refs"))
                                        else {}
                                    ),
                                },
                            )
                            absorbed = True
                            break
                if absorbed:
                    break
            if not absorbed:
                remaining_items.append((y_start, y_end, p_row))
        if remaining_items:
            grouped[p_key] = remaining_items
        else:
            del grouped[p_key]

    coalesced: list[dict] = []
    for (oid, role, _), items in grouped.items():
        items.sort(key=lambda x: (x[0], x[1]))
        cur_start, cur_end, cur_row = items[0]
        cur_refs = list(cur_row.get("evidence_refs") or ())
        for nxt_start, nxt_end, nxt_row in items[1:]:
            # Coalesce overlapping or consecutive seasons (e.g. 2025-2026 + 2026-2027 -> nxt_start == cur_end)
            if nxt_start <= cur_end:
                cur_end = max(cur_end, nxt_end)
                cur_refs = _merge_evidence_refs(cur_refs, nxt_row.get("evidence_refs") or ())
                for k, v in nxt_row.items():
                    if k not in ("season_start", "season_end", "season", "evidence_refs") and v is not None and not cur_row.get(k):
                        cur_row[k] = v
            else:
                cur_row["season_start"] = f"{cur_start}-{cur_start + 1}"
                cur_row["season_end"] = f"{cur_end - 1}-{cur_end}"
                if cur_refs:
                    cur_row["evidence_refs"] = cur_refs
                coalesced.append(cur_row)
                cur_start, cur_end, cur_row = nxt_start, nxt_end, nxt_row
                cur_refs = list(nxt_row.get("evidence_refs") or ())
        cur_row["season_start"] = f"{cur_start}-{cur_start + 1}"
        cur_row["season_end"] = f"{cur_end - 1}-{cur_end}"
        if cur_refs:
            cur_row["evidence_refs"] = cur_refs
        coalesced.append(cur_row)

    person["role_tenures"] = [*coalesced, *non_season.values()]


def _apply_collector_projection(
    source, history, out, previous, staging, observed_until, target_season, persons, clubs, ledger,
    master, foreign, staff, accounts, identity_links, quarantine, revocations, deletions,
    *, uid_remap: Mapping[str, str] = (), isolated_uids: set[str] = frozenset(),
    conflicts_out: list | None = None, dispositions_out: list | None = None,
    canonical_facts_out: list | None = None,
):
    people = {row["person_uid"]: row for row in persons if isinstance(row, dict) and row.get("person_uid")}
    orgs = {row["organization_id"]: row for row in clubs if row.get("organization_id")}
    prior = rewrite_rows_uid(read_json(previous / REGISTRATIONS, []), dict(uid_remap))
    transitions = []
    historical_rows = [
        row
        for item in history for row in registration_rows(item, people, orgs, quarantine, uid_remap=uid_remap)
        if row["person_uid"] not in isolated_uids
    ]
    incoming = [
        row
        for row in registration_rows(source, people, orgs, quarantine, uid_remap=uid_remap)
        if row["person_uid"] not in isolated_uids
    ]
    for reg_r in (*historical_rows, *incoming):
        for slot_key in (
            "canonical_name",
            "registration_stage",
            "registration_method",
            "contract_category",
            "contract_term_raw",
            "former_club_raw",
            "notice_deadline_raw",
            "registration_status_raw",
            "remarks",
        ):
            validate_display_slot_value(reg_r.get(slot_key), slot_name=f"registration.{slot_key}")
    coverage = trusted_controls(source, "coverage_scope.json")
    if "coverage_scope.json" in source.files and not coverage:
        quarantine["COVERAGE_PROOF_UNVERIFIED"] += 1
    reg_conflicts: list = conflicts_out if conflicts_out is not None else []
    reg_dispositions: list = dispositions_out if dispositions_out is not None else []
    if prior or historical_rows or incoming or coverage:
        legacy = [_legacy_registration(row) for row in ledger if not row.get("collector_registration")]
        facts, effective, inactive = registration_projection(
            prior + historical_rows, incoming, legacy, coverage, observed_until, quarantine, identity_links,
            conflicts_out=reg_conflicts, dispositions_out=reg_dispositions,
        )
        write_json(out / REGISTRATIONS, facts)
        # Build Canonical Fact Layer temporal facts (strictly preserving public visibility & revocation boundary)
        c_facts: list[dict] = []
        for idx_f, f_row in enumerate(facts):
            st_code, disp_st = normalize_registration_status_zh(
                f_row.get("status"), f_row.get("registration_status_raw"),
            )
            f_org = str(f_row.get("organization_id") or "")
            f_season = str(f_row.get("season") or "")
            f_kind = str(f_row.get("registration_type") or "DOMESTIC")
            f_uid = str(f_row.get("person_uid") or "")
            f_rec_id = f_row.get("record_id") or registration_record_id(f_org, f_season, f_kind, f_uid)
            is_revoked_or_deleted = any(
                applies(op, "registration", f_rec_id, (f_org,))
                or applies(op, "person", f_uid, (f_org,))
                or (str(op.get("domain") or "").lower() == "persons" and str(op.get("record_id") or "") == f_uid)
                for op in [*revocations, *deletions]
            )
            is_public_fact = bool(f_row.get("public")) and not is_revoked_or_deleted
            grp = extract_atomic_contract_group(f_row)
            cf = CanonicalRegistrationFact(
                fact_id=str(f_row.get("record_id") or f"FACT-{idx_f}-{f_uid}"),
                person_uid=f_uid,
                canonical_name=str(f_row.get("canonical_name") or ""),
                organization_id=f_org,
                season=f_season,
                role=str(f_row.get("role") or "PLAYER"),
                registration_type=f_kind,
                status_code=st_code,
                display_status=disp_st,
                published_at=f_row.get("published_at"),
                effective_at=f_row.get("effective_at"),
                valid_to=f_row.get("valid_to"),
                known_time=f_row.get("published_at") or f_row.get("effective_at"),
                contract=grp,
                visibility="public_safe" if is_public_fact else "internal_full",
                public_export_allowed=is_public_fact,
                evidence_refs=tuple(f_row.get("evidence_refs") or ([f_row["evidence_sha256"]] if f_row.get("evidence_sha256") else [])),
            )
            c_facts.append(cf.to_dict())
        if canonical_facts_out is not None:
            canonical_facts_out.extend(c_facts)
        write_json(out / "canonical_facts.json", {"schema": "cba-kb.canonical-facts.v1", "facts": c_facts})
        write_json(staging / "canonical_facts.json", {"schema": "cba-kb.canonical-facts.v1", "facts": c_facts})
        if reg_conflicts:
            conflict_doc = {"schema": "cba-kb.field-conflicts.v1", "conflicts": reg_conflicts}
            write_json(out / "field_conflicts.json", conflict_doc)
            write_json(staging / "field_conflicts.json", conflict_doc)
        for (org, season, _role, kind, uid), reason in inactive.items():
            if reason not in {"REGISTRATION_CONFLICT", "REGISTRATION_RIGHTS_UNVERIFIED"}:
                transitions.append(dict(domain="registration", record_id=registration_record_id(org, season, kind, uid),
                                        organization_id=org, reason=reason))
        managed_keys = set(effective) | set(inactive)
        ledger[:] = [row for row in legacy if registration_key(row) not in managed_keys]
        inactive_foreign_specs: list[tuple[str, str, str, str]] = []
        name_by_uid = {
            str(p.get("person_uid") or ""): str(p.get("canonical_name") or "").strip()
            for p in people.values()
            if isinstance(p, Mapping) and p.get("person_uid")
        }
        for f_fact in facts:
            if isinstance(f_fact, Mapping) and f_fact.get("person_uid") and f_fact.get("canonical_name"):
                name_by_uid.setdefault(str(f_fact["person_uid"]), str(f_fact["canonical_name"]).strip())
        for (i_org, i_season, _i_role, i_kind, i_uid), i_reason in inactive.items():
            if i_kind == "FOREIGN":
                inactive_foreign_specs.append((
                    str(i_org or ""),
                    str(i_season or ""),
                    str(i_uid or ""),
                    name_by_uid.get(str(i_uid or ""), "").casefold(),
                ))
        prior_foreign_len = len(foreign)

        def _matches_inactive_foreign(row: Mapping[str, Any]) -> bool:
            r_uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
            r_season = str(row.get("season") or "").strip()
            r_org = str(row.get("organization_id") or "").strip()
            if not r_org:
                r_club = str(row.get("club") or row.get("club_official") or "").strip()
                if r_club:
                    for o_id, o_obj in orgs.items():
                        c_names = {
                            str(x or "").strip()
                            for x in (o_obj.get("canonical_name"), o_obj.get("short_name"), *(o_obj.get("aliases") or ()))
                            if x
                        }
                        if r_club in c_names:
                            r_org = o_id
                            break
            if (r_org, r_season, row.get("role") or "PLAYER", "FOREIGN", r_uid) in managed_keys:
                return True
            r_name = str(
                row.get("player_zh") or row.get("player_name") or row.get("canonical_name") or ""
            ).strip().casefold()
            for i_org, i_season, i_uid, i_name in inactive_foreign_specs:
                if r_org == i_org and r_season == i_season:
                    if (r_uid and r_uid == i_uid) or (not r_uid and r_name and i_name and r_name == i_name):
                        return True
            return False

        foreign[:] = [row for row in foreign if not _matches_inactive_foreign(row)]
        foreign_dirty = len(foreign) != prior_foreign_len
        latest = {}
        for key, row in effective.items():
            uid = row["person_uid"]
            record_id = row.get("record_id") or registration_record_id(key[0], key[1], key[3], uid)
            if any(
                applies(op, "registration", record_id, (key[0],))
                or applies(op, "person", uid, (key[0],))
                or (str(op.get("domain") or "").lower() == "persons" and str(op.get("record_id") or "") == uid)
                for op in [*revocations, *deletions]
            ):
                transitions.append(dict(domain="registration",
                                        record_id=registration_record_id(key[0], key[1], key[3], uid),
                                        organization_id=key[0], reason="REGISTRATION_RESTRICTED_OR_DELETED"))
                continue
            org = orgs.get(row["organization_id"])
            if org is None:
                continue
            person = people.get(uid)
            if person is None:
                person = {"person_uid": uid, "canonical_name": row["canonical_name"], "status": "ACTIVE",
                          "aliases": [], "role_tenures": []}
                people[uid] = person
                persons.append(person)
            org_id, kind, role, season = (
                row["organization_id"], row["registration_type"], row["role"], row["season"],
            )
            canonical_club_label = org.get("canonical_name") or org.get("short_name") or org_id
            label = org.get("short_name") or canonical_club_label
            st_code, display_status = normalize_registration_status_zh(
                row.get("status"), row.get("registration_status_raw"),
            )
            data = {
                "person_uid": uid, "player_uid": uid, "organization_id": org_id, "club": canonical_club_label,
                "club_id": org_id, "club_official": canonical_club_label, "organization_name": canonical_club_label,
                "season": season, "role": role, "registration_type": kind,
                "source_url": row["source_url"], "published_at": row["published_at"],
                "effective_at": row["effective_at"], "known_time": row["published_at"],
                "registration_status": display_status,
                "registration_status_raw": row.get("registration_status_raw") or display_status,
                "display_status": display_status,
                "status_code": st_code,
                "registration_stage": row.get("registration_stage"),
                "registration_method": row.get("registration_method"),
                "contract_category": row.get("contract_category"),
                "contract_expires_on": row.get("contract_expires_on"),
                "contract_term_raw": row.get("contract_term_raw"),
                "former_club_raw": row.get("former_club_raw"),
                "notice_deadline_raw": row.get("notice_deadline_raw"),
                "remarks": row.get("remarks"),
                "field_states": dict(row.get("field_states")) if isinstance(row.get("field_states"), Mapping) else {},
                "source_priority": row.get("source_priority", 100),
                "collector_registration": True,
            }
            ledger.append(dict(
                data, status="ACTIVE", player_name=row["canonical_name"],
                movement_category="FOREIGN_REGISTERED" if kind == "FOREIGN" else "REGISTERED",
            ))
            if kind == "STAFF":
                role_zh = display_role_zh(role)
                staff.append(dict(data, person_name=row["canonical_name"], role=role, listed_role_raw=role_zh))
            elif kind == "FOREIGN":
                f_row_proj = dict(data, player_zh=row["canonical_name"])
                for _fk_opt in ("player_en", "position", "jersey_number", "nationality", "birth_year"):
                    if row.get(_fk_opt) is not None and str(row.get(_fk_opt)).strip():
                        f_row_proj[_fk_opt] = row[_fk_opt]
                if "player_en" in f_row_proj:
                    from .canonical_projection import clean_foreign_english_name

                    f_row_proj["player_en"] = clean_foreign_english_name(
                        f_row_proj["player_en"], zh_name=row["canonical_name"]
                    )
                foreign.append(f_row_proj)
                foreign_dirty = True
            else:
                master.append(dict(data, player=row["canonical_name"]))
            if season == target_season:
                latest[uid] = canonical_club_label
            tenures = person.setdefault("role_tenures", [])
            tenure = {
                "organization_id": org_id, "organization_name": canonical_club_label, "role": role,
                "season_start": season, "season_end": season,
                "display_status": display_status,
                "contract_category": row.get("contract_category"),
                "contract_expires_on": row.get("contract_expires_on"),
            }
            tenure_key = _tenure_key(tenure)
            if not any(_tenure_key(existing) == tenure_key for existing in tenures):
                tenures.append(tenure)
        for (i_org, i_season, i_role, i_kind, i_uid), reason in inactive.items():
            if i_kind == "FOREIGN":
                ledger.append({
                    "person_uid": i_uid,
                    "player_uid": i_uid,
                    "organization_id": i_org,
                    "season": i_season,
                    "role": i_role,
                    "registration_type": "FOREIGN",
                    "player_name": name_by_uid.get(str(i_uid or ""), ""),
                    "status": "CANCELLED" if reason == "REGISTRATION_CANCELLED" else "DEPARTED",
                    "display_status": "取消注册" if reason == "REGISTRATION_CANCELLED" else "离队",
                    "movement_category": "REGISTRATION_CANCELLED" if reason == "REGISTRATION_CANCELLED" else "DEPARTED_OR_TRANSFERRED",
                    "collector_registration": True,
                })
        for row in legacy:
            key = registration_key(row)
            if key in inactive:
                reason = inactive[key]
                if reason == "REGISTRATION_CANCELLED":
                    ledger.append(dict(
                        row, status="CANCELLED", display_status="取消注册",
                        registration_status="取消注册", movement_category="REGISTRATION_CANCELLED",
                    ))
                else:
                    ledger.append(dict(row, status="DEPARTED", movement_category="DEPARTED_OR_TRANSFERRED"))
        managed = {row["person_uid"] for row in facts}
        for uid in managed & people.keys():
            person = people[uid]
            person["current_club"] = latest.get(uid)
            _normalize_role_tenures(person, organizations=clubs)
        atomic(staging / "club_season_roster_ledger.jsonl", jsonl_bytes(ledger))
        if foreign_dirty or (staging / "foreign_rows.jsonl").is_file():
            atomic(staging / "foreign_rows.jsonl", jsonl_bytes(foreign))
        registry = _read_json_if_exists(staging / "person_registry.json", {})
        write_json(staging / "person_registry.json", {
            **(registry if isinstance(registry, dict) else {"schema": "cba-kb.person-registry.v1"}),
            "persons": persons,
        })
    else:
        managed = set()

    if not isinstance(accounts, dict):
        return managed, transitions
    provided = [
        {**row, "person_uid": uid_remap.get(row["person_uid"], row["person_uid"])}
        for item in [*history, source]
        for row in collector_accounts(item, orgs, people, quarantine, require_manifest=(item is source))
    ]
    if provided or revocations or deletions:
        def account_key(row):
            return (row.get("person_uid") or row.get("organization_id"), row.get("platform"),
                    row.get("account_handle_or_id"))
        profiles = {account_key(row): row for row in [*accounts.get("profiles", []), *provided]}
        accounts["profiles"] = [row for row in profiles.values() if not any(
            applies(op, "social_account", row.get("account_handle_or_id"),
                    (row.get("organization_id"), row.get("person_uid")))
            for op in [*revocations, *deletions]
        )]
        accounts.setdefault("schema", "cba-kb.social-profiles.v1")
        write_json(staging / "social_profiles.json", accounts)
    return managed, transitions


def _apply_staff_projection(staging, clubs, snapshots, *, extra_inputs=()):
    org_ids = {str(org.get("cba_team_id")): org["organization_id"] for org in clubs if org.get("cba_team_id")}
    normalized = {}
    for row in snapshots + _load_table_rows(staging, ("team_staff_snapshots.jsonl",), ()):
        org = row.get("organization_id") or org_ids.get(str(row.get("team_id")))
        if not org or not row.get("season"):
            continue
        members = row.get("staff") if isinstance(row.get("staff"), list) else [row]
        for member in members:
            if not isinstance(member, dict):
                continue
            name = member.get("person_name") or member.get("name")
            role = member.get("listed_role_raw") or member.get("role")
            if not name or not role:
                continue
            role_code = normalize_coach_role_code(role)
            role_zh = display_role_zh(role_code)
            key = (org, row["season"], member.get("person_uid") or name, role_code)
            normalized[key] = dict(member, person_name=name, organization_id=org, season=row["season"],
                                   role=role_code, listed_role_raw=role_zh, league_listed_role=role_zh,
                                   source_url=member.get("source_url") or row.get("source_url"))
    snapshots[:] = list(normalized.values())
    facets = _read_json_if_exists(staging / "coach_role_facets.json", {})
    if not isinstance(facets, dict):
        facets = {}
    by_club = facets.setdefault("clubs", {})

    def _non_empty_val(v: Any) -> bool:
        s = str(v or "").strip()
        return bool(s) and s.upper() != "OBSERVED_EMPTY"

    def _merge_facet_entry(base_row: Mapping[str, Any], incoming_row: Mapping[str, Any]) -> Dict[str, Any]:
        b_uid = str(base_row.get("person_uid") or "").strip()
        i_uid = str(incoming_row.get("person_uid") or "").strip()
        if b_uid and i_uid and b_uid != i_uid:
            raise ValueError(f"CONFLICTING_STAFF_PERSON_UID:{b_uid}!={i_uid}")
        merged = dict(base_row)
        for k, v in incoming_row.items():
            if v is not None and (not isinstance(v, str) or _non_empty_val(v)):
                merged[k] = v
        # Never let an incoming projection wipe out institutional discrepancy or club appointment fields
        for keep_k in (
            "person_uid",
            "league_listed_role",
            "club_appointed_role",
            "gameday_acting_role",
            "discrepancy_code",
            "discrepancy_explanation",
            "evidence_refs",
        ):
            if _non_empty_val(base_row.get(keep_k)) and not _non_empty_val(incoming_row.get(keep_k)):
                merged[keep_k] = base_row[keep_k]
        if base_row.get("has_institutional_discrepancy") or incoming_row.get("has_institutional_discrepancy"):
            merged["has_institutional_discrepancy"] = True
        return merged

    def _ingest_external_facet_rows(doc: Any, *, default_oid: str = "") -> None:
        if not isinstance(doc, Mapping):
            return
        ext_rows: List[Tuple[str, Mapping[str, Any]]] = []
        for cf in doc.get("facets") or ():
            if isinstance(cf, Mapping):
                coid = str(cf.get("organization_id") or default_oid).strip()
                if coid:
                    ext_rows.append((coid, cf))
        for cf in doc.get("coach_role_facets") or ():
            if isinstance(cf, Mapping):
                coid = str(cf.get("organization_id") or doc.get("organization_id") or default_oid).strip()
                if coid:
                    ext_rows.append((coid, cf))
        if isinstance(doc.get("clubs"), Mapping):
            for coid_k, cval in doc["clubs"].items():
                if isinstance(cval, Mapping):
                    for cf in cval.get("staff") or ():
                        if isinstance(cf, Mapping):
                            coid = str(cf.get("organization_id") or coid_k).strip()
                            if coid:
                                ext_rows.append((coid, cf))
        for coid, cf in ext_rows:
            club_entry = by_club.setdefault(coid, {})
            staff_list = list(club_entry.get("staff") or ())
            staff_list.append(dict(cf))
            club_entry["staff"] = staff_list

    _pilot_staged = _read_json_if_exists(staging / "shenzhen_pilot_context.json", None)
    if _pilot_staged is not None:
        _ingest_external_facet_rows(_pilot_staged)
    for _item in extra_inputs or ():
        _hfiles = _item.expanded_files() if hasattr(_item, "expanded_files") else _item.files
        for _fname in ("coach_role_facets.json", "shenzhen_pilot_context.json"):
            _raw_b = _hfiles.get(_fname)
            if _raw_b:
                try:
                    _ingest_external_facet_rows(json.loads(_raw_b.decode("utf-8")))
                except (ValueError, UnicodeDecodeError):
                    pass

    all_orgs = set(by_club.keys()) | {key[0] for key in normalized}
    for org_id in sorted(all_orgs):
        club = by_club.setdefault(org_id, {})
        staff: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
        by_name_season: Dict[Tuple[str, Any, str], List[Tuple[Any, ...]]] = defaultdict(list)
        for row in club.get("staff") or ():
            if isinstance(row, dict):
                r_code = normalize_coach_role_code(
                    row.get("listed_role_raw") or row.get("league_listed_role") or row.get("role")
                )
                id_tok = row.get("person_uid") or row.get("person_name") or row.get("name")
                key = (org_id, row.get("season"), id_tok, r_code)
                staff[key] = _merge_facet_entry(staff[key], row) if key in staff else dict(row)
                nm_tok = str(row.get("person_name") or row.get("name") or "").strip().casefold()
                if nm_tok and key not in by_name_season[(org_id, row.get("season"), nm_tok)]:
                    by_name_season[(org_id, row.get("season"), nm_tok)].append(key)
        for key, row in normalized.items():
            if key[0] != org_id:
                continue
            if key in staff:
                staff[key] = _merge_facet_entry(staff[key], row)
            else:
                nm_tok = str(row.get("person_name") or "").strip().casefold()
                row_uid = str(row.get("person_uid") or "").strip()
                alt_keys = by_name_season.get((org_id, row.get("season"), nm_tok), [])
                matched_alt = next(
                    (
                        ak for ak in alt_keys
                        if not (
                            row_uid
                            and str(staff[ak].get("person_uid") or "").strip()
                            and str(staff[ak].get("person_uid") or "").strip() != row_uid
                        )
                        and (
                            ak[3] == key[3]
                            or (not _non_empty_val(staff[ak].get("league_listed_role")) and not _non_empty_val(staff[ak].get("listed_role_raw")))
                        )
                    ),
                    None,
                )
                if matched_alt is not None:
                    staff[matched_alt] = _merge_facet_entry(staff[matched_alt], row)
                else:
                    staff[key] = dict(row)
        club["staff"] = list(staff.values())
    write_json(staging / "coach_role_facets.json", facets)


def _stats_inputs(files, *, collector=None):
    seasons, games = [], []
    for name, blob in sorted(files.items()):
        path = Path(name)
        if path.suffix not in {".json", ".jsonl"} or _should_skip_source_rel(name):
            continue
        career = path.stem == "career_stats"
        if collector is not None and career != collector:
            continue
        if len(path.parts) == 1 and (career or path.stem.startswith("season_stats")):
            for item in _parse_json_or_jsonl_bytes(blob):
                if isinstance(item, Mapping) and ("season_stats" in item or "game_logs" in item):
                    if isinstance(item.get("season_stats"), list):
                        seasons.extend(r for r in item["season_stats"] if isinstance(r, Mapping))
                    if isinstance(item.get("game_logs"), list):
                        games.extend(r for r in item["game_logs"] if isinstance(r, Mapping))
                else:
                    seasons.append(item)
        elif path.parent == Path("game_logs"):
            games.extend(_parse_json_or_jsonl_bytes(blob))
    return seasons, games


def _project_stats(
    source, history, previous, persons, organizations, identity_links, revocations, deletions,
    *, uid_remap: Mapping[str, str] = (),
):
    prior = _stats_inputs(_old_business(previous))
    historical = [_stats_inputs(item.files, collector=False) for item in history]
    strict_history = [_stats_inputs(item.files, collector=True) for item in history]
    if source.manifest_sha is None:
        historical.append(_stats_inputs(source.files, collector=False))
        latest = _stats_inputs(source.files, collector=True)
    else:
        latest = _stats_inputs(source.files)
    legacy = [rewrite_rows_uid([row for tables in historical for row in tables[index]], dict(uid_remap)) for index in (0, 1)]
    collector = [rewrite_rows_uid([row for tables in [*strict_history, latest] for row in tables[index]], dict(uid_remap)) for index in (0, 1)]
    prior = (rewrite_rows_uid(prior[0], dict(uid_remap)), rewrite_rows_uid(prior[1], dict(uid_remap)))
    historical_rows = _normalize_and_bridge_stats_records(*legacy, persons, organizations, identity_links)
    prior_rows = _normalize_and_bridge_stats_records(
        *prior, persons, organizations, identity_links, allow_name_bridge=False,
    )
    incoming = _normalize_and_bridge_stats_records(
        *collector, persons, organizations, identity_links, allow_name_bridge=False,
    )

    org_by_team = {}
    for org in organizations:
        oid = org.get("organization_id")
        for value in (oid, org.get("cba_team_id"), org.get("canonical_name"), org.get("short_name")):
            if value and oid:
                org_by_team[str(value)] = oid

    aliases_by_target: dict[str, set[str]] = defaultdict(set)
    for src_u, dst_u in uid_remap.items():
        aliases_by_target[dst_u].add(src_u)

    outputs, audit = [], []
    for index, domain in enumerate(("season_stats", "game_logs")):
        candidates = [*prior_rows[index], *historical_rows[index],
                      *(row for row in incoming[index] if row.get("person_uid"))]
        for row in candidates:
            if not row.get("person_uid"):
                row["unresolved_refresh_identity"] = True

        def record_key(row):
            return row.get("record_id") or identifier_hash(row)

        def disposition(kind, key, reason, target=None, *, person_uid=None, organization_id=None):
            entry = dict(domain=domain, disposition=kind, source_keys=[key], target_key=target, reason=reason)
            if person_uid:
                entry["person_uid"] = person_uid
            if organization_id:
                entry["organization_id"] = organization_id
            audit.append(entry)

        admitted = []
        for row in candidates:
            identifier = record_key(row)
            orgs = {org_by_team.get(str(row.get(field))) for field in ("organization_id", "team_id", "club")}
            puid = row.get("person_uid")
            match_ids = [cand for cand in (identifier, puid, *aliases_by_target.get(puid, ()), "*") if cand]
            operations = [
                op for op in [*deletions, *revocations]
                if any(applies(op, domain, mid, orgs) for mid in match_ids)
            ]
            if operations:
                restricted = any("channels" in op for op in operations)
                disposition(
                    "RESTRICTED" if restricted else "WITHDRAWN",
                    identifier,
                    "PUBLIC_RIGHTS_REVOKED" if restricted else "SOURCE_DELETED",
                    person_uid=str(puid or "").strip() or None,
                    organization_id=next((str(o) for o in orgs if o), None),
                )
            else:
                admitted.append(row)

        merges = []
        result = deduplicate_stats(admitted, games=index == 1, merges=merges)
        for original, replacement in merges:
            disposition("MERGED", record_key(original), "EQUIVALENT_STATS_GRAIN", record_key(replacement))
        old = {record_key(row): row for row in prior[index]}
        for row in result:
            key = record_key(row)
            if key in old:
                unchanged = old[key] == row
                disposition("RETAINED" if unchanged else "UPDATED", key,
                            "SAME_RECORD" if unchanged else "NORMALIZED_REVISION", key)
            else:
                disposition("ADDED", key, "HISTORICAL_OR_COLLECTOR_RECORD", key)
        retained = {record_key(row) for row in prior_rows[index]}
        for row in prior[index]:
            key = record_key(row)
            if row.get("record_id") and key not in retained:
                disposition("WITHDRAWN", key, "IDENTITY_UNMERGED")
        outputs.append(result)
    return outputs[0], outputs[1], audit


def _audit_shard_projections(root, key):
    from .club_sharding import _is_attested, _load_manifest_members, _local_manifest, _parse_manifest
    from .mcp_auth import AuthContext
    from .official_events import _visible
    from .mcp_tools import KnowledgeDataset

    manifest = _parse_manifest(_local_manifest(root))
    if not _is_attested(manifest, key):
        raise ValueError("INVALID_ENGINE_SHARD_ATTESTATION")
    files = _load_manifest_members(root, manifest, None)
    dataset = KnowledgeDataset._from_file_map(files, audited_shards=True)
    events = defaultdict(list)
    for row in jsonl_rows(files.get("official_events.jsonl", b"")):
        events[(row.get("event_id"), row.get("revision_id"))].append(row)
    checks = {}
    for tier in ("public", "club_media", "club_scout", "owner"):
        context = AuthContext(tier, "local_refresh", "local", tier != "public")
        status = dataset.tool_kb_status({}, context)
        notices, _ = dataset.official_events.select({}, tier)
        if status["effective_tier"] != tier or any(
            not any(_visible(row, tier) for row in events[(notice.get("event_id"), notice.get("revision_id"))])
            for notice in notices
        ):
            raise ValueError("REFRESH_TIER_PROJECTION_FAILED")
        checks[tier] = "PASS"
    return checks


_RATCHET_BANNED_HTML_PATTERNS = (
    ("OBSERVED_EMPTY", re.compile(r"OBSERVED_EMPTY")),
    ("ORG-CBA-", re.compile(r"ORG-CBA-")),
    ("UNKNOWN_WORD", re.compile(r"\bUNKNOWN\b")),
    ("overall_verification_status", re.compile(r"overall_verification_status")),
    ("NEEDS_SOURCE", re.compile(r"NEEDS_SOURCE")),
    ("BARE_MD_LINK", re.compile(r"\]\(https?://")),
    ("REDACTED_TAG", re.compile(r"<redacted-")),
)


def _run_wiki_ratchet_gates(
    previous: Path,
    public_site_root: Path,
    persons: Sequence[Mapping[str, Any]],
    club_entries: Sequence[Mapping[str, Any]],
    all_person_cards: Sequence[Mapping[str, Any]],
    public_stats: Sequence[Mapping[str, Any]],
    public_games: Sequence[Mapping[str, Any]],
    unmerge_rows: Sequence[Mapping[str, Any]],
    revocations: Sequence[Mapping[str, Any]],
    deletions: Sequence[Mapping[str, Any]],
) -> None:
    """Enforce the 4 REQ-257 monotonic Wiki ratchet gates before publication."""
    # Gate 1: Unique identity monotonic ratchet (previous unique canonical_name cannot split)
    unmerged_names = {
        str(r.get("canonical_name") or "").strip()
        for r in unmerge_rows
        if isinstance(r, Mapping) and r.get("canonical_name")
    }
    unmerged_uids = {
        str(u)
        for r in unmerge_rows
        if isinstance(r, Mapping)
        for u in (r.get("person_uid"), r.get("target_person_uid"), r.get("source_person_uid"))
        if isinstance(u, str) and u.startswith("PERS-")
    }
    prev_stats_path = previous / "staging" / "season_stats.jsonl"
    prev_stat_rows = _parse_json_or_jsonl_bytes(prev_stats_path.read_bytes()) if prev_stats_path.is_file() else []
    prev_stat_names = {
        str(r.get("player_name") or "").strip()
        for r in prev_stat_rows
        if isinstance(r, Mapping) and r.get("player_name")
    }

    prev_reg_path = previous / "staging" / "person_registry.json"
    if prev_reg_path.is_file():
        prev_doc = _read_json_if_exists(prev_reg_path, {})
        prev_persons = prev_doc.get("persons") if isinstance(prev_doc, Mapping) else prev_doc
        prev_counts: Counter[str] = Counter()
        for p in prev_persons or ():
            if isinstance(p, Mapping) and p.get("canonical_name"):
                prev_counts[str(p["canonical_name"]).strip()] += 1
        cur_by_name: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for p in persons:
            if isinstance(p, Mapping) and p.get("canonical_name") and p.get("person_uid"):
                cur_by_name[str(p["canonical_name"]).strip()].append(p)
        for name, cnt in prev_counts.items():
            if cnt == 1 and name not in unmerged_names:
                cur_list = cur_by_name.get(name, [])
                cur_uids = [str(p["person_uid"]) for p in cur_list]
                if len(cur_uids) > 1 and not any(u in unmerged_uids for u in cur_uids):
                    org_sets = [
                        {
                            str(t.get("organization_id") or "")
                            for t in (p.get("role_tenures") or ())
                            if isinstance(t, Mapping) and t.get("organization_id")
                        }
                        for p in cur_list
                    ]
                    same_org_split = any(
                        org_sets[i] & org_sets[j]
                        for i in range(len(org_sets))
                        for j in range(i + 1, len(org_sets))
                    )
                    if same_org_split or name in prev_stat_names:
                        raise ValueError(f"RATCHET_GATE1_IDENTITY_SPLIT:{name}")

    # Gate 2: Club roster hyperlink coverage >= 95% via parsed <a href> targets (excluding CHRONICLER)
    chronicler_uids = {
        str(p.get("person_uid") or "")
        for p in persons
        if isinstance(p, Mapping) and str(p.get("primary_role") or "").strip().upper() in {"CHRONICLER", "JOURNALIST", "REPORTER", "MEDIA_CHRONICLER"}
    }
    for entry in club_entries:
        active_uids = [
            str(u)
            for u in entry.get("active_person_uids") or ()
            if str(u).startswith("PERS-") and str(u) not in chronicler_uids
        ]
        if not active_uids:
            continue
        club_html_path = public_site_root / "clubs" / str(entry.get("org_slug") or "") / "index.html"
        if not club_html_path.is_file():
            raise ValueError(f"RATCHET_GATE2_MISSING_CLUB_PAGE:{entry.get('org_slug')}")
        club_html = club_html_path.read_text(encoding="utf-8")
        href_targets = set(re.findall(r'<a\b[^>]*\bhref="([^"]+)"', club_html))
        linked = sum(
            1 for uid in active_uids
            if any(target.endswith(f"/{uid.lower()}.html") or target == f"{uid.lower()}.html" for target in href_targets)
        )
        if linked / len(active_uids) < 0.95:
            raise ValueError(f"RATCHET_GATE2_HYPERLINK_COVERAGE:{entry.get('org_slug')}:{linked}/{len(active_uids)}")
        for cuid in chronicler_uids:
            if any(target.endswith(f"/{cuid.lower()}.html") for target in href_targets):
                raise ValueError(f"RATCHET_GATE3_CHRONICLER_IN_ROSTER:{entry.get('org_slug')}:{cuid}")

    # Gate 3: Stats table & CHRONICLER / veteran purity
    stats_uids = {str(r.get("person_uid") or "") for r in public_stats if r.get("person_uid")}
    for pcard in all_person_cards:
        uid = str(pcard.get("person_uid") or "")
        if not uid:
            continue
        p_html_path = public_site_root / "persons" / f"{uid.lower()}.html"
        if not p_html_path.is_file():
            continue
        p_html = p_html_path.read_text(encoding="utf-8")
        career = pcard.get("career_season_stats") if isinstance(pcard.get("career_season_stats"), Mapping) else {}
        if career.get("regular_season_rows") or career.get("playoffs_rows"):
            if "球员生涯数据" not in p_html or "<table" not in p_html:
                raise ValueError(f"RATCHET_GATE3_MISSING_CAREER_STATS_TABLE:{uid}")
            lead_text = str(pcard.get("lead_plain_text") or "").strip()
            if not lead_text and isinstance(pcard.get("lead_paragraph"), Mapping):
                lead_text = str(pcard["lead_paragraph"].get("lead_plain_text") or "").strip()
            article_match = re.search(
                r"<article\b[^>]*>(.*?)</article>",
                p_html,
                flags=re.IGNORECASE | re.DOTALL,
            )
            lead_scope_html = article_match.group(1) if article_match else p_html
            lead_scope_html = re.split(
                r"<(?:h2|section|blockquote)\b",
                lead_scope_html,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0]
            lead_p_match = re.search(
                r"<p\b[^>]*>(.*?)</p>",
                lead_scope_html,
                flags=re.IGNORECASE | re.DOTALL,
            )
            html_lead_text = re.sub(r"<[^>]+>", "", lead_p_match.group(1)) if lead_p_match else ""
            if "年轻球员" in lead_text or "年轻球员" in html_lead_text:
                raise ValueError(f"RATCHET_GATE3_VETERAN_MISLABELED:{uid}")
        recent = pcard.get("recent_games_summary") if isinstance(pcard.get("recent_games_summary"), Mapping) else {}
        if recent.get("games") or recent.get("recent_games"):
            if "近期单场数据" not in p_html or "<details" not in p_html:
                raise ValueError(f"RATCHET_GATE3_MISSING_GAME_LOGS_DETAILS:{uid}")
    if prev_stat_rows:
        revoked_ids = {
            str(op.get("record_id") or "")
            for op in [*revocations, *deletions]
            if str(op.get("domain") or "").strip().lower() in ("season_stats", "career_stats", "person", "*")
        }
        revoked_orgs_star = {
            str(op.get("organization_id") or "")
            for op in [*revocations, *deletions]
            if str(op.get("record_id") or "") == "*"
            and str(op.get("domain") or "").strip().lower() in ("season_stats", "career_stats", "person", "*")
        }
        prev_active_stat_uids = {
            str(r.get("person_uid") or "")
            for r in prev_stat_rows
            if isinstance(r, Mapping)
            and r.get("person_uid")
            and stat_visible_to_tier(r, "public")
            and str(r.get("record_id") or "") not in revoked_ids
            and str(r.get("person_uid") or "") not in revoked_ids
            and str(r.get("organization_id") or "") not in revoked_orgs_star
        }
        missing_stat_uids = prev_active_stat_uids - stats_uids
        if missing_stat_uids:
            raise ValueError(f"RATCHET_GATE3_STATS_REGRESSION:{sorted(missing_stat_uids)[0]}")

    # Gate 4: Zero banned engineering tokens across all public HTML (including case-insensitive display slots)
    if public_site_root.is_dir():
        for html_file in sorted(public_site_root.rglob("*.html")):
            content = html_file.read_text(encoding="utf-8")
            validate_public_html_visible_text(content, label=html_file.name)
            for label, pattern in _RATCHET_BANNED_HTML_PATTERNS:
                if pattern.search(content):
                    raise ValueError(f"RATCHET_GATE4_BANNED_HTML_TOKEN:{label}:{html_file.name}")


_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_HEX64_RE_REFRESH = re.compile(r"^[0-9a-f]{64}\Z")


def _extract_iso_date(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    m = _ISO_DATE_PREFIX_RE.match(val.strip())
    if not m:
        return None
    from datetime import date as _date
    try:
        _date.fromisoformat(m.group(1))
        return m.group(1)
    except ValueError:
        return None


def _parse_domain_coverage_and_runs(source: Any) -> tuple[Optional[Mapping[str, Any]], List[Dict[str, Any]]]:
    files_map = source.expanded_files() if hasattr(source, "expanded_files") else getattr(source, "files", {})
    dc_doc: Optional[Mapping[str, Any]] = None
    dc_blob = files_map.get("domain_coverage.json")
    if dc_blob is not None:
        try:
            parsed_dc = json.loads(dc_blob.decode("utf-8"))
            if isinstance(parsed_dc, Mapping) and isinstance(parsed_dc.get("freshness"), Mapping):
                dc_doc = parsed_dc
        except (ValueError, UnicodeDecodeError):
            dc_doc = None

    runs_rows: List[Dict[str, Any]] = []
    if "runs.jsonl" in files_map:
        runs_rows = json_objects(files_map["runs.jsonl"], "RUNS_JSONL_INVALID")
    elif hasattr(source, "path") and isinstance(source.path, Path) and source.path.is_dir():
        for cand in (source.path.parent / "runs.jsonl", source.path.parent.parent / "runs.jsonl"):
            if cand.is_file():
                try:
                    runs_rows = json_objects(cand.read_bytes(), "RUNS_JSONL_INVALID")
                    break
                except ValueError:
                    runs_rows = []
    return dc_doc, runs_rows


def _resolve_authoritative_observed_until(
    source: Any,
    history: Sequence[Any],
    staging: Path,
    checkpoint: Mapping[str, Any],
) -> str:
    """Resolve authoritative observed_until before projection/age gates."""
    files_map = source.expanded_files() if hasattr(source, "expanded_files") else getattr(source, "files", {})
    candidates: List[str] = []

    source_cp_blob = files_map.get("operational_checkpoint.json")
    source_pinned_cp = False
    if source_cp_blob:
        try:
            parsed_scp = json.loads(source_cp_blob.decode("utf-8"))
            if isinstance(parsed_scp, Mapping):
                d_scp = _extract_iso_date(parsed_scp.get("observed_until"))
                if d_scp:
                    candidates.append(d_scp)
                    source_pinned_cp = True
        except (ValueError, UnicodeDecodeError):
            pass

    dc_doc, runs_rows = _parse_domain_coverage_and_runs(source)
    has_upstream_freshness = dc_doc is not None or bool(runs_rows)

    if dc_doc is not None:
        fr = dc_doc["freshness"]
        for k in ("last_success_at", "last_attempt_at", "checked_at"):
            d_val = _extract_iso_date(fr.get(k))
            if d_val:
                candidates.append(d_val)
        srcs = fr.get("sources")
        if isinstance(srcs, Mapping):
            for sv in srcs.values():
                if isinstance(sv, Mapping):
                    for k in ("last_success_at", "last_attempt_at"):
                        d_val = _extract_iso_date(sv.get(k))
                        if d_val:
                            candidates.append(d_val)

    for r_row in runs_rows[-5:]:
        if isinstance(r_row, Mapping):
            for k in ("last_success_at", "checked_at"):
                d_val = _extract_iso_date(r_row.get(k))
                if d_val:
                    candidates.append(d_val)

    manifest_blob = files_map.get("manifest.json")
    if manifest_blob:
        try:
            m_doc = json.loads(manifest_blob.decode("utf-8"))
            if isinstance(m_doc, Mapping):
                for k in ("observed_until", "generated_at", "created_at"):
                    d_val = _extract_iso_date(m_doc.get(k))
                    if d_val:
                        candidates.append(d_val)
        except (ValueError, UnicodeDecodeError):
            pass

    # Inspect input record dates when source didn't explicitly pin a narrower checkpoint,
    # or when upstream freshness signals are present.
    if (not source_pinned_cp) or has_upstream_freshness:
        for fname in ("registration_roster.jsonl", "foreign_rows.jsonl", "official_events.jsonl"):
            blob = files_map.get(fname)
            if not blob:
                continue
            for row in _parse_json_or_jsonl_bytes(blob):
                if isinstance(row, Mapping):
                    for k in ("published_at", "effective_at", "observed_until"):
                        d_val = _extract_iso_date(row.get(k))
                        if d_val:
                            candidates.append(d_val)

    if not candidates:
        cp_date = _extract_iso_date(checkpoint.get("observed_until"))
        if cp_date:
            candidates.append(cp_date)
    return max(candidates) if candidates else "2026-11-28"


def _compute_freshness_summary(source: Any, observed_until: str) -> Dict[str, Any]:
    dc_doc, runs_rows = _parse_domain_coverage_and_runs(source)
    summary: Dict[str, Any] = {
        "as_of": observed_until,
        "checked_at": None,
        "last_success_at": None,
        "source_health": "OK",
        "consecutive_failures": 0,
        "downstream_status": "OK",
        "is_stale": False,
        "notice_zh": f"数据观察截止至 {observed_until}",
        "domains": {},
    }
    if dc_doc is not None:
        dc_fr = dc_doc["freshness"]
        dc_sources = dc_fr.get("sources") if isinstance(dc_fr.get("sources"), Mapping) else {}
        domain_keys = ("domestic", "coaches", "notices", "national_games", "fiba_reports", "club_injuries")
        domains_map: Dict[str, Dict[str, Any]] = {}
        for dk in domain_keys:
            dv = dc_sources.get(dk)
            if isinstance(dv, Mapping):
                d_status = str(dv.get("status") or "UNKNOWN").strip().upper()
                d_stale = bool(dv.get("stale"))
                d_entry: Dict[str, Any] = {
                    "status": d_status,
                    "stale": d_stale,
                    "last_success_at": dv.get("last_success_at"),
                }
                if dk == "club_injuries" and (d_status != "SUCCEEDED" or d_stale):
                    d_entry["note_zh"] = "俱乐部伤病直抓暂未启用/未更新"
                domains_map[dk] = d_entry
        core_3 = ("domestic", "coaches", "notices")
        core_all_present = all(k in domains_map for k in core_3)
        core_ok = core_all_present and all(
            domains_map[k]["status"] == "SUCCEEDED" and not domains_map[k]["stale"]
            for k in core_3
        )
        top_stale = bool(dc_fr.get("stale"))
        last_succ = str(dc_fr.get("last_success_at") or "").strip() or None
        checked_at = str(dc_fr.get("last_attempt_at") or "").strip() or last_succ
        date_basis = (last_succ or checked_at or observed_until)[:10]
        elapsed_stale = False
        if date_basis:
            from datetime import date as _date
            try:
                d_basis = _date.fromisoformat(date_basis[:10])
                crit_h = dc_fr.get("stale_critical_hours")
                try:
                    max_days = max(1, int(float(crit_h) // 24)) if crit_h is not None else 14
                except (TypeError, ValueError):
                    max_days = 14
                if (_date.today() - d_basis).days > max_days:
                    elapsed_stale = True
            except ValueError:
                pass
        is_stale = top_stale or elapsed_stale or (not core_ok)
        if top_stale or elapsed_stale:
            src_health = "STALE"
        elif core_ok:
            src_health = "OK"
        else:
            src_health = "DEGRADED"
        notice_parts = [
            f"数据截止至 {date_basis}（上游源暂未更新）" if is_stale else f"数据观察截止至 {date_basis}"
        ]
        if "club_injuries" in domains_map and domains_map["club_injuries"].get("note_zh"):
            notice_parts.append(domains_map["club_injuries"]["note_zh"])
        summary = {
            "as_of": date_basis,
            "checked_at": checked_at,
            "last_success_at": last_succ,
            "source_health": src_health,
            "consecutive_failures": 0 if src_health == "OK" else 1,
            "downstream_status": src_health,
            "is_stale": is_stale,
            "notice_zh": " · ".join(notice_parts),
            "domains": domains_map,
        }
    elif runs_rows:
        last_run = runs_rows[-1]
        checked_at = str(last_run.get("checked_at") or "").strip() or None
        last_succ = str(last_run.get("last_success_at") or "").strip() or None
        raw_health = str(last_run.get("source_health") or "").strip().upper()
        src_health = raw_health if raw_health else "UNKNOWN"
        raw_down = str(last_run.get("downstream_status") or "").strip().upper()
        down_st = raw_down if raw_down else "UNKNOWN"
        try:
            consec_fail = int(last_run.get("consecutive_failures") or 0)
        except (TypeError, ValueError):
            consec_fail = 0
        date_basis = (last_succ or checked_at or observed_until)[:10]
        is_stale = (
            consec_fail > 0
            or src_health in {"STALE", "DEGRADED", "FAILED", "ERROR"}
            or down_st in {"STALE", "DEGRADED", "FAILED", "ERROR"}
        )
        if not is_stale and date_basis:
            from datetime import date as _date
            try:
                d_basis = _date.fromisoformat(date_basis[:10])
                eval_candidates = [_date.today()]
                if checked_at:
                    try:
                        eval_candidates.append(_date.fromisoformat(checked_at[:10]))
                    except ValueError:
                        pass
                if observed_until:
                    try:
                        eval_candidates.append(_date.fromisoformat(str(observed_until)[:10]))
                    except ValueError:
                        pass
                eval_date = max(eval_candidates)
                if (eval_date - d_basis).days > 14:
                    is_stale = True
            except ValueError:
                pass
        summary = {
            "as_of": date_basis,
            "checked_at": checked_at,
            "last_success_at": last_succ,
            "source_health": src_health,
            "consecutive_failures": consec_fail,
            "downstream_status": down_st,
            "is_stale": is_stale,
            "notice_zh": (
                f"数据截止至 {date_basis}（上游源暂未更新）"
                if is_stale
                else f"数据观察截止至 {date_basis}"
            ),
        }
    return summary


def _synthesize_retired_jerseys_into_honors(
    staging: Path,
    club_honors_doc: Optional[Dict[str, Any]],
    organizations: Sequence[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Incrementally merge verified retired_jerseys_sourced.jsonl rows into club_honors.json."""
    sourced_path = staging / "retired_jerseys_sourced.jsonl"
    if not sourced_path.is_file():
        return club_honors_doc
    rows = _parse_json_or_jsonl_bytes(sourced_path.read_bytes())
    if not rows:
        return club_honors_doc

    from .club_registry import ClubRegistry
    registry = ClubRegistry(organizations=organizations) if organizations else ClubRegistry.builtin()
    org_names = {
        str(o.get("organization_id") or "").strip(): str(o.get("canonical_name") or o.get("short_name") or "")
        for o in organizations
        if isinstance(o, Mapping) and o.get("organization_id")
    }

    doc: Dict[str, Any] = dict(club_honors_doc) if isinstance(club_honors_doc, Mapping) else {
        "schema": "cba-kb.club-honors.v1",
        "clubs": {},
        "summary": {},
    }
    clubs_map: Dict[str, Any] = dict(doc.get("clubs") or {}) if isinstance(doc.get("clubs"), Mapping) else {}
    added_count = 0

    for row in rows:
        if not isinstance(row, Mapping):
            continue
        url = str(row.get("source_url") or "").strip()
        raw_sha = str(row.get("raw_sha256") or "").strip().lower()
        jersey_num = str(row.get("jersey_number") or "").strip()
        player_name = str(row.get("player_name") or "").strip()
        if _url_host(url) is None or not _HEX64_RE_REFRESH.fullmatch(raw_sha) or not jersey_num or not player_name:
            continue
        raw_org = str(row.get("organization_id") or row.get("club") or row.get("club_name") or "").strip()
        if not raw_org:
            continue
        res = registry.resolve_strict(raw_org)
        oid = res.organization_id if (res.status == "RESOLVED" and res.organization_id) else raw_org
        if not oid.startswith("ORG-"):
            continue
        club_entry = dict(clubs_map.get(oid) or {
            "organization_id": oid,
            "canonical_club_name": org_names.get(oid, oid),
            "championship_count": 0,
            "championships": [],
            "major_individual_awards": [],
            "retired_jerseys": [],
        })
        existing_rj = list(club_entry.get("retired_jerseys") or ())
        seen_rj = {
            (str(x.get("jersey_number") or "").strip(), str(x.get("player_name") or "").strip())
            for x in existing_rj
            if isinstance(x, Mapping)
        }
        if (jersey_num, player_name) not in seen_rj:
            existing_rj.append({
                "jersey_number": jersey_num,
                "player_name": player_name,
                "note": str(row.get("note") or "").strip() or "官方公告退役球衣",
                "source_url": url,
                "raw_sha256": raw_sha,
            })
            club_entry["retired_jerseys"] = existing_rj
            clubs_map[oid] = club_entry
            added_count += 1

    if added_count > 0 or sourced_path.is_file():
        doc["clubs"] = clubs_map
        summary_block = dict(doc.get("summary") or {}) if isinstance(doc.get("summary"), Mapping) else {}
        total_rj = sum(
            len(c.get("retired_jerseys") or ())
            for c in clubs_map.values()
            if isinstance(c, Mapping)
        )
        summary_block["sourced_retired_jerseys_count"] = max(
            int(summary_block.get("sourced_retired_jerseys_count") or 0),
            total_rj,
        )
        doc["summary"] = summary_block
        atomic(staging / "club_honors.json", json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8"))
    return doc


def _compute_refresh_digests(
    source: Any,
    history: Sequence[Any],
    previous: Path,
    revocations: Sequence[Mapping[str, Any]],
    deletions: Sequence[Mapping[str, Any]],
    contract_admission: Mapping[str, Any],
) -> tuple[str, str, str]:
    """Compute separated business_content_digest, control_operations_digest, and admission_digest."""
    skip_business = set(OPERATIONAL_METADATA_FILES) | set(CONTROLS) | {
        "manifest.json",
        "shard_manifest.json",
        "collector_shard_manifest.json",
        ".identity-links.lock",
        "identity_unmerge_ledger.jsonl",
        "shared_core.tar.gz",
    }
    upstream_business_hashes: Dict[str, str] = {}
    for item_idx, item in enumerate([*history, source]):
        item_files = item.expanded_files() if hasattr(item, "expanded_files") else getattr(item, "files", {})
        prefix = f"h{item_idx}:" if item is not source else "src:"
        for name, blob in sorted(item_files.items()):
            if name in skip_business or Path(name).name in skip_business:
                continue
            upstream_business_hashes[f"{prefix}{name}"] = hashlib.sha256(blob).hexdigest()

    # Include unmerge rows + revocations + deletions + coverage_scope across BOTH history and source
    control_file_names = set(CONTROLS) | {"identity_unmerge_ledger.jsonl"}
    item_control_file_hashes: Dict[str, str] = {}
    unmerge_records: List[Any] = []
    for cand in (previous / "staging" / "identity_unmerge_ledger.jsonl",):
        if cand.is_file():
            unmerge_records.extend(jsonl_rows(cand.read_bytes()))
    for item_idx, item in enumerate([*history, source]):
        item_files = item.expanded_files() if hasattr(item, "expanded_files") else getattr(item, "files", {})
        prefix = f"h{item_idx}:" if item is not source else "src:"
        for name, blob in sorted(item_files.items()):
            fname = Path(name).name
            if fname in control_file_names:
                item_control_file_hashes[f"{prefix}{name}"] = hashlib.sha256(blob).hexdigest()
            if fname == "identity_unmerge_ledger.jsonl":
                unmerge_records.extend(jsonl_rows(blob))
            elif fname == "identity_links.jsonl":
                unmerge_rows_in_links = []
                for r in jsonl_rows(blob):
                    if isinstance(r, Mapping) and (r.get("status") in ("UNMERGED", "REVOKED") or "operated_at" in r):
                        unmerge_records.append(r)
                        unmerge_rows_in_links.append(evidence_row_fingerprint(r))
                if unmerge_rows_in_links:
                    item_control_file_hashes[f"{prefix}{name}#unmerge"] = tree_hash(sorted(unmerge_rows_in_links))

    expanded_src = source.expanded_files() if hasattr(source, "expanded_files") else getattr(source, "files", {})
    control_payload = {
        "revocations": sorted(
            (dict(r) for r in revocations if isinstance(r, Mapping)),
            key=lambda x: str(x.get("operation_id") or ""),
        ),
        "deletions": sorted(
            (dict(d) for d in deletions if isinstance(d, Mapping)),
            key=lambda x: str(x.get("operation_id") or ""),
        ),
        "unmerge_fingerprints": sorted({
            evidence_row_fingerprint(r) for r in unmerge_records if isinstance(r, Mapping)
        }),
        "item_control_file_hashes": item_control_file_hashes,
        "source_revocations_sha": (
            hashlib.sha256(expanded_src["public_rights_revocations.jsonl"]).hexdigest()
            if "public_rights_revocations.jsonl" in expanded_src else None
        ),
        "source_deletions_sha": (
            hashlib.sha256(expanded_src["source_deletions.jsonl"]).hexdigest()
            if "source_deletions.jsonl" in expanded_src else None
        ),
        "source_coverage_scope_sha": (
            hashlib.sha256(expanded_src["coverage_scope.json"]).hexdigest()
            if "coverage_scope.json" in expanded_src else None
        ),
    }
    admission_family_payload = {
        "schema_family": contract_admission.get("schema_family"),
        "admitted_domains": contract_admission.get("admitted_domains"),
        "unsupported_domains": contract_admission.get("unsupported_domains"),
    }
    return (
        tree_hash(upstream_business_hashes),
        tree_hash(control_payload),
        tree_hash(admission_family_payload),
    )


def _compute_operational_freshness_digest(source: Any) -> tuple[bool, str]:
    dc_doc, runs_rows = _parse_domain_coverage_and_runs(source)
    has_freshness = dc_doc is not None or bool(runs_rows)
    payload = {
        "has_freshness": has_freshness,
        "domain_coverage": dc_doc.get("freshness") if isinstance(dc_doc, Mapping) else None,
        "last_run": runs_rows[-1] if runs_rows else None,
    }
    return has_freshness, tree_hash(payload)


def _can_short_circuit_noop(
    previous: Path,
    source: Any,
    history: Sequence[Any],
    business_digest: str,
    control_digest: str,
    admission_digest: str,
    has_upstream_freshness: bool,
    operational_freshness_digest: str,
    reference_year: int,
    local_archive_viewer: bool,
    counter_baselines: Optional[Mapping[str, int]],
    enforce_production_floors: bool,
) -> bool:
    """Return True iff only upstream freshness heartbeat advanced while business/control/admission unchanged."""
    if not previous.is_dir() or not has_upstream_freshness:
        return False
    prior_receipt = _read_json_if_exists(previous / RECEIPT, {})
    if not isinstance(prior_receipt, Mapping):
        return False
    if (prior_receipt.get("replacement") or {}).get("stage") != "CONFIRMED":
        return False
    if prior_receipt.get("operational_freshness_digest") == operational_freshness_digest:
        return False
    if prior_receipt.get("business_content_digest") != business_digest:
        return False
    if prior_receipt.get("control_operations_digest") != control_digest:
        return False
    if prior_receipt.get("contract_admission_digest") != admission_digest:
        return False
    if prior_receipt.get("reference_year") != reference_year:
        return False
    if bool(prior_receipt.get("local_archive_viewer", True)) != bool(local_archive_viewer):
        return False

    # Security non-bypass: never short-circuit if source OR history carries control/unmerge files (at any path).
    blocking_ctrl = {"public_rights_revocations.jsonl", "source_deletions.jsonl", "identity_unmerge_ledger.jsonl"}
    for item in [*history, source]:
        item_files = item.expanded_files() if hasattr(item, "expanded_files") else getattr(item, "files", {})
        for name, blob in item_files.items():
            fname = Path(name).name
            if fname in blocking_ctrl and blob.strip():
                return False
            if fname == "identity_links.jsonl":
                for r in jsonl_rows(blob):
                    if isinstance(r, Mapping) and (r.get("status") in ("UNMERGED", "REVOKED") or "operated_at" in r):
                        return False
    if history and not prior_receipt.get("control_operations_digest"):
        return False

    required_paths = (
        previous / "published_projection_view.json",
        previous / "shards" / "shard_manifest.json",
        previous / "public_site",
        previous / "staging" / "operational_checkpoint.json",
        previous / "semantic_invariant_report.json",
        previous / INVENTORY,
        previous / "content_diff.json",
    )
    if not all(p.exists() for p in required_paths):
        return False

    if counter_baselines or enforce_production_floors:
        prev_inv = _read_json_if_exists(previous / "semantic_invariant_report.json", {})
        if not isinstance(prev_inv, Mapping) or not prev_inv.get("passed"):
            return False
        prev_metrics = prev_inv.get("counter_metrics") or {}
        if counter_baselines:
            for k, v in counter_baselines.items():
                if isinstance(v, int) and int(prev_metrics.get(k, 0)) < v:
                    return False
    return True


def _apply_noop_heartbeat_short_circuit(
    source: Any,
    history: Sequence[Any],
    previous: Path,
    out: Path,
    *,
    attestation_key: bytes,
    reject_synthetic_stubs: bool,
    build_single_bundle: bool,
    reference_year: int,
    local_archive_viewer: bool,
    public_rights_generation: Any,
    contract_admission: Mapping[str, Any],
    business_digest: str,
    control_digest: str,
    admission_digest: str,
    operational_freshness_digest: str,
) -> tuple[dict, list, dict]:
    """Reuse verified HTML/projection outputs while advancing operational freshness & checkpoint."""
    prior_receipt = _read_json_if_exists(previous / RECEIPT, {})
    for child in sorted(previous.iterdir()):
        if child.name == RECEIPT:
            continue
        dest = out / child.name
        if child.is_dir():
            shutil.copytree(child, dest, dirs_exist_ok=True)
        elif child.is_file():
            shutil.copy2(child, dest)

    staging = out / "staging"
    shards_dir = out / "shards"
    public_site_root = out / "public_site"
    cards_dir = out / "cards"

    checkpoint = _read_json_if_exists(staging / "operational_checkpoint.json", {})
    observed_until = _resolve_authoritative_observed_until(source, history, staging, checkpoint)
    freshness_summary = _compute_freshness_summary(source, observed_until)
    effective_as_of = str(freshness_summary.get("as_of") or observed_until)

    # Update operational_checkpoint.json
    cp_doc = dict(checkpoint) if isinstance(checkpoint, Mapping) else {}
    expanded_src = source.expanded_files() if hasattr(source, "expanded_files") else getattr(source, "files", {})
    if "operational_checkpoint.json" in expanded_src:
        try:
            src_cp = json.loads(expanded_src["operational_checkpoint.json"].decode("utf-8"))
            if isinstance(src_cp, Mapping):
                cp_doc.update(src_cp)
        except (ValueError, UnicodeDecodeError):
            pass
    cp_doc["observed_until"] = effective_as_of
    cp_doc["freshness"] = freshness_summary
    write_json(staging / "operational_checkpoint.json", cp_doc)

    # Update published_projection_view.json freshness & as_of
    for ppv_path in (out / "published_projection_view.json", staging / "published_projection_view.json"):
        ppv_doc = _read_json_if_exists(ppv_path, {})
        if isinstance(ppv_doc, dict) and ppv_doc:
            ppv_doc["as_of"] = effective_as_of
            ppv_doc["freshness"] = freshness_summary
            write_json(ppv_path, ppv_doc)

    # Refresh shards & single bundle so KnowledgeDataset.from_sharded_dir sees updated checkpoint/freshness
    build_sharded_bundle(
        staging,
        shards_dir,
        reject_synthetic_stubs=reject_synthetic_stubs,
        attestation_key=attestation_key,
        public_rights_generation=public_rights_generation,
    )
    single_sha: Optional[str] = None
    if build_single_bundle:
        single_sha = _write_single_bundle_tarball(staging, out / "instance_bundle.tar.gz")

    tier_checks = _audit_shard_projections(shards_dir, attestation_key)
    dispositions_doc = _read_json_if_exists(out / "content_diff.json", {})
    dispositions = list(dispositions_doc.get("records") or ()) if isinstance(dispositions_doc, Mapping) else []

    os.chmod(out, 0o751)
    for priv_dir in (staging, shards_dir, cards_dir):
        if priv_dir.is_dir():
            os.chmod(priv_dir, 0o700)
    if public_site_root.is_dir():
        os.chmod(public_site_root, 0o755)
        for p in public_site_root.rglob("*"):
            if p.is_dir():
                os.chmod(p, 0o755)
            elif p.is_file():
                os.chmod(p, 0o644)

    import_stages = {
        "SAVED_RAW": {
            "status": "PASSED",
            "passed": True,
            "manifest_sha256": source.manifest_sha,
            "batch_id": source.batch_id,
            "immutable_verified": True,
        },
        "CONTRACT_ADMITTED": {
            "status": "PASSED",
            "passed": True,
            **dict(contract_admission),
        },
        "PROJECTED": {
            "status": "PASSED",
            "passed": True,
            "semantic_invariants_passed": bool(prior_receipt.get("semantic_invariants_passed", True)),
            "total_violations": int(prior_receipt.get("semantic_invariant_violations") or 0),
            "noop_business_short_circuit": True,
        },
        "ACTIVATED": {
            "status": "PENDING",
            "passed": False,
        },
    }
    receipt = {
        "release_id": str(cp_doc.get("release_id") or prior_receipt.get("release_id") or "unknown"),
        "observed_until": effective_as_of,
        "copied_files": int(prior_receipt.get("copied_files") or 0),
        "story_count": int(prior_receipt.get("story_count") or 0),
        "season_stats_count": int(prior_receipt.get("season_stats_count") or 0),
        "game_logs_count": int(prior_receipt.get("game_logs_count") or 0),
        "clubs": list(prior_receipt.get("clubs") or ()),
        "shard_manifest_sha256": hashlib.sha256((shards_dir / "shard_manifest.json").read_bytes()).hexdigest(),
        "single_bundle_sha256": single_sha,
        "audit_passed": True,
        "audits": prior_receipt.get("audits") or {},
        "semantic_invariants_passed": bool(prior_receipt.get("semantic_invariants_passed", True)),
        "semantic_invariant_violations": int(prior_receipt.get("semantic_invariant_violations") or 0),
        "unresolved_person_queries": list(prior_receipt.get("unresolved_person_queries") or ()),
        "reference_year": reference_year,
        "local_archive_viewer": local_archive_viewer,
        "noop_business_short_circuit": True,
        "business_content_digest": business_digest,
        "control_operations_digest": control_digest,
        "contract_admission_digest": admission_digest,
        "operational_freshness_digest": operational_freshness_digest,
        "unsupported_domains": list(contract_admission.get("unsupported_domains") or ()),
        "import_stages": import_stages,
        "changes_ledger_prior_generation_id": prior_receipt.get("changes_ledger_prior_generation_id"),
    }
    if source.manifest_sha is not None:
        receipt["source_manifest_sha256"] = source.manifest_sha
    return receipt, dispositions, tier_checks


def _build_refresh_output(
    source,
    files,
    out: Path,
    *,
    previous: Path,
    ledger_previous: Optional[Path] = None,
    history,
    public_rights_generation,
    revocations,
    deletions,
    attestation_key: bytes,
    reject_synthetic_stubs: bool,
    build_single_bundle: bool,
    reference_year: int,
    local_archive_viewer: bool = True,
    counter_baselines: Optional[Mapping[str, int]] = None,
    enforce_production_floors: bool = False,
) -> tuple[dict, list, dict]:
    paths = sorted(files)
    source_manifest = source.manifest_sha
    collector_manifest = legacy_collector_digest(source.files.get("collector_shard_manifest.json"))
    contract_admission = inspect_domain_admission(source)
    business_digest, control_digest, admission_digest = _compute_refresh_digests(
        source, history, previous, revocations, deletions, contract_admission
    )
    has_upstream_freshness, operational_freshness_digest = _compute_operational_freshness_digest(source)
    if _can_short_circuit_noop(
        previous,
        source,
        history,
        business_digest,
        control_digest,
        admission_digest,
        has_upstream_freshness,
        operational_freshness_digest,
        reference_year,
        local_archive_viewer,
        counter_baselines,
        enforce_production_floors,
    ):
        return _apply_noop_heartbeat_short_circuit(
            source,
            history,
            previous,
            out,
            attestation_key=attestation_key,
            reject_synthetic_stubs=reject_synthetic_stubs,
            build_single_bundle=build_single_bundle,
            reference_year=reference_year,
            local_archive_viewer=local_archive_viewer,
            public_rights_generation=public_rights_generation,
            contract_admission=contract_admission,
            business_digest=business_digest,
            control_digest=control_digest,
            admission_digest=admission_digest,
            operational_freshness_digest=operational_freshness_digest,
        )
    demand_name = "demand_receipts.jsonl"
    previous_demand = previous / "staging" / demand_name
    normalized_receipts = None
    quarantine = {}
    old_receipts = (
        ingest_demand_receipts(normalize_demand_receipts(previous_demand.read_bytes()))[0]
        if previous_demand.is_file() else b""
    )
    if demand_name in paths:
        new_receipts, quarantine = ingest_demand_receipts(files[demand_name])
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
            target.write_bytes(files[rel])
            continue
        if (
            rel in CONTROLS or rel in COLLECTOR_ROWS
            or rel in (EVIDENCE_RECEIPT, ".identity-links.lock", "manifest.json", "shard_manifest.json")
            or Path(rel).name.endswith(".refresh-lock") or _should_skip_source_rel(rel)
        ):
            continue
        dest = staging / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(normalized_receipts if rel == demand_name else files[rel])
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
                if row.get("status") in ("UNMERGED", "REVOKED") or "operated_at" in row
            )
    if audits:
        unique = {evidence_row_fingerprint(row): row for row in audits}
        atomic(audit_path, jsonl_bytes(list(unique.values())))

    identity_links, notices = _verified_notices(staging, source=source, history=history)

    # Story rights are applied independently to the two public surfaces.
    clustered, merges = _promote_and_cluster_stories(staging)
    clustered = [row for row in clustered if not any(
        applies(op, "story", row.get("story_id"), row.get("organization_ids") or ()) for op in deletions
    )]
    stories = [row for row in clustered if not any(
        "public_site" in op["channels"] and applies(op, "story", row.get("story_id"), row.get("organization_ids") or ())
        for op in revocations
    )]
    shard_stories = [
        {**row, "visibility_policy": {**(row.get("visibility_policy") or {}), "public_export_allowed": False}}
        if any("mcp_public" in op["channels"] and applies(
            op, "story", row.get("story_id"), row.get("organization_ids") or ())
            for op in revocations) else row
        for row in clustered
    ]
    if (staging / "story_records.jsonl").exists():
        atomic(staging / "story_records.jsonl", jsonl_bytes(shard_stories))
    story_count = sum((row.get("visibility_policy") or {}).get("public_export_allowed") is True
                      for row in shard_stories)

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

    # 4. Deterministic three-tier identity resolution + season_stats & game_logs PERS-* bridge & flatten
    reg_doc = _read_json_if_exists(staging / "person_registry.json", {})
    persons = (reg_doc.get("persons") or []) if isinstance(reg_doc, dict) else (reg_doc if isinstance(reg_doc, list) else [])
    org_doc = _read_json_if_exists(staging / "organization_profiles.json", {})
    organizations = (org_doc.get("organizations") or []) if isinstance(org_doc, dict) else (org_doc if isinstance(org_doc, list) else [])

    seed_uids: set[str] = set()
    for seed_blob in [
        *[
            (item.expanded_files() if hasattr(item, "expanded_files") else item.files).get("person_registry.json")
            for item in history
        ],
        (previous / "staging" / "person_registry.json").read_bytes() if (previous / "staging" / "person_registry.json").is_file() else None,
    ]:
        if seed_blob:
            try:
                seed_parsed = json.loads(seed_blob)
                seed_list = seed_parsed.get("persons") if isinstance(seed_parsed, dict) else seed_parsed
                for sp in seed_list or ():
                    if isinstance(sp, dict) and sp.get("person_uid"):
                        seed_uids.add(str(sp["person_uid"]))
            except (json.JSONDecodeError, TypeError):
                pass

    raw_reg_rows = []
    for item in [*history, source]:
        if getattr(item, "manifest_sha", None) is None:
            item_files = item.files
        else:
            item_files = item.expanded_files() if hasattr(item, "expanded_files") else item.files
        raw_reg_rows.extend(json_objects(item_files.get("registration_roster.jsonl"), "REGISTRATION_INPUT_INVALID"))
    unmerge_rows = jsonl_rows(audit_path.read_bytes()) if audit_path.is_file() else []
    persons, uid_remap, identity_merges, _filtered_reg_rows, unresolved_registrations = resolve_identity_merges(
        persons, raw_reg_rows, organizations, identity_links, unmerge_rows, seed_uids=seed_uids,
    )
    pre_revocation_person_orgs: Dict[str, Set[str]] = {}
    for p in persons:
        if not isinstance(p, Mapping) or not p.get("person_uid"):
            continue
        p_uid = str(p["person_uid"]).strip()
        p_orgs = pre_revocation_person_orgs.setdefault(p_uid, set())
        for fk in ("organization_id", "primary_organization_id"):
            fv = str(p.get(fk) or "").strip()
            if fv:
                p_orgs.add(fv)
        for t in p.get("role_tenures") or ():
            if isinstance(t, Mapping) and t.get("organization_id"):
                p_orgs.add(str(t["organization_id"]).strip())
    for rr in raw_reg_rows:
        if isinstance(rr, Mapping) and rr.get("person_uid") and rr.get("organization_id"):
            pre_revocation_person_orgs.setdefault(str(rr["person_uid"]).strip(), set()).add(
                str(rr["organization_id"]).strip()
            )
    isolated_uids = {
        str(r.get("person_uid") or "")
        for r in unresolved_registrations
        if str(r.get("person_uid") or "").startswith("PERS-")
    }
    revoked_person_uids = {
        str(p.get("person_uid") or "")
        for p in persons
        if isinstance(p, Mapping) and p.get("person_uid")
        and (
            _p_uid := str(p.get("person_uid") or "").strip()
        )
        and (
            _p_orgs := tuple(pre_revocation_person_orgs.get(_p_uid, ()))
        ) is not None
        and any(
            applies(op, "person", _p_uid, _p_orgs)
            or (
                str(op.get("domain") or "").lower() in ("person", "persons")
                and str(op.get("record_id") or "") == _p_uid
                and (not _p_orgs or str(op.get("organization_id") or "") in _p_orgs)
            )
            for op in [*revocations, *deletions]
        )
    }
    if revoked_person_uids:
        persons = [
            p for p in persons
            if not (isinstance(p, Mapping) and str(p.get("person_uid") or "") in revoked_person_uids)
        ]
        isolated_uids |= revoked_person_uids
    for p in persons:
        if isinstance(p, dict):
            validate_display_slot_value(p.get("canonical_name"), slot_name="person.canonical_name")
            validate_display_slot_value(p.get("current_club"), slot_name="person.current_club")
            validate_display_slot_value(p.get("primary_club"), slot_name="person.primary_club")
            for t in p.get("role_tenures") or ():
                if isinstance(t, Mapping):
                    validate_display_slot_value(t.get("organization_name"), slot_name="tenure.organization_name")
                    validate_display_slot_value(t.get("club"), slot_name="tenure.club")
            _normalize_role_tenures(p, organizations=organizations)
    write_json(
        staging / "person_registry.json",
        {
            **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
            "persons": persons,
        },
    )
    if uid_remap:
        if (staging / "story_records.jsonl").is_file():
            stories_remapped = rewrite_rows_uid(_parse_json_or_jsonl_bytes((staging / "story_records.jsonl").read_bytes()), uid_remap)
            atomic(staging / "story_records.jsonl", jsonl_bytes(stories_remapped))
            stories = rewrite_rows_uid(stories, uid_remap)
        if (staging / "official_events.jsonl").is_file():
            orig_events = _parse_json_or_jsonl_bytes((staging / "official_events.jsonl").read_bytes())
            events_remapped = rewrite_rows_uid(orig_events, uid_remap)
            if events_remapped != orig_events:
                events_bytes = jsonl_bytes(events_remapped)
                atomic(staging / "official_events.jsonl", events_bytes)
                receipt_path = staging / EVIDENCE_RECEIPT
                if receipt_path.is_file():
                    receipt_fps = set(json.loads(receipt_path.read_bytes()))
                    for orig_ev, new_ev in zip(orig_events, events_remapped):
                        if orig_ev != new_ev and evidence_row_fingerprint(orig_ev) in receipt_fps:
                            receipt_fps.add(evidence_row_fingerprint(new_ev))
                    atomic(receipt_path, json.dumps(sorted(receipt_fps)).encode())
                    notices = OfficialEvents({
                        "official_events.jsonl": events_bytes,
                        EVIDENCE_RECEIPT: receipt_path.read_bytes(),
                    }).select({}, "public")[0]
    write_json(out / "refresh_identity_merges.json", {"merges": identity_merges, "uid_remap": uid_remap})
    if unresolved_registrations:
        write_json(out / "unresolved_registrations.json", {"registrations": unresolved_registrations})

    for path in [*staging.glob("season_stats*.json*"), *staging.glob("career_stats.json*"),
                 *(staging / "game_logs").glob("*.json*")]:
        path.unlink()
    glogs_dir = staging / "game_logs"
    norm_season, norm_games, stats_dispositions = _project_stats(
        source, history, previous, persons, organizations, identity_links, revocations, deletions,
        uid_remap=uid_remap,
    )
    from .game_stats import compute_match_key_players
    from .phase2_guardrails import (
        count_ten_year_undecided_rows,
        filter_sourced_relationships,
        withhold_and_flag_implausible_official_numbers,
    )
    from .refresh_inputs import deduplicate_match_results

    raw_match_results = _load_table_rows(staging, ("match_results.jsonl", "match_results.json"), ())
    _dedup_matches = deduplicate_match_results(raw_match_results, organizations=organizations)
    match_results_list: List[Dict[str, Any]] = []
    for _mr in _dedup_matches:
        _gid_mr = str(_mr.get("game_id") or "").strip()
        _mr_orgs = {
            str(_mr.get("home_org_id") or "").strip(),
            str(_mr.get("away_org_id") or "").strip(),
        } - {""}
        _mr_ops = [
            op for op in [*deletions, *revocations]
            if any(applies(op, "match_results", mid, _mr_orgs) for mid in (_gid_mr, str(_mr.get("record_id") or "").strip(), "*") if mid)
        ]
        if any("channels" not in op for op in _mr_ops):
            continue
        if _mr_ops:
            _mr = {**_mr, "public_rights_revoked": True}
        match_results_list.append(_mr)

    raw_combine_rows = _load_table_rows(staging, ("physical_combine_metrics.jsonl", "physical_combine_metrics.json"), ())
    filtered_combine_rows: List[Dict[str, Any]] = []
    for _cm in raw_combine_rows:
        if not isinstance(_cm, Mapping):
            continue
        _cm_rid = str(_cm.get("record_id") or "").strip()
        _cm_uid = str(_cm.get("person_uid") or "").strip()
        _cm_orgs = {
            str(_cm.get(k) or "").strip()
            for k in ("organization_id", "team_id", "club")
            if str(_cm.get(k) or "").strip()
        }
        _cm_ops = [
            op for op in [*deletions, *revocations]
            if any(
                applies(op, "physical_combine_metrics", mid, _cm_orgs)
                for mid in (_cm_rid, _cm_uid, "*")
                if mid
            )
        ]
        if any("channels" not in op for op in _cm_ops):
            continue
        if _cm_ops:
            _cm = {**_cm, "public_rights_revoked": True}
        filtered_combine_rows.append(dict(_cm))

    raw_rel_rows = _load_table_rows(staging, ("person_relationships.jsonl", "person_relationships.json"), ())
    sourced_relationships = filter_sourced_relationships(raw_rel_rows)
    if (staging / "person_relationships.jsonl").is_file() or sourced_relationships:
        atomic(staging / "person_relationships.jsonl", jsonl_bytes(sourced_relationships))

    _, clean_combine_rows, norm_games, _stats_anomalies = withhold_and_flag_implausible_official_numbers(
        {}, filtered_combine_rows, norm_games
    )
    withheld_anomalies_all: List[Dict[str, Any]] = list(_stats_anomalies)
    if (staging / "physical_combine_metrics.jsonl").is_file() or clean_combine_rows:
        atomic(staging / "physical_combine_metrics.jsonl", jsonl_bytes(clean_combine_rows))
    public_games_for_kp = [g for g in norm_games if stat_visible_to_tier(g, "public")]
    for mr in match_results_list:
        if str(mr.get("status") or "").strip().upper() == "FINAL":
            mr["key_players"] = compute_match_key_players(mr, public_games_for_kp)
    if (staging / "match_results.jsonl").is_file() or match_results_list:
        atomic(staging / "match_results.jsonl", jsonl_bytes(match_results_list))
    public_match_results = [project_public_stat_row(mr) for mr in match_results_list if stat_visible_to_tier(mr, "public")]
    public_combine_rows = [project_public_stat_row(cm) for cm in clean_combine_rows if stat_visible_to_tier(cm, "public")]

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
    # REQ-260 Stage 2: Ingest 10-year domestic CSV + identity_registry.json (21 clubs incl. ORG-CBA-BAYI)
    ten_year_lineage_inputs: List[Dict[str, Any]] = []
    undecided_by_org: Dict[str, List[Dict[str, Any]]] = {}
    verified_ten_year_rows: List[Dict[str, Any]] = []
    all_csv_rows: List[Dict[str, Any]] = []
    blocked_ten_year_targets: Set[str] = set()
    raw_domestic_csv_paths = sorted(
        {*staging.glob("*注册权威总表*.csv"), *staging.glob("*domestic*registration*.csv")}
    )
    if raw_domestic_csv_paths:
        import csv as _csv
        import io as _io
        id_reg_doc = (
            _read_json_if_exists(staging / "player_identity" / "identity_registry.json", None)
            or _read_json_if_exists(staging / "identity_registry.json", None)
        )
        if id_reg_doc is None:
            for item in [*history, source]:
                item_files = item.expanded_files() if hasattr(item, "expanded_files") else item.files
                for k_reg in ("player_identity/identity_registry.json", "identity_registry.json"):
                    if k_reg in item_files:
                        id_reg_doc = json.loads(item_files[k_reg].decode("utf-8"))
                        break
                if id_reg_doc is not None:
                    break
        csv_sha = ""
        verified_unmerge_rows = [
            u for u in unmerge_rows
            if isinstance(u, Mapping)
            and any(
                verified_evidence(item, str(u.get(pk) or "").strip().lower())
                for pk in ("authority_proof_sha256", "raw_sha256", "evidence_sha256")
                if str(u.get(pk) or "").strip()
                for item in (source, *history)
                if getattr(item, "manifest_sha", None) is not None
            )
        ]
        for csv_p in raw_domestic_csv_paths:
            raw_bytes = csv_p.read_bytes()
            csv_sha = hashlib.sha256(raw_bytes).hexdigest()
            for parsed_row in _csv.DictReader(_io.StringIO(raw_bytes.decode("utf-8-sig"))):
                parsed_row["_source_sha256"] = csv_sha
                all_csv_rows.append(parsed_row)
        if all_csv_rows:
            import copy as _copy
            verified_ten_year_rows, undecided_by_org, ten_year_lineage_inputs = ingest_ten_year_domestic_corpus(
                all_csv_rows, id_reg_doc, persons, organizations, source_sha256=csv_sha,
                unmerge_rows=unmerge_rows, revocations=revocations,
            )

            def _pre2025_bound_rks(rows: Sequence[Mapping[str, Any]]) -> Set[str]:
                rks: Set[str] = set()
                for row in rows:
                    if not isinstance(row, Mapping):
                        continue
                    rk = str(row.get("record_key") or "").strip()
                    uid = str(row.get("person_uid") or "").strip()
                    ms = str(row.get("season") or "").strip()
                    if rk and uid.startswith("PERS-") and len(ms) >= 4 and ms[:4].isdigit() and 2017 <= int(ms[:4]) <= 2024:
                        rks.add(rk)
                return rks

            if verified_unmerge_rows or revocations:
                _baseline_rows, _, _ = ingest_ten_year_domestic_corpus(
                    all_csv_rows, id_reg_doc, _copy.deepcopy(persons), _copy.deepcopy(organizations),
                    source_sha256=csv_sha, unmerge_rows=(), revocations=(),
                )
                _verified_ctrl_rows, _, _ = ingest_ten_year_domestic_corpus(
                    all_csv_rows, id_reg_doc, _copy.deepcopy(persons), _copy.deepcopy(organizations),
                    source_sha256=csv_sha, unmerge_rows=verified_unmerge_rows, revocations=revocations,
                )
                blocked_ten_year_targets = _pre2025_bound_rks(_baseline_rows) - _pre2025_bound_rks(_verified_ctrl_rows)
            for p in persons:
                if isinstance(p, dict):
                    _normalize_role_tenures(p, organizations=organizations)
            write_json(
                staging / "organization_profiles.json",
                {
                    **(org_doc if isinstance(org_doc, dict) and org_doc.get("schema") else {"schema": "cba-kb.organization-profiles.v1"}),
                    "organizations": organizations,
                },
            )
            write_json(
                out / "organization_profiles.json",
                {
                    **(org_doc if isinstance(org_doc, dict) and org_doc.get("schema") else {"schema": "cba-kb.organization-profiles.v1"}),
                    "organizations": organizations,
                },
            )
            write_json(
                staging / "person_registry.json",
                {
                    **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
                    "persons": persons,
                },
            )

    clubs = _discover_configured_clubs(staging, organizations)
    checkpoint = _read_json_if_exists(staging / "operational_checkpoint.json", {})
    observed_until = _resolve_authoritative_observed_until(source, history, staging, checkpoint)
    target_season = str(checkpoint.get("target_season") or "2026-2027")
    roster_ledger = _parse_json_or_jsonl_bytes((staging / "club_season_roster_ledger.jsonl").read_bytes()) if (staging / "club_season_roster_ledger.jsonl").is_file() else []
    if verified_ten_year_rows or undecided_by_org:
        master_rows = [
            *verified_ten_year_rows,
            *(row for rows_list in undecided_by_org.values() for row in rows_list),
        ]
    else:
        master_rows = [row for row in _load_table_rows(
            staging, ("master_rows.json", "master_rows.jsonl"), ("*注册权威总表*.csv", "master_rows.csv")
        ) if record_visible_to_tier(row, "public")]
    foreign_rows = [row for row in _load_table_rows(
        staging, ("foreign_rows.json", "foreign_rows.jsonl"), ("*外籍球员注册*.csv", "foreign_rows.csv")
    ) if record_visible_to_tier(row, "public")]
    identity_registry = _read_json_if_exists(staging / "identity_registry.json", None)
    from .common import coerce_int_metric, merge_non_empty_bio_fields

    def _normalize_bio_profiles_doc(raw_doc: Any) -> Any:
        if not isinstance(raw_doc, Mapping):
            return raw_doc
        if isinstance(raw_doc.get("profiles"), Mapping):
            merged_map: Dict[str, Dict[str, Any]] = {}
            for k, v in raw_doc["profiles"].items():
                if not isinstance(v, Mapping):
                    continue
                n_uid = str(uid_remap.get(k, k) if uid_remap else (v.get("person_uid") or k)).strip()
                row_v = dict(v)
                if n_uid:
                    row_v["person_uid"] = n_uid
                prev_v = merged_map.get(n_uid)
                merged_map[n_uid] = merge_non_empty_bio_fields(prev_v, row_v) if prev_v else merge_non_empty_bio_fields({}, row_v)
            return {**raw_doc, "profiles": merged_map}
        if isinstance(raw_doc.get("profiles"), list):
            raw_rows = rewrite_rows_uid(raw_doc["profiles"], uid_remap) if uid_remap else raw_doc["profiles"]
            merged_by_uid: Dict[str, Dict[str, Any]] = {}
            passthrough_bio: List[Any] = []
            for row in raw_rows:
                if not isinstance(row, Mapping):
                    passthrough_bio.append(row)
                    continue
                b_uid = str(row.get("person_uid") or "").strip()
                if not b_uid:
                    passthrough_bio.append(merge_non_empty_bio_fields({}, row))
                    continue
                prev_v = merged_by_uid.get(b_uid)
                merged_by_uid[b_uid] = merge_non_empty_bio_fields(prev_v, row) if prev_v else merge_non_empty_bio_fields({}, row)
            return {**raw_doc, "profiles": [*merged_by_uid.values(), *passthrough_bio]}
        remapped_flat: Dict[str, Any] = {}
        for k, v in raw_doc.items():
            nk = uid_remap.get(k, k) if uid_remap else k
            if isinstance(v, Mapping):
                prev_v = remapped_flat.get(nk)
                remapped_flat[nk] = merge_non_empty_bio_fields(prev_v, v) if isinstance(prev_v, Mapping) else merge_non_empty_bio_fields({}, v)
            else:
                remapped_flat[nk] = v
        return remapped_flat

    bio_profiles = _read_json_if_exists(staging / "person_bio_profiles.json", None) or _read_json_if_exists(staging / "bio_profiles.json", None)
    if bio_profiles is None and (staging / "person_bio_profiles.jsonl").is_file():
        bio_rows = rewrite_rows_uid(_parse_json_or_jsonl_bytes((staging / "person_bio_profiles.jsonl").read_bytes()), uid_remap)
        by_uid_bio: Dict[str, Dict[str, Any]] = {}
        for row in bio_rows:
            if isinstance(row, Mapping) and row.get("person_uid"):
                b_uid = str(row["person_uid"]).strip()
                prev_v = by_uid_bio.get(b_uid)
                by_uid_bio[b_uid] = merge_non_empty_bio_fields(prev_v, row) if prev_v else merge_non_empty_bio_fields({}, row)
        if by_uid_bio:
            bio_profiles = {"profiles": list(by_uid_bio.values())}
            write_json(staging / "person_bio_profiles.json", bio_profiles)
    elif isinstance(bio_profiles, Mapping):
        bio_profiles = _normalize_bio_profiles_doc(bio_profiles)
        write_json(staging / "person_bio_profiles.json", bio_profiles)
    raw_person_overseas = _load_table_rows(staging, ("person_overseas_tenures.json", "person_overseas_tenures.jsonl"), ())
    raw_overseas = _load_table_rows(staging, ("overseas_tenures.json", "overseas_tenures.jsonl"), ())
    overseas_tenures: List[Dict[str, Any]] = [
        r for r in raw_person_overseas if isinstance(r, dict) and str(r.get("tenure_type") or "").strip()
    ]
    for _ot in overseas_tenures:
        _ot_org = str(_ot.get("organization_name") or "").lower()
        if "national team" in _ot_org or "国家队" in _ot_org:
            _ot["tenure_type"] = "NATIONAL_TEAM"
    if overseas_tenures:
        for _ot_fname in ("person_overseas_tenures.jsonl", "overseas_tenures.jsonl"):
            if (staging / _ot_fname).is_file():
                atomic(staging / _ot_fname, jsonl_bytes(overseas_tenures))
    overseas_profile_links_absorbed: List[Dict[str, Any]] = []
    for r in raw_overseas:
        if not isinstance(r, dict):
            continue
        if str(r.get("tenure_type") or "").strip():
            if not raw_person_overseas:
                overseas_tenures.append(r)
        else:
            overseas_profile_links_absorbed.append(r)

    from .youth_tenure import YouthTenureError, validate_youth_national_tenure

    raw_youth = _load_table_rows(staging, ("youth_national_tenures.json", "youth_national_tenures.jsonl"), ())
    youth_tenures: List[Dict[str, Any]] = []
    youth_placeholders_isolated: List[Dict[str, Any]] = []
    for r in raw_youth:
        if not isinstance(r, dict):
            continue
        try:
            validate_youth_national_tenure(r)
            youth_tenures.append(r)
        except YouthTenureError:
            youth_placeholders_isolated.append(r)
    staff_snapshots = _load_table_rows(staging, ("staff_snapshots.json", "staff_snapshots.jsonl"), ())
    social_profiles_doc = _read_json_if_exists(staging / "social_profiles.json", {})
    social_posts = _load_table_rows(staging, ("social_posts.jsonl", "social_posts.json"), ())
    confirmed_minor_uids = {
        str(p.get("person_uid") or "")
        for p in persons
        if isinstance(p, Mapping)
        and p.get("person_uid")
        and classify_person_age_status(p, reference_year=reference_year, observed_until=observed_until) == "MINOR"
    }
    unknown_age_uids = {
        str(p.get("person_uid") or "")
        for p in persons
        if isinstance(p, Mapping)
        and p.get("person_uid")
        and classify_person_age_status(p, reference_year=reference_year, observed_until=observed_until) == "UNKNOWN_AGE"
    }
    minor_blocked_posts: List[Dict[str, Any]] = []
    filtered_posts: List[Dict[str, Any]] = []
    for row in social_posts:
        p_uid = str(row.get("person_uid") or "")
        if p_uid and p_uid in confirmed_minor_uids:
            minor_blocked_posts.append(row)
            continue
        if any(
            applies(op, "social_post", row.get("post_id"), (row.get("organization_id"), row.get("person_uid")))
            for op in [*revocations, *deletions]
        ):
            continue
        if p_uid and p_uid in unknown_age_uids:
            # Fail-closed on public export for unknown age while preserving authorized internal tiers
            downgraded = dict(row)
            if downgraded.get("visibility") in (None, "", "public_safe"):
                downgraded["visibility"] = "club_media"
            if isinstance(downgraded.get("rights"), Mapping):
                downgraded["rights"] = {**downgraded["rights"], "public_export_allowed": False}
            filtered_posts.append(downgraded)
            continue
        filtered_posts.append(row)
    if confirmed_minor_uids and isinstance(social_profiles_doc, dict) and isinstance(social_profiles_doc.get("profiles"), list):
        social_profiles_doc["profiles"] = [
            prof for prof in social_profiles_doc["profiles"]
            if str(prof.get("person_uid") or "") not in confirmed_minor_uids
        ]
        write_json(staging / "social_profiles.json", social_profiles_doc)
    if filtered_posts != social_posts or uid_remap:
        staged_posts = staging / "social_posts.json"
        staged_posts.unlink(missing_ok=True)
        remapped_posts = rewrite_rows_uid(filtered_posts, uid_remap)
        if remapped_posts or (staging / "social_posts.jsonl").is_file():
            atomic(staging / "social_posts.jsonl", jsonl_bytes(remapped_posts))
        social_posts = remapped_posts
    else:
        social_posts = filtered_posts
        if social_posts and not (staging / "social_posts.jsonl").is_file():
            atomic(staging / "social_posts.jsonl", jsonl_bytes(social_posts))
    from .content_envelope import normalize_content_envelopes

    raw_envelopes = _load_table_rows(staging, ("content_envelopes.jsonl", "content_envelopes.json"), ())
    content_envelopes_list = normalize_content_envelopes(raw_envelopes)
    if content_envelopes_list or (staging / "content_envelopes.jsonl").is_file():
        atomic(staging / "content_envelopes.jsonl", jsonl_bytes(content_envelopes_list))
    raw_news_articles = _load_table_rows(staging, ("news_articles.jsonl", "news_articles.json"), ())
    if raw_news_articles or (staging / "news_articles.jsonl").is_file():
        atomic(staging / "news_articles.jsonl", jsonl_bytes(raw_news_articles))
    roster_ledger = rewrite_rows_uid(roster_ledger, uid_remap)
    master_rows = rewrite_rows_uid(master_rows, uid_remap)
    foreign_rows = rewrite_rows_uid(foreign_rows, uid_remap)
    source_quarantine = Counter()
    req260_conflicts: List[Dict[str, Any]] = []
    req260_reg_dispositions: List[tuple[str, str, str]] = []
    req260_canonical_facts: List[Dict[str, Any]] = []
    managed_registrations, registration_transitions = _apply_collector_projection(
        source, history, out, previous, staging, observed_until, target_season, persons, clubs, roster_ledger,
        master_rows, foreign_rows, staff_snapshots, social_profiles_doc, identity_links, source_quarantine,
        revocations, deletions, uid_remap=uid_remap, isolated_uids=isolated_uids,
        conflicts_out=req260_conflicts, dispositions_out=req260_reg_dispositions,
        canonical_facts_out=req260_canonical_facts,
    )
    _effective_roster_ledger = (
        _parse_json_or_jsonl_bytes((staging / "club_season_roster_ledger.jsonl").read_bytes())
        if (staging / "club_season_roster_ledger.jsonl").is_file()
        else roster_ledger
    )
    # REQ-262 Module 1: Single temporal active state machine + strip bio dynamic override + C8 bio.evidence_refs dedup
    _active_target_by_uid: Dict[str, str] = {}
    _last_reg_by_uid: Dict[str, tuple[str, str]] = {}
    _player_uids_evidence: set[str] = set()
    _org_name_map = {
        str(c.get("organization_id") or "").strip(): str(c.get("canonical_name") or c.get("short_name") or "").strip()
        for c in clubs
        if isinstance(c, Mapping) and c.get("organization_id")
    }

    def _record_reg(uid_v: Any, season_v: Any, club_v: Any, oid_v: Any, active_v: bool) -> None:
        suid = str(uid_v or "").strip()
        sseason = str(season_v or "").strip()
        raw_oid_s = str(oid_v or "").strip()
        raw_club_s = str(club_v or "").strip()
        sclub = (
            _org_name_map.get(raw_club_s)
            or (raw_club_s if raw_club_s and not raw_club_s.startswith("ORG-") else "")
            or _org_name_map.get(raw_oid_s)
            or raw_club_s
        )
        if not suid or not sclub:
            return
        if active_v and sseason == target_season:
            _active_target_by_uid[suid] = sclub
        if sseason:
            prev_lr = _last_reg_by_uid.get(suid)
            if prev_lr is None or sseason >= prev_lr[0]:
                _last_reg_by_uid[suid] = (sseason, sclub)

    for _r in roster_ledger:
        if not isinstance(_r, Mapping):
            continue
        _ruid = str(_r.get("person_uid") or "").strip()
        _rstatus = str(_r.get("status") or "ACTIVE").strip().upper()
        _is_act = _rstatus not in ("CANCELLED", "DEPARTED", "REVOKED")
        _record_reg(_ruid, _r.get("season"), _r.get("club") or _r.get("organization_name"), _r.get("organization_id"), _is_act)
        if _ruid and str(_r.get("role") or "PLAYER").strip().upper() == "PLAYER":
            _player_uids_evidence.add(_ruid)
    for _r in master_rows:
        if isinstance(_r, Mapping) and _r.get("identity_track") != "UNDECIDED":
            _ruid = str(_r.get("person_uid") or _r.get("player_uid") or "").strip()
            _record_reg(_ruid, _r.get("season"), _r.get("club_official") or _r.get("organization_name"), _r.get("organization_id"), True)
            if _ruid:
                _player_uids_evidence.add(_ruid)
    for _r in foreign_rows:
        if isinstance(_r, Mapping) and _r.get("identity_track") != "UNDECIDED":
            _ruid = str(_r.get("person_uid") or _r.get("player_uid") or "").strip()
            _record_reg(_ruid, _r.get("season"), _r.get("club") or _r.get("organization_name"), _r.get("organization_id"), True)
            if _ruid:
                _player_uids_evidence.add(_ruid)
    for _r in norm_season:
        if isinstance(_r, Mapping) and _r.get("person_uid"):
            _player_uids_evidence.add(str(_r["person_uid"]).strip())
    for _r in staff_snapshots:
        if isinstance(_r, Mapping) and _r.get("identity_track") != "UNDECIDED":
            _record_reg(_r.get("person_uid"), _r.get("season"), _r.get("club") or _r.get("organization_name"), _r.get("organization_id"), True)

    from .person_registry import CHRONICLER_ROLES as _CHRONICLER_ROLES

    _bio_by_uid: Dict[str, Mapping[str, Any]] = {}
    if isinstance(bio_profiles, Mapping):
        _raw_bios = bio_profiles.get("profiles")
        if isinstance(_raw_bios, list):
            for _b in _raw_bios:
                if isinstance(_b, Mapping) and _b.get("person_uid"):
                    _bio_by_uid[str(_b["person_uid"]).strip()] = _b
        elif isinstance(_raw_bios, Mapping):
            for _b in _raw_bios.values():
                if isinstance(_b, Mapping) and _b.get("person_uid"):
                    _bio_by_uid[str(_b["person_uid"]).strip()] = _b
        else:
            for _b in bio_profiles.values():
                if isinstance(_b, Mapping) and _b.get("person_uid"):
                    _bio_by_uid[str(_b["person_uid"]).strip()] = _b

    _person_state_by_uid: Dict[str, Dict[str, Any]] = {}
    for _p in persons:
        if not isinstance(_p, dict) or not _p.get("person_uid"):
            continue
        _puid = str(_p["person_uid"]).strip()
        _bio_row = _bio_by_uid.get(_puid) or {}
        _p_roles_set = {
            str(r).strip().upper()
            for r in (
                _p.get("primary_role"),
                _p.get("entity_role"),
                *(_p.get("roles") or ()),
                _bio_row.get("primary_role"),
                _bio_row.get("current_role"),
            )
            if r
        }
        _is_chronicler = bool(_p_roles_set & _CHRONICLER_ROLES)

        if _is_chronicler:
            # Protect CHRONICLER club association without rendering player-only 现效力球队
            _eff_club = _p.get("current_club") or _bio_row.get("current_club")
            if _eff_club:
                _p["current_club"] = _eff_club
        elif _puid in managed_registrations:
            _eff_club = _p.get("current_club")
        else:
            _eff_club = _active_target_by_uid.get(_puid)
            if not _eff_club and _bio_row.get("current_club") and _bio_row.get("current_club_season") == target_season:
                _eff_club = _bio_row.get("current_club")
            _p["current_club"] = _eff_club

        if not _eff_club and not _is_chronicler:
            _orig_club = str(_p.get("current_club") or "").strip()
            _p["current_club"] = None
            _lr = _last_reg_by_uid.get(_puid)
            if _lr is None:
                for _t in _p.get("role_tenures") or ():
                    if isinstance(_t, Mapping):
                        _ts = str(_t.get("season_end") or _t.get("season_start") or "").strip()
                        _tc = str(_t.get("organization_name") or _org_name_map.get(str(_t.get("organization_id") or "").strip()) or "").strip()
                        if _ts and _tc and (_lr is None or _ts >= _lr[0]):
                            _lr = (_ts, _tc)
            _bio_lr_club = str(_bio_row.get("last_registered_club") or "").strip()
            _bio_lr_season = str(_bio_row.get("registered_season") or "").strip()
            if _bio_lr_club and _bio_lr_season and (_lr is None or _bio_lr_season > _lr[0]):
                _lr = (_bio_lr_season, _bio_lr_club)
            if _lr is not None:
                _p["last_registered_season"] = _lr[0]
                _p["last_registered_club"] = _lr[1]
            elif _orig_club and not _p.get("last_registered_club"):
                _p["last_registered_club"] = _orig_club
            if _bio_row.get("last_registered_organization_id") and not _p.get("last_registered_organization_id"):
                _p["last_registered_organization_id"] = _bio_row["last_registered_organization_id"]
        _eff_role = _p.get("primary_role") or ((_p.get("roles") or [None])[0]) or _p.get("entity_role")
        if not _eff_role and _puid in _player_uids_evidence:
            _eff_role = "PLAYER"
        if _eff_role and not _p.get("primary_role"):
            _p["primary_role"] = _eff_role
        if _eff_role and not _p.get("roles"):
            _p["roles"] = [_eff_role]
        _person_state_by_uid[_puid] = _p

    write_json(
        staging / "person_registry.json",
        {
            **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
            "persons": persons,
        },
    )

    _bio_reported_clubs: Dict[str, Dict[str, Any]] = {}
    if isinstance(bio_profiles, dict):
        _bio_items: list[dict] = []
        if isinstance(bio_profiles.get("profiles"), list):
            _bio_items = [b for b in bio_profiles["profiles"] if isinstance(b, dict)]
        elif isinstance(bio_profiles.get("profiles"), Mapping):
            _bio_items = [b for b in bio_profiles["profiles"].values() if isinstance(b, dict)]
        else:
            _bio_items = [b for b in bio_profiles.values() if isinstance(b, dict)]
        for _b in _bio_items:
            _buid = str(_b.get("person_uid") or "").strip()
            if not _buid:
                continue
            _raw_bio_club = _b.get("api_reported_club") or _b.get("current_club")
            if _raw_bio_club:
                _bio_reported_clubs[_buid] = {
                    "person_uid": _buid,
                    "bio_reported_club": str(_raw_bio_club).strip(),
                    "registered_season": _b.get("registered_season"),
                }
            if _buid in _person_state_by_uid:
                _b["current_club"] = _person_state_by_uid[_buid].get("current_club")
            for _mk, _msuf in (("height_cm", "cm"), ("weight_kg", "kg")):
                if _mk in _b:
                    _coerced_m = coerce_int_metric(_b.get(_mk), suffix=_msuf)
                    if _coerced_m is not None:
                        _b[_mk] = _coerced_m
            if isinstance(_b.get("evidence_refs"), list):
                _dedup_bio_refs: list[Any] = []
                _seen_bio_keys: set[Any] = set()
                for _ref in _b["evidence_refs"]:
                    if isinstance(_ref, Mapping):
                        _bk: Any = (
                            str(_ref.get("source_url") or "").strip(),
                            str(_ref.get("source_kind") or "").strip(),
                            tuple(sorted(str(x) for x in (_ref.get("fields") or ()))),
                        )
                    else:
                        _bk = str(_ref)
                    if _bk not in _seen_bio_keys:
                        _seen_bio_keys.add(_bk)
                        _dedup_bio_refs.append(_ref)
                _b["evidence_refs"] = _dedup_bio_refs
        if isinstance(bio_profiles.get("profiles"), list):
            clean_bio_list, _, _, _bio_anomalies = withhold_and_flag_implausible_official_numbers(
                bio_profiles["profiles"], (), ()
            )
            bio_profiles["profiles"] = clean_bio_list
            withheld_anomalies_all.extend(_bio_anomalies)
        write_json(staging / "person_bio_profiles.json", bio_profiles)
    atomic(staging / "withheld_anomalies.jsonl", jsonl_bytes(withheld_anomalies_all))
    # REQ-261 A5: Ingest sibling unresolved_registrations.jsonl (UNDECIDED plain-text track, 0 guessed PERS-*)
    from .club_registry import ClubRegistry
    from .canonical_projection import (
        clean_foreign_english_name,
        deduplicate_cross_source_domestic_rows,
        deduplicate_cross_source_foreign_rows,
        normalize_coach_role_code,
        normalize_registration_status_zh,
    )
    from .refresh_inputs import verified_evidence as _verified_evidence
    _club_reg_a5 = ClubRegistry(clubs)
    _orgs_by_id_a5 = {
        str(c.get("organization_id") or "").strip(): c
        for c in clubs
        if isinstance(c, Mapping) and c.get("organization_id")
    }
    _unresolved_file_items: List[tuple[Any, Dict[str, Any]]] = []
    for _src_item in [*history, source]:
        if "unresolved_registrations.jsonl" in _src_item.files:
            for _parsed_u in json_objects(
                _src_item.files["unresolved_registrations.jsonl"], "UNRESOLVED_REGISTRATION_INPUT_INVALID"
            ):
                _unresolved_file_items.append((_src_item, _parsed_u))
    _unresolved_lineage_by_rk: Dict[str, Dict[str, Any]] = {}
    for _u_idx, (_u_src_item, _u_row) in enumerate(_unresolved_file_items):
        if not isinstance(_u_row, Mapping):
            continue
        _u_name = str(_u_row.get("canonical_name") or _u_row.get("player") or _u_row.get("person_name") or "").strip()
        _u_season = str(_u_row.get("season") or "").strip()
        if not (_u_name and _u_season):
            continue
        _raw_oid = str(_u_row.get("organization_id") or "").strip()
        _u_oid = _raw_oid if _raw_oid in _orgs_by_id_a5 else ""
        if not _u_oid:
            _res_club = _club_reg_a5.resolve_strict(
                _raw_oid or _u_row.get("club_official") or _u_row.get("club"), season=_u_season
            )
            if _res_club.is_resolved and _res_club.organization_id in _orgs_by_id_a5:
                _u_oid = _res_club.organization_id
        _u_sha = str(
            _u_row.get("raw_sha256")
            or _u_row.get("identity_evidence_sha256")
            or hashlib.sha256(json.dumps(_u_row, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        ).strip().lower()
        if len(_u_sha) != 64:
            _u_sha = hashlib.sha256(json.dumps(_u_row, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        _u_rk = f"unresolved_reg:{_u_oid or 'UNKNOWN'}:{_u_season}:{_u_idx}:{_u_name}"
        # Strict public export, evidence, revocation & deletion guard (mirrors formal registration_roster)
        _u_evidenced = _verified_evidence(_u_src_item, _u_row.get("raw_sha256"))
        _u_rights = _u_row.get("rights")
        _u_vis = _u_row.get("visibility")
        _u_rights_ok = (
            (isinstance(_u_rights, Mapping) and _u_rights.get("public_export_allowed") is True and str(_u_vis or "").strip() == "public_safe")
            or ("rights" not in _u_row and "visibility" not in _u_row)
        )
        _u_revoked_or_deleted = any(
            applies(op, "registration", _u_row.get("record_id") or _u_rk, (_u_oid, _u_row.get("person_uid")))
            for op in [*revocations, *deletions]
        )
        _u_public_allowed = bool(
            _u_oid
            and _u_evidenced
            and _u_src_item.manifest_sha is not None
            and _u_rights_ok
            and not _u_revoked_or_deleted
        )
        if not _u_public_allowed:
            ten_year_lineage_inputs.append(
                {
                    "input_id": _u_rk,
                    "domain": "unresolved_registrations",
                    "disposition": "RESTRICTED",
                    "output_ids": [],
                    "source_sha256": _u_sha,
                }
            )
            continue
        _u_org_name = str(_orgs_by_id_a5[_u_oid].get("canonical_name") or _orgs_by_id_a5[_u_oid].get("short_name") or "")
        _u_reg_type = str(_u_row.get("registration_type") or "").strip().upper()
        _u_raw_role = str(_u_row.get("role") or "").strip()
        _u_role_code = normalize_coach_role_code(_u_raw_role) if _u_raw_role else "PLAYER"
        _u_st_raw = str(_u_row.get("registration_status_raw") or _u_row.get("registration_status") or "注册完成").strip()
        _u_st_code, _u_st_zh = normalize_registration_status_zh(_u_row.get("status"), _u_st_raw)
        _u_raw_prio = _u_row.get("source_priority")
        try:
            _u_prio = int(_u_raw_prio) if _u_raw_prio is not None else 100
        except (TypeError, ValueError):
            _u_prio = 100
        if _u_reg_type in {"COACH", "STAFF"} or (_u_raw_role and _u_role_code != "PLAYER"):
            staff_snapshots.append(
                {
                    "record_key": _u_rk,
                    "organization_id": _u_oid,
                    "organization_name": _u_org_name,
                    "season": _u_season,
                    "person_uid": None,
                    "person_name": _u_name,
                    "role": _u_role_code if _u_role_code != "PLAYER" else "STAFF",
                    "identity_track": "UNDECIDED",
                    "published_at": _u_row.get("published_at"),
                    "source_url": _u_row.get("source_url"),
                    "source_priority": _u_prio,
                    "_source_sha256": _u_sha,
                }
            )
            ten_year_lineage_inputs.append(
                {
                    "input_id": _u_rk,
                    "domain": "unresolved_registrations",
                    "disposition": "PROJECTED_ACTIVE",
                    "output_ids": [f"club:{_u_oid}"],
                    "source_sha256": _u_sha,
                }
            )
        elif _u_reg_type == "FOREIGN":
            _u_en_clean = clean_foreign_english_name(
                _u_row.get("player_en") or _u_row.get("player_name_en"),
                zh_name=_u_name,
            )
            foreign_rows.append(
                {
                    "record_key": _u_rk,
                    "organization_id": _u_oid,
                    "club_official": _u_org_name,
                    "organization_name": _u_org_name,
                    "season": _u_season,
                    "player_uid": None,
                    "person_uid": None,
                    "player_zh": _u_name,
                    "player_en": _u_en_clean,
                    "registration_type": "FOREIGN",
                    "status_code": _u_st_code,
                    "registration_status": _u_st_code,
                    "registration_status_raw": _u_st_raw,
                    "display_status": _u_st_zh,
                    "identity_track": "UNDECIDED",
                    "published_at": _u_row.get("published_at"),
                    "source_url": _u_row.get("source_url"),
                    "source_priority": _u_prio,
                    "field_states": _u_row.get("field_states") if isinstance(_u_row.get("field_states"), Mapping) else {},
                    "_source_sha256": _u_sha,
                }
            )
            _unresolved_lineage_by_rk[_u_rk] = {
                "input_id": _u_rk,
                "domain": "unresolved_registrations",
                "disposition": "PROJECTED_ACTIVE",
                "output_ids": [f"club:{_u_oid}"],
                "source_sha256": _u_sha,
            }
        else:
            master_rows.append(
                {
                    "record_key": _u_rk,
                    "organization_id": _u_oid,
                    "club_official": _u_org_name,
                    "organization_name": _u_org_name,
                    "season": _u_season,
                    "person_uid": None,
                    "player_uid": None,
                    "player": _u_name,
                    "player_name": _u_name,
                    "registration_type": "DOMESTIC",
                    "contract_category": str(_u_row.get("contract_category") or "").strip() or None,
                    "contract_expires_on": _u_row.get("contract_expires_on"),
                    "contract_term_raw": str(_u_row.get("contract_term_raw") or "").strip() or None,
                    "former_club_raw": str(_u_row.get("former_club_raw") or "").strip() or None,
                    "registration_stage": str(_u_row.get("registration_stage") or "").strip(),
                    "registration_method": str(_u_row.get("registration_method") or "").strip(),
                    "status_code": _u_st_code,
                    "registration_status": _u_st_code,
                    "registration_status_raw": _u_st_raw,
                    "display_status": _u_st_zh,
                    "identity_track": "UNDECIDED",
                    "published_at": _u_row.get("published_at"),
                    "source_url": _u_row.get("source_url"),
                    "source_priority": _u_prio,
                    "field_states": _u_row.get("field_states") if isinstance(_u_row.get("field_states"), Mapping) else {},
                    "_source_sha256": _u_sha,
                }
            )
            _unresolved_lineage_by_rk[_u_rk] = {
                "input_id": _u_rk,
                "domain": "unresolved_registrations",
                "disposition": "PROJECTED_ACTIVE",
                "output_ids": [f"club:{_u_oid}"],
                "source_sha256": _u_sha,
            }

    _apply_staff_projection(staging, clubs, staff_snapshots, extra_inputs=[*history, source])
    # REQ-265 M1-2: Enforce FK organization_id normalization on master_rows & foreign_rows before dedup
    for _row_list in (master_rows, foreign_rows):
        for _r in _row_list:
            if not isinstance(_r, dict):
                continue
            _cur_oid = str(_r.get("organization_id") or "").strip().upper()
            if not _cur_oid.startswith("ORG-CBA-"):
                _r_season = str(_r.get("season") or "").strip() or None
                for _ck in ("organization_id", "club_official", "organization_name", "club"):
                    _cval = str(_r.get(_ck) or "").strip()
                    if not _cval:
                        continue
                    _cres = _club_reg_a5.resolve_strict(_cval, season=_r_season)
                    if _cres.is_resolved and _cres.organization_id:
                        _r["organization_id"] = _cres.organization_id
                        break
    for _fr in foreign_rows:
        if isinstance(_fr, dict):
            _f_zh = str(_fr.get("player_zh") or _fr.get("canonical_name") or _fr.get("player_name") or "").strip()
            for _enk in ("player_en", "player_name_en"):
                if _enk in _fr:
                    _fr[_enk] = clean_foreign_english_name(_fr.get(_enk), zh_name=_f_zh)

    # REQ-260-2 / REQ-261: Cross-source same-season domestic & foreign deduplication + ABSORBED_SAME_EVENT accounting
    _dedup_fallback_sha = str(source.manifest_sha or hashlib.sha256(b"cross-source-dedup").hexdigest())
    _absorbed_rks: set[str] = set()
    if master_rows:
        master_rows, _abs_dom_inputs, _cross_dom_conflicts = deduplicate_cross_source_domestic_rows(
            master_rows, fallback_sha256=_dedup_fallback_sha
        )
        ten_year_lineage_inputs.extend(_abs_dom_inputs)
        for _ai in _abs_dom_inputs:
            _iid = str(_ai.get("input_id") or "")
            for _rk_u in _unresolved_lineage_by_rk:
                if _rk_u in _iid:
                    _absorbed_rks.add(_rk_u)
        req260_conflicts.extend(_cross_dom_conflicts)
    if foreign_rows:
        foreign_rows, _abs_for_inputs = deduplicate_cross_source_foreign_rows(
            foreign_rows, fallback_sha256=_dedup_fallback_sha
        )
        ten_year_lineage_inputs.extend(_abs_for_inputs)
        for _ai in _abs_for_inputs:
            _iid = str(_ai.get("input_id") or "")
            for _rk_u in _unresolved_lineage_by_rk:
                if _rk_u in _iid:
                    _absorbed_rks.add(_rk_u)
    for _rk_u, _lin_entry in _unresolved_lineage_by_rk.items():
        if _rk_u not in _absorbed_rks:
            ten_year_lineage_inputs.append(_lin_entry)

    # REQ-263 Module A2: 3-tier deterministic 10-year registration anchoring & role_tenures backfill
    if master_rows:
        _newly_anchored_cnt = _anchor_ten_year_registrations(
            master_rows,
            persons=persons,
            roster_ledger=roster_ledger,
            season_stats=norm_season,
            game_logs=norm_games,
            organizations=clubs,
        )
        if _newly_anchored_cnt > 0:
            write_json(
                staging / "person_registry.json",
                {
                    **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
                    "persons": persons,
                },
            )

    # Persist updated master_rows (containing full atomic contract fields) into staging for MCP shards
    if master_rows:
        _unmerged_pers_uids = {
            str(u.get("person_uid") or "").strip()
            for u in (unmerge_rows or ())
            if isinstance(u, Mapping) and u.get("person_uid")
        } | set(isolated_uids or ())
        _persisted_master = []
        for _mrow in master_rows:
            if isinstance(_mrow, dict):
                _surl = str(_mrow.get("source_url") or "").strip()
                if _surl.lower().startswith("<redacted-") and _surl.endswith(">"):
                    _mrow["source_url"] = ""
                _muid = str(_mrow.get("person_uid") or _mrow.get("player_uid") or "").strip()
                if _muid and _muid in _unmerged_pers_uids and str(_mrow.get("season") or "").strip() == target_season:
                    continue
                _persisted_master.append(_mrow)
        master_rows = _persisted_master
        atomic(staging / "master_rows.jsonl", jsonl_bytes(master_rows))
    if foreign_rows:
        for _frow in foreign_rows:
            if isinstance(_frow, dict):
                _surl = str(_frow.get("source_url") or "").strip()
                if _surl.lower().startswith("<redacted-") and _surl.endswith(">"):
                    _frow["source_url"] = ""
        atomic(staging / "foreign_rows.jsonl", jsonl_bytes(foreign_rows))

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
    for person in persons:
        if not isinstance(person, Mapping):
            continue
        puid = str(person.get("person_uid") or "").strip()
        if not puid:
            continue
        for t in person.get("role_tenures") or ():
            if not isinstance(t, Mapping):
                continue
            t_oid = str(t.get("organization_id") or "").strip()
            if not t_oid:
                continue
            t_start = str(t.get("season_start") or t.get("season") or "").strip()
            t_end = str(t.get("season_end") or t.get("season") or t_start).strip()
            if t_start and t_end and t_start <= previous_season <= t_end:
                historic_uids_by_org[t_oid].add(puid)
    retired = {
        person.get("person_uid") for person in persons if isinstance(person, Mapping)
        and not str(person.get("current_club") or "").strip()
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
        if isinstance(row, Mapping) and row.get("identity_track") != "UNDECIDED":
            _add_query(row.get("player_uid") or row.get("player") or row.get("player_name"))
    for row in foreign_rows:
        if isinstance(row, Mapping) and row.get("identity_track") != "UNDECIDED":
            _add_query(row.get("player_uid") or row.get("player_zh") or row.get("player_en"))
    for row in roster_ledger:
        if isinstance(row, Mapping) and row.get("identity_track") != "UNDECIDED":
            _add_query(row.get("person_uid") or row.get("player_name") or row.get("canonical_name"))
    for row in staff_snapshots:
        if isinstance(row, Mapping) and row.get("identity_track") != "UNDECIDED":
            _add_query(row.get("person_uid") or row.get("person_name") or row.get("canonical_name"))

    all_person_cards: List[Dict[str, Any]] = []
    seen_built_keys: set[str] = set()
    unresolved_person_queries: List[Dict[str, str]] = []
    registry_query_set = {
        str(p.get("person_uid") or p.get("canonical_name") or "").strip().casefold()
        for p in persons
        if isinstance(p, Mapping) and (p.get("person_uid") or p.get("canonical_name"))
    }
    person_registry_arg = {
        **(dict(reg_doc) if isinstance(reg_doc, Mapping) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
        "persons": persons,
    }
    verified_master_for_pool = [r for r in master_rows if not isinstance(r, Mapping) or r.get("identity_track") != "UNDECIDED"]
    shared_candidate_pool = _build_candidate_pool(
        master_rows=verified_master_for_pool, foreign_rows=foreign_rows, identity_registry=identity_registry,
        person_registry=person_registry_arg, season=target_season, roster_ledger=roster_ledger,
    )
    exact_candidates = defaultdict(list)
    for candidate in shared_candidate_pool:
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

    public_stats = [project_public_stat_row(row) for row in norm_season if stat_visible_to_tier(row, "public")]
    public_games = [project_public_stat_row(row) for row in norm_games if stat_visible_to_tier(row, "public")]
    def _has_verified_public_overseas_ref(ot: Mapping[str, Any]) -> bool:
        raw_refs = list(ot.get("evidence_refs") or [])
        if isinstance(ot.get("evidence_ref"), Mapping):
            raw_refs.append(ot["evidence_ref"])
        return any(
            isinstance(_r, Mapping)
            and bool(_r.get("raw_sha256"))
            and _r.get("evidence_verification") != "UNVERIFIED_MISSING_RAW_SHA256"
            for _r in raw_refs
        )

    _public_overseas_tenures = [
        _ot for _ot in overseas_tenures
        if isinstance(_ot, Mapping)
        and _ot.get("rights_verified") is not False
        and _ot.get("rights_tier") == "D01_FACTUAL_INDEX_ONLY"
        and _has_verified_public_overseas_ref(_ot)
    ]
    for q in person_queries:
        candidates = exact_candidates.get(q, [])
        resolved = candidates[0] if q.startswith("PERS-") and len(candidates) == 1 else None
        local_registry, local_roster = person_registry_arg, _effective_roster_ledger
        if resolved is not None and q in registry_by_uid:
            local_registry = {**person_registry_arg, "persons": [registry_by_uid[q]]}
            local_roster = [
                r for r in _effective_roster_ledger
                if isinstance(r, Mapping) and str(r.get("person_uid") or "").strip() == q
            ]
            if not local_roster and q not in managed_registrations:
                name = str(resolved.get("player_name") or "").strip().casefold()
                local_roster = roster_by_name[name]
        pcard = build_person_card(
            q,
            season=target_season,
            master_rows=master_rows,
            foreign_rows=foreign_rows,
            identity_registry=identity_registry,
            season_stats_records=public_stats,
            game_stats_records=public_games,
            person_registry=local_registry,
            story_records=stories,
            person_bio_profiles=bio_profiles if isinstance(bio_profiles, Mapping) else None,
            overseas_tenures=_public_overseas_tenures or None,
            youth_national_tenures=youth_tenures or None,
            social_profiles=social_profiles_doc if social_profiles_doc else None,
            social_posts=social_posts or None,
            roster_ledger=local_roster or None,
            resolved_candidate=resolved,
            managed_current_club=(registry_by_uid.get(q) or {}).get("current_club") if q in registry_by_uid else "",
            visibility="public_safe",
            card_style="wiki_v241",
            output_dir=cards_dir / "persons",
            precomputed_pool=shared_candidate_pool,
            match_results=public_match_results or None,
            combine_metrics=public_combine_rows or None,
            withheld_anomalies=withheld_anomalies_all or None,
            data_quality_flags=sorted({
                str(a.get("flag") or "")
                for a in withheld_anomalies_all
                if str(a.get("person_uid") or "") == q and a.get("flag")
            }) or None,
        )
        if pcard.get("status") != "BUILT":
            status_val = str(pcard.get("status") or "UNKNOWN")
            if q.casefold() in registry_query_set:
                raise ValueError("REFRESH_PERSON_CARD_BUILD_FAILED")
            unresolved_person_queries.append({"status": status_val})
            continue
        dedup_key = str(pcard.get("person_uid") or pcard.get("person_name") or "").strip().casefold()
        if dedup_key and dedup_key in seen_built_keys:
            continue
        if dedup_key:
            seen_built_keys.add(dedup_key)
        _append_registration_sources(pcard, roster_by_person.get(pcard.get("person_uid"), ()))
        _append_notices(pcard, notices_by_person.get(pcard.get("person_uid"), []))
        all_person_cards.append(pcard)

    master_seasons_by_org: Dict[str, set[str]] = defaultdict(set)
    for m_row in master_rows:
        if isinstance(m_row, Mapping):
            m_oid = str(m_row.get("organization_id") or "").strip()
            m_s = str(m_row.get("season") or "").strip()
            if m_oid and m_s:
                master_seasons_by_org[m_oid].add(m_s)

    # Load optional institutional coach_role_facets (e.g. club_appointed_role vs league_listed_role)
    facets_by_org: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    _facet_sources: List[Mapping[str, Any]] = []
    _staged_facets_doc = _read_json_if_exists(staging / "coach_role_facets.json", None)
    if isinstance(_staged_facets_doc, Mapping):
        _facet_sources.append(_staged_facets_doc)
    for _hitem in [*history, source]:
        _hfiles = _hitem.expanded_files() if hasattr(_hitem, "expanded_files") else _hitem.files
        _raw_cf_bytes = _hfiles.get("coach_role_facets.json")
        if _raw_cf_bytes:
            try:
                _parsed_cf = json.loads(_raw_cf_bytes.decode("utf-8"))
                if isinstance(_parsed_cf, Mapping):
                    _facet_sources.append(_parsed_cf)
            except (ValueError, UnicodeDecodeError):
                pass
    for _fdoc in _facet_sources:
        for _cf in _fdoc.get("facets") or ():
            if isinstance(_cf, Mapping):
                _coid = str(_cf.get("organization_id") or "").strip()
                if _coid:
                    facets_by_org[_coid].append(dict(_cf))
        _clubs_f = _fdoc.get("clubs")
        if isinstance(_clubs_f, Mapping):
            for _coid_k, _cval in _clubs_f.items():
                if isinstance(_cval, Mapping):
                    for _cf in _cval.get("staff") or ():
                        if isinstance(_cf, Mapping) and _cf.get("has_institutional_discrepancy"):
                            facets_by_org[str(_cf.get("organization_id") or _coid_k)].append(dict(_cf))
    _pilot_ctxs: List[Mapping[str, Any]] = []
    _pilot_staged_ctx = _read_json_if_exists(staging / "shenzhen_pilot_context.json", None)
    if isinstance(_pilot_staged_ctx, Mapping):
        _pilot_ctxs.append(_pilot_staged_ctx)
    for _hitem in [*history, source]:
        _hfiles = _hitem.expanded_files() if hasattr(_hitem, "expanded_files") else _hitem.files
        _raw_pc = _hfiles.get("shenzhen_pilot_context.json")
        if _raw_pc:
            try:
                _parsed_pc = json.loads(_raw_pc.decode("utf-8"))
                if isinstance(_parsed_pc, Mapping):
                    _pilot_ctxs.append(_parsed_pc)
            except (ValueError, UnicodeDecodeError):
                pass
    for _pilot_ctx in _pilot_ctxs:
        for _cf in _pilot_ctx.get("coach_role_facets") or ():
            if isinstance(_cf, Mapping):
                _coid = str(_cf.get("organization_id") or _pilot_ctx.get("organization_id") or "").strip()
                if _coid:
                    facets_by_org[_coid].append(dict(_cf))

    _club_season_standings: List[Dict[str, Any]] = []
    _cs_path = staging / "club_season_standings.jsonl"
    if _cs_path.is_file():
        _club_season_standings = [
            dict(r) for r in _parse_json_or_jsonl_bytes(_cs_path.read_bytes()) if isinstance(r, Mapping)
        ]

    _club_honors_doc: Optional[Dict[str, Any]] = None
    _honors_path = staging / "club_honors.json"
    if _honors_path.is_file():
        try:
            _parsed_honors = json.loads(_honors_path.read_text(encoding="utf-8"))
            if isinstance(_parsed_honors, Mapping):
                _club_honors_doc = dict(_parsed_honors)
        except (ValueError, UnicodeDecodeError):
            _club_honors_doc = None
    _club_honors_doc = _synthesize_retired_jerseys_into_honors(staging, _club_honors_doc, clubs)

    club_entries: List[Dict[str, Any]] = []
    for org in clubs:
        oid = str(org.get("organization_id") or "").strip()
        cname = str(org.get("short_name") or org.get("canonical_name") or oid).strip()
        if not oid:
            continue
        club_ids.append(oid)
        if str(org.get("status") or "").upper() == "HISTORICAL_DISSOLVED":
            club_seasons = sorted(master_seasons_by_org.get(oid) or set(org.get("seasons") or ("2017-2018", "2018-2019", "2019-2020")))
        else:
            club_seasons = sorted({previous_season, target_season, *master_seasons_by_org.get(oid, ())})
        _club_ctx_f = _read_json_if_exists(staging / "clubs" / oid / "club_context.json", {})
        club_coach_facets = list(facets_by_org.get(oid) or ())
        if isinstance(_club_ctx_f, Mapping):
            for _cf in _club_ctx_f.get("coach_role_facets") or ():
                if isinstance(_cf, Mapping):
                    club_coach_facets.append(dict(_cf))
        club_card = build_club_panorama_card(
            cname,
            seasons=club_seasons,
            organization_profile=org,
            master_rows=master_rows,
            foreign_rows=foreign_rows,
            staff_snapshots=staff_snapshots,
            coach_role_facets=club_coach_facets or None,
            story_records=stories,
            roster_ledger=roster_ledger,
            visibility="public_safe",
            card_style="wiki_v241",
            person_registry=person_registry_arg,
            social_profiles=social_profiles_doc if social_profiles_doc else None,
            social_posts=social_posts or None,
            output_dir=cards_dir / oid,
            observed_until=observed_until,
            person_bio_profiles=bio_profiles,
            career_stats=norm_season,
            club_season_standings=_club_season_standings or None,
            club_honors=_club_honors_doc,
            match_results=public_match_results or None,
            game_logs=public_games,
            organizations=organizations,
        )
        _append_notices(club_card, notices_by_org.get(oid, []))
        org_tokens = club_tokens_by_oid[oid]
        departed_uids: set[str] = set()
        active_uids: set[str] = set()
        for row in roster_ledger:
            if not isinstance(row, Mapping) or not record_visible_to_tier(row, "public"):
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
            if not puid or puid in departed_uids or puid in managed_registrations:
                continue
            reg_p = pcard.get("registration_profile") if isinstance(pcard.get("registration_profile"), Mapping) else {}
            p_sub = pcard.get("person") if isinstance(pcard.get("person"), Mapping) else {}
            cur_club = str(p_sub.get("current_club") or reg_p.get("current_club") or "").strip().casefold()
            if cur_club and cur_club in org_tokens:
                active_uids.add(puid)

        club_entries.append({
            "club_card": club_card,
            "org_slug": oid.lower(),
            "active_person_uids": sorted(active_uids),
            "historical_person_uids": sorted(historic_uids_by_org[oid] - active_uids),
        })

    # REQ-261-1 Cut 1b: Stage v0.7.9 pinyin_lookup.json into staging if valid UTF-8 JSON dict (graceful fallback on corrupt)
    _pl_blob = source.files.get("pinyin_lookup.json") or source.files.get("data/pinyin_lookup.json")
    if _pl_blob is not None:
        try:
            _parsed_pl = json.loads(_pl_blob.decode("utf-8"))
            if isinstance(_parsed_pl, dict):
                atomic(staging / "pinyin_lookup.json", _pl_blob)
            else:
                (staging / "pinyin_lookup.json").unlink(missing_ok=True)
        except (ValueError, UnicodeDecodeError):
            (staging / "pinyin_lookup.json").unlink(missing_ok=True)

    # Validate staged active_status_reconcile_signals.json if present (unpacked via assemble_business_files)
    _rs_path = staging / "active_status_reconcile_signals.json"
    if _rs_path.is_file():
        try:
            if not isinstance(json.loads(_rs_path.read_text(encoding="utf-8")), dict):
                _rs_path.unlink(missing_ok=True)
        except (ValueError, UnicodeDecodeError):
            _rs_path.unlink(missing_ok=True)

    # REQ-261 C5 / REQ-261-1 Cut 2: Prefer domain_coverage.json["freshness"]["sources"], fallback to runs.jsonl
    _freshness_summary = _compute_freshness_summary(source, observed_until)

    if club_entries:
        _ev_search_dirs = [
            d for d in (
                Path(source.path) / "evidence",
                Path(source.path) / "inbox",
                Path(source.path).parent / "evidence",
                Path(source.path).parent / "inbox",
                *(Path(h.path) / "evidence" for h in history),
                *(Path(h.path) / "inbox" for h in history),
            )
            if d.is_dir()
        ]
        site_receipt = build_multi_club_public_site(
            club_entries=club_entries,
            person_cards=all_person_cards,
            output_dir=public_site_root,
            site_title="CBA-KB 公开百科门户",
            observed_until=observed_until,
            story_records=stories,
            freshness_notice=_freshness_summary["notice_zh"],
            local_archive_viewer=local_archive_viewer,
            evidence_search_dirs=_ev_search_dirs,
        )
        broken_links_total += int(site_receipt.get("broken_internal_links") or 0)
    pages, actual_broken = site_pages(public_site_root)
    broken_links_total = max(broken_links_total, actual_broken)
    if broken_links_total:
        raise ValueError(f"AUDIT_BROKEN_INTERNAL_LINKS:{broken_links_total}")
    inventory = story_inventory(stories, pages)
    inventory.update(portal_inventory(club_entries, all_person_cards, roster_ledger, notices, pages))
    legacy_inventory = None
    if previous.is_dir() and not (previous / INVENTORY).exists():
        legacy_pages, _ = site_pages(previous / "public_site")
        old_stories = _load_table_rows(previous / "staging", ("story_records.jsonl", "story_records.json"), ())
        legacy_inventory = story_inventory(old_stories, legacy_pages)
    dispositions = audit_content(
        previous, inventory, pages, merges, revocations, [*deletions, *registration_transitions],
        legacy_inventory=legacy_inventory,
    )
    _run_wiki_ratchet_gates(
        previous, public_site_root, persons, club_entries, all_person_cards, public_stats, public_games,
        unmerge_rows, revocations, deletions,
    )
    write_json(out / INVENTORY, inventory)
    dispositions.extend(stats_dispositions)
    write_json(out / "content_diff.json", {"records": dispositions})

    # Card construction has already consumed the original biography provenance.
    for name in ("person_bio_profiles.json", "bio_profiles.json"):
        path = staging / name
        if path.is_file():
            bio = json.loads(path.read_bytes())
            projected = project_bio_without_evidence_digests(bio)
            if projected != bio:
                atomic(path, json.dumps(projected, ensure_ascii=False).encode("utf-8"))

    # REQ-260: Emit Published Projection View + Bidirectional 100% Lineage Accounting Ledger
    generation_id = str(checkpoint.get("release_id") or source_manifest or f"gen-{observed_until}")
    if (revocations or deletions or unmerge_rows) and not checkpoint.get("release_id"):
        generation_id = f"{generation_id}-ctrl-{control_digest[:8]}"
    public_temporal_facts = tuple(
        f for f in req260_canonical_facts
        if f.get("public_export_allowed") is True and f.get("visibility") == "public_safe"
    )
    winning_contracts_by_uid: Dict[str, Dict[str, Any]] = {}
    for m_row in master_rows:
        if not isinstance(m_row, Mapping) or m_row.get("identity_track") == "UNDECIDED":
            continue
        m_uid = str(m_row.get("person_uid") or m_row.get("player_uid") or "").strip()
        if not m_uid:
            continue
        winning_contracts_by_uid[m_uid] = {
            "season": m_row.get("season"),
            "organization_id": m_row.get("organization_id"),
            "club_official": m_row.get("club_official") or m_row.get("organization_name"),
            "status_code": m_row.get("status_code") or "REGISTERED",
            "display_status": m_row.get("display_status") or m_row.get("registration_status"),
            "contract_category": m_row.get("contract_category"),
            "contract_expires_on": m_row.get("contract_expires_on"),
            "contract_term_raw": m_row.get("contract_term_raw"),
            "registration_stage": m_row.get("registration_stage"),
            "registration_method": m_row.get("registration_method"),
            "former_club_raw": m_row.get("former_club_raw"),
        }
    projected_clubs = tuple(
        {
            "organization_id": str(c.get("organization_id") or ""),
            "display_club_name": str(c.get("canonical_name") or c.get("short_name") or ""),
            "short_name": str(c.get("short_name") or ""),
            "status": str(c.get("status") or "ACTIVE"),
            "aliases": list(c.get("aliases") or ()),
        }
        for c in organizations
        if isinstance(c, Mapping) and c.get("organization_id")
    )
    public_games_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for pg_row in public_games:
        if isinstance(pg_row, Mapping) and pg_row.get("person_uid"):
            public_games_by_uid[str(pg_row["person_uid"]).strip()].append(dict(pg_row))
    public_combines_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for pc_row in public_combine_rows:
        if isinstance(pc_row, Mapping) and pc_row.get("person_uid"):
            public_combines_by_uid[str(pc_row["person_uid"]).strip()].append(dict(pc_row))

    projected_persons = tuple(
        {
            "person_uid": str(p.get("person_uid") or ""),
            "display_name": str(p.get("canonical_name") or ""),
            "current_club": p.get("current_club"),
            "display_role": display_role_zh(
                p.get("primary_role")
                or ((p.get("roles") or [None])[0])
                or p.get("entity_role")
                or ("PLAYER" if str(p.get("person_uid") or "") in _player_uids_evidence else None)
            ),
            "roles": list(p.get("roles") or ()),
            "winning_contract": winning_contracts_by_uid.get(str(p.get("person_uid") or "")),
            "recent_games": sorted(
                public_games_by_uid.get(str(p.get("person_uid") or ""), ()),
                key=lambda g: str(g.get("game_date") or ""),
                reverse=True,
            )[:5],
            "combine_metrics": public_combines_by_uid.get(str(p.get("person_uid") or ""), []),
        }
        for p in persons
        if isinstance(p, Mapping) and p.get("person_uid")
    )
    projection_view = PublishedProjectionView(
        schema="cba-kb.published-projection-view.v1",
        generation_id=generation_id,
        as_of=observed_until,
        visibility="public",
        clubs=projected_clubs,
        persons=projected_persons,
        temporal_facts=public_temporal_facts,
    ).to_dict()
    projection_view["winning_contracts_by_uid"] = winning_contracts_by_uid
    projection_view["freshness"] = _freshness_summary
    projection_view["match_results"] = public_match_results
    projection_view["format_anomalies"] = [
        {
            "record_key": m_row.get("record_key"),
            "organization_id": m_row.get("organization_id"),
            "season": m_row.get("season"),
            "player": m_row.get("player") or m_row.get("player_name"),
            "format_anomaly": m_row.get("format_anomaly"),
            "format_anomaly_detail": m_row.get("format_anomaly_detail"),
        }
        for m_row in master_rows
        if isinstance(m_row, Mapping) and m_row.get("format_anomaly")
    ]
    projection_view["club_cards_by_org"] = {
        str((ce.get("club_card") or {}).get("organization_id") or ""): {
            "organization_id": (ce.get("club_card") or {}).get("organization_id"),
            "club": (ce.get("club_card") or {}).get("club"),
            "markdown": (ce.get("club_card") or {}).get("markdown"),
            "active_person_uids": ce.get("active_person_uids") or [],
        }
        for ce in club_entries
        if isinstance(ce, Mapping) and (ce.get("club_card") or {}).get("organization_id")
    }
    write_json(out / "published_projection_view.json", projection_view)
    write_json(staging / "published_projection_view.json", projection_view)
    # Persist backfilled operational_checkpoint.json (release_id, code_commit, observed_until, freshness) for MCP shards
    _cp_path = staging / "operational_checkpoint.json"
    _cp_doc: Dict[str, Any] = {}
    for _cp_src in [*history, source]:
        _raw_cp_b = _cp_src.files.get("operational_checkpoint.json")
        if _raw_cp_b:
            try:
                _parsed_cp = json.loads(_raw_cp_b.decode("utf-8"))
                if isinstance(_parsed_cp, dict):
                    _cp_doc.update(_parsed_cp)
            except (ValueError, UnicodeDecodeError):
                pass
    _existing_cp = _read_json_if_exists(_cp_path, {})
    if isinstance(_existing_cp, dict):
        _cp_doc.update(_existing_cp)
    _cp_doc["release_id"] = str(_cp_doc.get("release_id") or generation_id or "v2.6.1-1")
    _resolved_commit = str(_cp_doc.get("code_commit") or os.environ.get("CBA_KB_CODE_COMMIT") or "").strip()
    if not _resolved_commit or _resolved_commit == "unknown":
        try:
            import subprocess as _sp
            _repo_root = Path(__file__).resolve().parents[2]
            if (_repo_root / ".git").exists():
                _git_out = _sp.check_output(
                    ["git", "-C", str(_repo_root), "rev-parse", "HEAD"],
                    stderr=_sp.DEVNULL,
                    timeout=3,
                ).decode("utf-8").strip()
                if re.fullmatch(r"[0-9a-f]{40}", _git_out):
                    _resolved_commit = _git_out
        except Exception:
            _resolved_commit = ""
    _cp_doc["code_commit"] = _resolved_commit or "unknown"
    _cp_doc["observed_until"] = str(_freshness_summary.get("as_of") or _cp_doc.get("observed_until") or observed_until)
    _cp_doc["freshness"] = _freshness_summary
    _cp_doc.pop("verified_evidence_shas", None)
    _cp_verified_shas = sorted({
        Path(_fk).stem.lower()
        for _fk, _fblob in files.items()
        if isinstance(_fk, str) and _fk.startswith("evidence/") and isinstance(_fblob, (bytes, bytearray))
        and len(Path(_fk).stem) == 64 and hashlib.sha256(_fblob).hexdigest() == Path(_fk).stem.lower()
    })
    if _cp_verified_shas:
        _cp_doc["verified_evidence_shas"] = _cp_verified_shas
    write_json(_cp_path, _cp_doc)

    # Bidirectional 100% Lineage Accounting Ledger (real input hashes, fail-closed on orphans/unaccounted)
    lineage_inputs: List[Dict[str, Any]] = list(ten_year_lineage_inputs)
    lineage_outputs: List[Dict[str, Any]] = []
    default_sha = (
        str(source_manifest).lower()
        if isinstance(source_manifest, str) and len(source_manifest) == 64
        else hashlib.sha256(generation_id.encode("utf-8")).hexdigest()
    )

    # Register real organization & person registry source inputs with exact record SHA-256
    org_input_sha: Dict[str, str] = {}
    for c in organizations:
        if isinstance(c, Mapping) and c.get("organization_id"):
            oid_c = str(c["organization_id"])
            c_sha = hashlib.sha256(json.dumps(c, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            org_input_sha[oid_c] = c_sha
            lineage_inputs.append({
                "input_id": f"organization:{oid_c}",
                "domain": "organization_profiles",
                "disposition": "PROJECTED_ACTIVE",
                "output_ids": [f"club:{oid_c}"],
                "source_sha256": c_sha,
            })

    person_input_sha: Dict[str, str] = {}
    for p in persons:
        if isinstance(p, Mapping) and p.get("person_uid"):
            uid_p = str(p["person_uid"])
            p_sha = hashlib.sha256(json.dumps(p, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            person_input_sha[uid_p] = p_sha
            lineage_inputs.append({
                "input_id": f"person:{uid_p}",
                "domain": "person_registry",
                "disposition": "PROJECTED_ACTIVE",
                "output_ids": [f"person:{uid_p}"],
                "source_sha256": p_sha,
            })

    seen_reg_input_ids: set[str] = {str(e.get("input_id") or "") for e in lineage_inputs}
    valid_person_uids = {p["person_uid"] for p in projected_persons}
    valid_club_oids = {c["organization_id"] for c in projected_clubs}
    for idx_f, fact in enumerate(req260_canonical_facts):
        ev_refs = [r for r in (fact.get("evidence_refs") or ()) if isinstance(r, str) and len(r) == 64]
        src_sha = ev_refs[0].lower() if ev_refs else default_sha
        fid = str(fact.get("fact_id") or f"FACT-{idx_f}")
        if fid in seen_reg_input_ids:
            fid = f"{fid}#{idx_f}"
        seen_reg_input_ids.add(fid)
        uid_f = str(fact.get("person_uid") or "")
        oid_f = str(fact.get("organization_id") or "")
        is_pub = fact.get("public_export_allowed") is True and fact.get("visibility") == "public_safe"
        out_targets = [
            *(["person:" + uid_f] if uid_f in valid_person_uids else []),
            *(["club:" + oid_f] if oid_f in valid_club_oids else []),
        ]
        lineage_inputs.append({
            "input_id": fid,
            "domain": "registration_roster",
            "disposition": "PROJECTED_ACTIVE" if (is_pub and out_targets) else "RESTRICTED",
            "output_ids": out_targets if is_pub else [],
            "source_sha256": src_sha,
        })
    for idx_d, (rid, disp, r_sha) in enumerate(req260_reg_dispositions):
        valid_r_sha = str(r_sha).lower() if isinstance(r_sha, str) and len(r_sha) == 64 else default_sha
        disp_id = str(rid)
        if disp_id in seen_reg_input_ids:
            disp_id = f"{disp_id}#disp-{idx_d}"
        seen_reg_input_ids.add(disp_id)
        lineage_inputs.append({
            "input_id": disp_id,
            "domain": "registration_roster",
            "disposition": str(disp),
            "output_ids": [],
            "source_sha256": valid_r_sha,
        })

    # story_candidates.jsonl -> CANDIDATE_HELD (never publicly promoted)
    story_cand_by_id: Dict[str, Dict[str, Any]] = {}
    story_cand_anon: List[Dict[str, Any]] = []
    for item in [*history, source]:
        item_files = item.expanded_files() if hasattr(item, "expanded_files") else item.files
        if "story_candidates.jsonl" in item_files:
            for sc in json_objects(item_files["story_candidates.jsonl"], "STORY_CANDIDATES_INVALID"):
                cid = str(sc.get("candidate_id") or "").strip()
                if cid:
                    story_cand_by_id[cid] = sc
                else:
                    story_cand_anon.append(sc)
    for idx_sc, sc in enumerate([*story_cand_by_id.values(), *story_cand_anon]):
        sc_id = str(sc.get("candidate_id") or "").strip() or f"CAND-{idx_sc}"
        if sc_id in seen_reg_input_ids:
            continue
        seen_reg_input_ids.add(sc_id)
        lineage_inputs.append({
            "input_id": sc_id,
            "domain": "story_candidates",
            "disposition": "CANDIDATE_HELD",
            "output_ids": [],
            "source_sha256": hashlib.sha256(json.dumps(sc, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        })
    (staging / "story_candidates.jsonl").unlink(missing_ok=True)

    # negative_receipts.jsonl -> EXPIRED_TTL vs RESTRICTED
    neg_by_id: Dict[str, Dict[str, Any]] = {}
    neg_anon: List[Dict[str, Any]] = []
    for item in [*history, source]:
        item_files = item.expanded_files() if hasattr(item, "expanded_files") else item.files
        if "negative_receipts.jsonl" in item_files:
            for nr in json_objects(item_files["negative_receipts.jsonl"], "NEGATIVE_RECEIPTS_INVALID"):
                rid = str(nr.get("receipt_id") or "").strip()
                if rid:
                    neg_by_id[rid] = nr
                else:
                    neg_anon.append(nr)
    for idx_nr, nr in enumerate([*neg_by_id.values(), *neg_anon]):
        nr_id = str(nr.get("receipt_id") or "").strip() or f"NEG-{idx_nr}"
        if nr_id in seen_reg_input_ids:
            continue
        seen_reg_input_ids.add(nr_id)
        exp_str = str(nr.get("expires_at") or "").strip()
        is_expired = bool(exp_str and exp_str[:10] <= observed_until[:10])
        lineage_inputs.append({
            "input_id": nr_id,
            "domain": "negative_receipts",
            "disposition": "EXPIRED_TTL" if is_expired else "RESTRICTED",
            "output_ids": [],
            "source_sha256": hashlib.sha256(json.dumps(nr, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        })

    # Blocked minor athlete social posts -> RESTRICTED
    for idx_mp, mp in enumerate(minor_blocked_posts):
        mp_id = str(mp.get("post_id") or f"MINOR-POST-{idx_mp}")
        lineage_inputs.append({
            "input_id": mp_id,
            "domain": "social_posts_minor_guard",
            "disposition": "RESTRICTED",
            "output_ids": [],
            "source_sha256": hashlib.sha256(json.dumps(mp, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        })

    # External overseas profile-link rows (non-tenure index) -> ABSORBED_SAME_EVENT
    for idx_ov, ov in enumerate(overseas_profile_links_absorbed):
        ov_id = str(ov.get("record_id") or f"OVERSEAS-LINK-{idx_ov}")
        if ov_id in seen_reg_input_ids:
            ov_id = f"{ov_id}#ov-{idx_ov}"
        seen_reg_input_ids.add(ov_id)
        lineage_inputs.append({
            "input_id": ov_id,
            "domain": "overseas_profile_links",
            "disposition": "ABSORBED_SAME_EVENT",
            "output_ids": [],
            "source_sha256": hashlib.sha256(json.dumps(ov, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        })

    # Legacy youth placeholder rows isolated -> RESTRICTED
    for idx_yp, yp in enumerate(youth_placeholders_isolated):
        yp_id = str(yp.get("record_id") or f"YOUTH-PLACEHOLDER-{idx_yp}")
        if yp_id in seen_reg_input_ids:
            yp_id = f"{yp_id}#yp-{idx_yp}"
        seen_reg_input_ids.add(yp_id)
        lineage_inputs.append({
            "input_id": yp_id,
            "domain": "youth_national_tenures_isolated",
            "disposition": "RESTRICTED",
            "output_ids": [],
            "source_sha256": hashlib.sha256(json.dumps(yp, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        })

    for c in projected_clubs:
        oid_c = c["organization_id"]
        lineage_outputs.append({
            "output_id": f"club:{oid_c}",
            "domain": "club_projection",
            "source_input_ids": [f"organization:{oid_c}"],
            "source_sha256s": [org_input_sha[oid_c]],
        })
    for p in projected_persons:
        uid_p = p["person_uid"]
        lineage_outputs.append({
            "output_id": f"person:{uid_p}",
            "domain": "person_projection",
            "source_input_ids": [f"person:{uid_p}"],
            "source_sha256s": [person_input_sha[uid_p]],
        })
    # Register UNDECIDED historical club roster plain-text outputs so forward & reverse lineage match 100%
    for oid_u, u_rows in undecided_by_org.items():
        for u_row in u_rows:
            rk = str(u_row.get("record_key") or "").strip()
            r_sha = str(u_row.get("raw_sha256") or default_sha).lower()
            if rk:
                lineage_outputs.append({
                    "output_id": f"club_historical_roster:{oid_u}:{rk}",
                    "domain": "club_historical_roster",
                    "source_input_ids": [rk],
                    "source_sha256s": [r_sha],
                })
    lineage_ledger = build_lineage_accounting_ledger(lineage_inputs, lineage_outputs).to_dict()
    if lineage_ledger["summary"]["unaccounted_inputs"] != 0 or lineage_ledger["summary"]["orphan_outputs"] != 0:
        raise ValueError(
            f"LINEAGE_LEDGER_INTEGRITY_FAILED:"
            f"unaccounted={lineage_ledger['summary']['unaccounted_inputs']}:"
            f"orphans={lineage_ledger['summary']['orphan_outputs']}"
        )
    write_json(out / "lineage_accounting_ledger.json", lineage_ledger)
    write_json(staging / "lineage_accounting_ledger.json", lineage_ledger)

    # 5c. REQ-265 Module 2: Build paragraph-indexed evidence corpus & four-time changes ledger for shards
    from .evidence_search import build_changes_ledger, build_evidence_corpus_records

    _raw_event_rows: List[Mapping[str, Any]] = []
    _ev_jsonl_path = staging / "official_events.jsonl"
    if _ev_jsonl_path.is_file():
        _raw_event_rows = [
            r for r in _parse_json_or_jsonl_bytes(_ev_jsonl_path.read_bytes()) if isinstance(r, Mapping)
        ]
    _verified_ev_shas: set[str] = set()
    for _fk, _fblob in files.items():
        if isinstance(_fk, str) and _fk.startswith("evidence/") and isinstance(_fblob, (bytes, bytearray)):
            _edig = Path(_fk).stem.lower()
            if len(_edig) == 64 and hashlib.sha256(_fblob).hexdigest() == _edig:
                _verified_ev_shas.add(_edig)
    _validated_ev_fps: set[str] = set()
    _ev_rec_path = staging / EVIDENCE_RECEIPT
    if _ev_rec_path.is_file():
        try:
            _validated_ev_fps = {
                str(x).strip().lower()
                for x in json.loads(_ev_rec_path.read_bytes())
                if isinstance(x, str)
            }
        except (OSError, ValueError):
            _validated_ev_fps = set()
    _evidence_docs = build_evidence_corpus_records(
        stories=shard_stories,
        official_events_rows=_raw_event_rows,
        evidence_files=files,
        club_honors=_club_honors_doc,
        verified_shas=_verified_ev_shas,
        validated_rows=frozenset(_validated_ev_fps),
        revocations=revocations,
        deletions=deletions,
    )
    atomic(staging / "evidence_corpus.jsonl", jsonl_bytes(_evidence_docs))
    _effective_ledger_prev = (
        ledger_previous
        if (ledger_previous is not None and ledger_previous.is_dir())
        else (previous if previous.is_dir() else None)
    )
    _changes_ledger = build_changes_ledger(
        previous_dir=_effective_ledger_prev,
        current_stories=shard_stories,
        current_master_rows=master_rows,
        current_foreign_rows=foreign_rows,
        current_official_events=_raw_event_rows,
        current_season_stats=norm_season,
        current_match_results=match_results_list,
        current_game_logs=norm_games,
        current_club_season_standings=_club_season_standings,
        current_social_posts=social_posts,
        current_observed_until=observed_until,
        current_public_rights_generation=public_rights_generation,
        revocations=revocations,
        deletions=deletions,
    )
    write_json(staging / "changes_ledger.json", _changes_ledger)

    # 6. Build sharded bundle + optional single tarball
    shards_dir = out / "shards"
    build_sharded_bundle(
        staging, shards_dir, reject_synthetic_stubs=reject_synthetic_stubs, attestation_key=attestation_key,
        public_rights_generation=public_rights_generation,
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

    # 7b. REQ-262 / REQ-264: Three-party reconcile signals summary + Explainable Semantic Invariant Gate
    upstream_reconcile = _read_json_if_exists(staging / "active_status_reconcile_signals.json", None)
    _reconcile_reg = ClubRegistry(organizations=clubs)
    reconcile_mismatches: List[Dict[str, Any]] = []
    for _buid, _binfo in sorted(_bio_reported_clubs.items()):
        _reg_c = (_person_state_by_uid.get(_buid) or {}).get("current_club")
        _bio_c = _binfo.get("bio_reported_club")
        _r_reg = _reconcile_reg.resolve_strict(str(_reg_c or ""), season=target_season) if _reg_c else None
        _r_bio = _reconcile_reg.resolve_strict(str(_bio_c or ""), season=target_season) if _bio_c else None
        _oid_reg = _r_reg.organization_id if (_r_reg and _r_reg.status == "RESOLVED") else (_reg_c or "")
        _oid_bio = _r_bio.organization_id if (_r_bio and _r_bio.status == "RESOLVED") else (_bio_c or "")
        if (_oid_bio or "") != (_oid_reg or ""):
            reconcile_mismatches.append({
                "person_uid": _buid,
                "bio_or_api_reported_club": _bio_c,
                "authoritative_2026_2027_club": _reg_c,
                "registered_season": _binfo.get("registered_season"),
            })
    _up_signals = upstream_reconcile.get("signals", []) if isinstance(upstream_reconcile, Mapping) else []
    _up_summary_counts = dict(upstream_reconcile.get("summary_counts") or {}) if isinstance(upstream_reconcile, Mapping) else {}
    _up_divergent = [
        s for s in _up_signals
        if isinstance(s, Mapping) and str(s.get("signal_class") or "") != "CONSISTENT_ACTIVE"
    ]
    write_json(
        out / "reconcile_signals_summary.json",
        {
            "schema": "cba-kb.reconcile-signals-summary.v1",
            "target_season": target_season,
            "upstream_signals_present": upstream_reconcile is not None,
            "upstream_signal_count": len(_up_signals),
            "upstream_summary_counts": _up_summary_counts,
            "upstream_divergent_signal_count": len(_up_divergent),
            "upstream_divergent_signals": _up_divergent,
            "local_reconcile_mismatch_count": len(reconcile_mismatches),
            "mismatches": reconcile_mismatches,
        },
    )
    from .semantic_invariants import PRODUCTION_COUNTER_BASELINES, run_semantic_invariants
    _non_retired_person_uids = {
        str(p.get("person_uid") or "").strip()
        for p in persons
        if isinstance(p, Mapping) and p.get("person_uid")
        and not (
            not str(p.get("current_club") or "").strip()
            and bool([t for t in (p.get("role_tenures") or ()) if isinstance(t, Mapping)])
            and all(
                str(t.get("season_end") or t.get("season") or "") < "2025-2026"
                and str(t.get("season_end") or t.get("season") or "")
                for t in (p.get("role_tenures") or ())
                if isinstance(t, Mapping)
            )
        )
    }
    _public_stat_uids_all = {
        str(s.get("person_uid") or "").strip()
        for s in public_stats
        if isinstance(s, Mapping) and str(s.get("person_uid") or "").strip()
    }
    _public_stat_uids_html = _public_stat_uids_all & _non_retired_person_uids
    _auto_baselines = {
        "ppv_persons_count": len(persons),
        "html_persons_count": len(_non_retired_person_uids),
        "html_career_stats_persons": len(_public_stat_uids_html),
        "mcp_sharded_career_stats_persons": len(_public_stat_uids_html),
        "overseas_tenures_count": len(overseas_tenures),
        "enabled_invariants": 16,
    }
    if enforce_production_floors:
        for _k, _v in PRODUCTION_COUNTER_BASELINES.items():
            _auto_baselines[_k] = max(_auto_baselines.get(_k, 0), _v)
        _auto_baselines["enabled_invariants"] = 16
        _auto_baselines["html_recent_games_persons"] = max(_auto_baselines.get("html_recent_games_persons", 0), 15)
        _auto_baselines["mcp_public_game_logs_persons"] = max(_auto_baselines.get("mcp_public_game_logs_persons", 0), 15)
    if counter_baselines:
        for _k, _v in counter_baselines.items():
            if isinstance(_v, int):
                _auto_baselines[_k] = max(_auto_baselines.get(_k, 0), _v)
    prior_person_orgs: Dict[str, Set[str]] = {
        uid: set(orgs) for uid, orgs in pre_revocation_person_orgs.items()
    }
    for s_uid in seed_uids:
        prior_person_orgs.setdefault(s_uid, set())
    if previous.is_dir():
        prev_ppv = _read_json_if_exists(previous / "published_projection_view.json", {})
        if isinstance(prev_ppv, Mapping):
            for pp in prev_ppv.get("persons") or ():
                if isinstance(pp, Mapping) and pp.get("person_uid"):
                    uid_p = str(pp["person_uid"]).strip()
                    p_orgs = prior_person_orgs.setdefault(uid_p, set())
                    for fk in ("organization_id", "primary_organization_id"):
                        if pp.get(fk):
                            p_orgs.add(str(pp[fk]).strip())
                    for t in pp.get("role_tenures") or ():
                        if isinstance(t, Mapping) and t.get("organization_id"):
                            p_orgs.add(str(t["organization_id"]).strip())
        prev_reg = _read_json_if_exists(previous / "staging" / "person_registry.json", {})
        if isinstance(prev_reg, Mapping):
            for pp in prev_reg.get("persons") or ():
                if isinstance(pp, Mapping) and pp.get("person_uid"):
                    uid_p = str(pp["person_uid"]).strip()
                    p_orgs = prior_person_orgs.setdefault(uid_p, set())
                    for fk in ("organization_id", "primary_organization_id"):
                        if pp.get(fk):
                            p_orgs.add(str(pp[fk]).strip())
                    for t in pp.get("role_tenures") or ():
                        if isinstance(t, Mapping) and t.get("organization_id"):
                            p_orgs.add(str(t["organization_id"]).strip())
    prior_stat_orgs: Dict[str, Set[str]] = {}
    for sd in stats_dispositions:
        if (
            isinstance(sd, Mapping)
            and sd.get("domain") == "season_stats"
            and sd.get("disposition") in ("RESTRICTED", "WITHDRAWN")
            and sd.get("person_uid")
        ):
            st_uid = str(sd["person_uid"]).strip()
            s_orgs = prior_stat_orgs.setdefault(st_uid, set())
            if sd.get("organization_id"):
                s_orgs.add(str(sd["organization_id"]).strip())
    verified_unmerge_credit_rows = [
        u for u in unmerge_rows
        if isinstance(u, Mapping)
        and any(
            verified_evidence(item, str(u.get(pk) or "").strip().lower())
            for pk in ("authority_proof_sha256", "raw_sha256", "evidence_sha256")
            if str(u.get(pk) or "").strip()
            for item in (source, *history)
            if getattr(item, "manifest_sha", None) is not None
        )
    ]
    invariant_report = run_semantic_invariants(
        out,
        counter_baselines=_auto_baselines,
        fail_closed=True,
        attestation_key=attestation_key,
        revocations=revocations,
        deletions=deletions,
        unmerge_rows=verified_unmerge_credit_rows,
        registration_transitions=registration_transitions,
        prior_dir=previous if previous.is_dir() else None,
        prior_person_uids=set(prior_person_orgs) if prior_person_orgs else None,
        prior_person_orgs=prior_person_orgs,
        prior_stat_orgs=prior_stat_orgs,
        blocked_unmerge_targets=blocked_ten_year_targets,
    )

    import_stages = {
        "SAVED_RAW": {
            "status": "PASSED",
            "passed": True,
            "manifest_sha256": source_manifest,
            "batch_id": source.batch_id,
            "immutable_verified": True,
        },
        "CONTRACT_ADMITTED": {
            "status": "PASSED",
            "passed": True,
            **dict(contract_admission),
        },
        "PROJECTED": {
            "status": "PASSED",
            "passed": True,
            "semantic_invariants_passed": bool(invariant_report.get("passed")),
            "total_violations": int(invariant_report.get("total_violations") or 0),
            "noop_business_short_circuit": False,
        },
        "ACTIVATED": {
            "status": "PENDING",
            "passed": False,
        },
    }

    sz_undecided_10y, league_undecided_10y = count_ten_year_undecided_rows(master_rows)

    # 8. Redacted refresh receipt
    receipt = {
        "release_id": str(checkpoint.get("release_id") or "unknown"),
        "observed_until": observed_until,
        "copied_files": copied_files,
        "story_count": story_count,
        "season_stats_count": len(norm_season),
        "game_logs_count": len(norm_games),
        "match_results_count": len(match_results_list),
        "withheld_implausible_numbers_count": len(withheld_anomalies_all),
        "shenzhen_ten_year_undecided_rows": sz_undecided_10y,
        "league_ten_year_undecided_rows": league_undecided_10y,
        "clubs": club_ids,
        "shard_manifest_sha256": hashlib.sha256((shards_dir / "shard_manifest.json").read_bytes()).hexdigest(),
        "single_bundle_sha256": single_sha,
        "audit_passed": True,
        "audits": audit_summary,
        "semantic_invariants_passed": bool(invariant_report.get("passed")),
        "semantic_invariant_violations": int(invariant_report.get("total_violations") or 0),
        "unresolved_person_queries": unresolved_person_queries,
        "reference_year": reference_year,
        "local_archive_viewer": local_archive_viewer,
        "noop_business_short_circuit": False,
        "business_content_digest": business_digest,
        "control_operations_digest": control_digest,
        "contract_admission_digest": admission_digest,
        "operational_freshness_digest": operational_freshness_digest,
        "unsupported_domains": list(contract_admission.get("unsupported_domains") or ()),
        "import_stages": import_stages,
        "changes_ledger_prior_generation_id": _changes_ledger.get("prior_generation_id"),
    }
    if source_manifest is not None:
        receipt["source_manifest_sha256"] = source_manifest
    if quarantine:
        receipt["demand_receipts_quarantined"] = quarantine
    if collector_manifest is not None:
        receipt["collector_manifest_sha256"] = collector_manifest
    if source_quarantine:
        receipt["input_rows_quarantined"] = dict(source_quarantine)
    tier_checks = _audit_shard_projections(shards_dir, attestation_key)
    # B8: Allow independent Caddy user to traverse out (0o751) & read public_site (0o755/0o644) while keeping private dirs 0o700
    os.chmod(out, 0o751)
    for priv_dir in (staging, shards_dir, cards_dir):
        if priv_dir.is_dir():
            os.chmod(priv_dir, 0o700)
    if public_site_root.is_dir():
        os.chmod(public_site_root, 0o755)
        for p in public_site_root.rglob("*"):
            if p.is_dir():
                os.chmod(p, 0o755)
            elif p.is_file():
                os.chmod(p, 0o644)
    return receipt, dispositions, tier_checks
