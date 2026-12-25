"""Deterministic audits, wiki ratchet gates, input guards, and profile config validation (REQ-269 M1/M3)."""
from __future__ import annotations

import csv
from collections import Counter, defaultdict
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
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..canonical_projection import (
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
from ..club_card_builder import build_club_panorama_card
from ..club_sharding import (
    build_sharded_bundle,
    local_public_rights_generation,
    refresh_attestation_key,
    refresh_rights_path,
)
from ..common import atomic, canonical_json_bytes, publish_directory
from ..demand_ledger import ingest_demand_receipts, normalize_demand_receipts
from ..file_handoff import legacy_collector_digest, pin_snapshot, read_member, snapshot_paths, validate_originals
from ..identity_links import EVIDENCE_RECEIPT, IdentityLinks, evidence_row_fingerprint, jsonl_bytes, jsonl_rows, original_verified
from ..kc_visibility import project_bio_without_evidence_digests
from ..mcp_domains.tier_guardrails import HARD_LOCKED_GUARDRAIL_KEYS
from ..mcp_tools import (
    _normalize_and_bridge_stats_records,
    _parse_json_or_jsonl_bytes,
    project_public_stat_row,
    record_visible_to_tier,
    stat_visible_to_tier,
)
from ..official_events import OfficialEvents
from ..person_card_builder import _build_candidate_pool, build_person_card
from ..refresh_inputs import (
    COLLECTOR_ROWS,
    CONTROLS,
    OPERATIONAL_METADATA_FILES,
    _url_host,
    assemble_business_files,
    collector_accounts,
    deduplicate_stats,
    inspect_domain_admission,
    json_objects,
    read_input,
    registration_key,
    registration_projection,
    registration_rows,
    resolve_identity_merges,
    rewrite_rows_uid,
    tree_hash,
    trusted_controls,
    verified_evidence,
)
from ..refresh_publish import (
    INVENTORY,
    RECEIPT,
    REGISTRATIONS,
    RefreshPublication,
    applies,
    audit_content,
    digest_tree,
    identifier_hash,
    persist_operations,
    portal_inventory,
    read_json,
    receipt_fields,
    registration_record_id,
    site_pages,
    story_inventory,
    story_merges,
    utc_now,
    write_json,
)
from ..social_workbench import apply_social_workbench_csv, ingest_social_feed_batch
from ..static_site_builder import _assert_no_redacted_links, build_multi_club_public_site
from ..story_record import cluster_and_merge_stories, is_hollow_story_template
from ..stub_hygiene import assert_no_synthetic_stubs

_FORBIDDEN_MEDIA_EXTS = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".mp3", ".wav", ".m4a", ".aac")
_FORBIDDEN_SECRET_NAMES = ("mcp_acl", ".credentials", "client_secret", "token.json")
_TRACKING_PATTERNS = ("xsec_token=", "utm_", "share_id=", "sec_uid=")
_BARE_PLAYER_RE = re.compile(r"(?:>|\s)PLAYER(?:<|\s|$)")
_TRACKING_BYTES_RE = re.compile(rb"xsec_token=|utm_|share_id=|sec_uid=", re.IGNORECASE)
_HTTP_BYTES_RE = re.compile(rb"https?://", re.IGNORECASE)
_REDACTED_BYTES_RE = re.compile(rb"redacted-", re.IGNORECASE)
_H2_BYTES_RE = re.compile(rb"<h2", re.IGNORECASE)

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
    from ..stub_hygiene import (
        SyntheticStubError,
        _SKIP_DIR_NAMES,
        _TEXT_EXTENSIONS,
        _scan_raw_bytes,
        _scan_tar_gz_bytes,
    )

    for root_label, root in (("staging", staging), ("public_site", public_site_dir), ("shards", shards_dir)):
        if not root.exists():
            continue
        is_site_or_staging = root is public_site_dir or root is staging
        is_public_site = root is public_site_dir
        persons_dir = public_site_dir / "persons"
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            low = p.name.lower()
            if any(low.endswith(ext) for ext in _FORBIDDEN_MEDIA_EXTS):
                raise ValueError(f"AUDIT_FORBIDDEN_MEDIA_FILE:{p.name}")
            if any(kw in low for kw in _FORBIDDEN_SECRET_NAMES):
                raise ValueError(f"AUDIT_FORBIDDEN_SECRET_FILE:{p.name}")
            is_audit_text = low.endswith((".html", ".md", ".json", ".jsonl"))
            is_tar = low.endswith((".tar.gz", ".tgz"))
            do_stub = bool(
                reject_synthetic_stubs
                and not p.is_symlink()
                and not any(part in _SKIP_DIR_NAMES for part in p.parts)
                and (is_tar or any(low.endswith(ext) for ext in _TEXT_EXTENSIONS))
            )
            if not (do_stub or is_audit_text):
                continue
            raw = p.read_bytes()
            if do_stub:
                rel = p.relative_to(root).as_posix()
                stub_lbl = f"{root_label}/{rel}"
                findings = _scan_tar_gz_bytes(raw, stub_lbl) if is_tar else _scan_raw_bytes(raw, stub_lbl)
                if findings:
                    first = findings[0]
                    raise SyntheticStubError(f"SYNTHETIC_STUB_DETECTED:{len(findings)}:{first['rule_id']}@{first['path']}")
            if is_audit_text:
                text: Optional[str] = None
                if _TRACKING_BYTES_RE.search(raw) is not None and _HTTP_BYTES_RE.search(raw) is not None:
                    text = raw.decode("utf-8", errors="replace")
                    for _um in re.finditer(r"https?://[^\s\"'<>\\]+", text, re.IGNORECASE):
                        _url_low = _um.group(0).lower()
                        for tp in _TRACKING_PATTERNS:
                            if tp in _url_low:
                                raise ValueError(f"AUDIT_TRACKING_PARAM_LEAK:{tp}@{p.name}")
                if low.endswith((".html", ".md")) and b"PLAYER" in raw:
                    if text is None:
                        text = raw.decode("utf-8", errors="replace")
                    if _BARE_PLAYER_RE.search(text):
                        raise ValueError(f"AUDIT_BARE_ENGLISH_PLAYER:{p.name}")
                if is_site_or_staging and _REDACTED_BYTES_RE.search(raw) is not None:
                    if text is None:
                        text = raw.decode("utf-8", errors="replace")
                    _assert_no_redacted_links(text, label=p.name)
                if (
                    is_public_site
                    and low.endswith(".html")
                    and p.is_relative_to(persons_dir)
                    and b'class="infobox"' not in raw
                    and b'class="wiki-infobox"' not in raw
                    and _H2_BYTES_RE.search(raw) is None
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

def _audit_shard_projections(root, key, *, preloaded_files=None, preloaded_dataset=None):
    from ..club_sharding import _is_attested, _load_manifest_members, _local_manifest, _parse_manifest
    from ..mcp_auth import AuthContext
    from ..official_events import _visible
    from ..mcp_tools import KnowledgeDataset

    manifest = _parse_manifest(_local_manifest(root))
    if not _is_attested(manifest, key):
        raise ValueError("INVALID_ENGINE_SHARD_ATTESTATION")
    if preloaded_files is not None and preloaded_dataset is not None:
        files = preloaded_files
        dataset = preloaded_dataset
    else:
        files = _load_manifest_members(root, manifest, None, attestation_key=key)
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


def _find_hard_locked_override_key(payload: Any) -> Optional[str]:
    if isinstance(payload, Mapping):
        for raw_key, value in payload.items():
            key_norm = str(raw_key or "").strip().lower()
            if key_norm in HARD_LOCKED_GUARDRAIL_KEYS:
                return str(raw_key)
            nested = _find_hard_locked_override_key(value)
            if nested is not None:
                return nested
    elif isinstance(payload, list):
        for item in payload:
            nested = _find_hard_locked_override_key(item)
            if nested is not None:
                return nested
    return None


def validate_profile_config(profile_config: Optional[Path | str | Mapping[str, Any]]) -> Dict[str, Any]:
    """Load optional --profile-config and reject any override of hard-locked guardrails (REQ-269 M3)."""
    if profile_config is None:
        return {}
    if isinstance(profile_config, Mapping):
        data = dict(profile_config)
    else:
        cfg_path = Path(profile_config)
        if not cfg_path.is_file():
            raise ValueError("PROFILE_CONFIG_NOT_FOUND")
        raw_text = cfg_path.read_text(encoding="utf-8")
        if cfg_path.suffix.lower() in (".yaml", ".yml"):
            import yaml

            parsed = yaml.safe_load(raw_text) or {}
        else:
            parsed = json.loads(raw_text)
        if not isinstance(parsed, Mapping):
            raise ValueError("PROFILE_CONFIG_INVALID")
        data = dict(parsed)
    forbidden = _find_hard_locked_override_key(data)
    if forbidden is not None:
        raise ValueError(f"HARD_LOCKED_GUARDRAIL_OVERRIDE_FORBIDDEN: {forbidden}")
    return data
