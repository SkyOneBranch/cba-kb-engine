"""On-demand person card assembler for any CBA domestic or foreign player (REQ-223 P0-3).

Strictly local, zero-network, zero-Drive-API:
- Multi-source identity lookup & fail-closed disambiguation across domestic MASTER,
  foreign registration snapshots, and player_identity registry:
    * Unique hit -> RESOLVED
    * Ambiguous homonym / multi-candidate -> UNDECIDED (never auto-merges)
    * Missing -> NOT_FOUND_IN_LOCAL_KB (with data cutoff & active Negative-Receipt hit)
- Auto-assembles registration facts, PLAYER_SEASON_STATS, PLAYER_GAME_STATS recent window,
  and DocumentLane / operational_checkpoint announcements.
- Natively supports newly signed / unplayed players with Posture: UNKNOWN
  (unknown_subkind: NO_SEASON_STATS_RECORDED_YET) without raising.
"""
from __future__ import annotations

import copy


import csv
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .common import atomic
from .consumer_surface import (
    CONSUMER_MASTER_FILENAME,
    FOREIGN_REGISTRATION_CSV_FILENAME,
    _is_prior_season,
    _parse_season_start_year,
    build_person_domain_horizons,
    evaluate_league_coverage,
    find_boundary_safe_name_spans,
    scrub_raw_drive_ids_for_consumer,
)
from .game_stats import GameStatsValidationError, summarize_recent_games
from .instance import Instance
from .kc_render import (
    COACH_ENTITY_ROLES,
    CitationRegistry,
    _compute_overall_verification_status,
    _resolve_team_name_zh,
    render_research_card,
    research_card_consumer_filename,
    research_card_public_consumer_filename,
    validate_card_style,
)
from .kc_visibility import project_public_bio, validate_card_visibility, verify_public_safe_card_text
from .stats import CORE_SEASON_STATS_COLUMNS


def _norm_key(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split()).casefold()


def _safe_id_for_filename(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "待核俱乐部"
    cleaned = raw.replace(":", "_").replace("/", "_").replace("\\", "_").replace("\x00", "")
    cleaned = cleaned.replace("..", "_")
    cleaned = "_".join(cleaned.split())
    if not cleaned or "unassigned" in cleaned.lower():
        return "待核俱乐部"
    return cleaned


def _resolve_filename_middle_segment(
    person: Dict[str, Any],
    *,
    current_club: Optional[str] = None,
) -> str:
    """Derive consumer card filename middle segment without ever emitting `unassigned`.

    Priority order (REQ-231 P0-2):
    1. Sanitized current club name
    2. Non-empty player_id (not `unassigned`)
    3. Non-empty player_uid (not `unassigned`)
    4. Literal `待核俱乐部`
    """
    for candidate in (
        current_club,
        person.get("current_club"),
        person.get("player_id"),
        person.get("player_uid"),
    ):
        raw = str(candidate or "").strip()
        if not raw:
            continue
        cleaned = raw.replace(":", "_").replace("/", "_").replace("\\", "_").replace("\x00", "")
        cleaned = cleaned.replace("..", "_")
        cleaned = "_".join(cleaned.split())
        if cleaned and "unassigned" not in cleaned.lower():
            return cleaned
    return "待核俱乐部"


def _build_domestic_registration_blocks(
    domestic_records: Sequence[Dict[str, Any]],
    *,
    target_season: str,
) -> tuple[Optional[Dict[str, str]], List[Dict[str, str]]]:
    """Build current-season domestic contract summary and up to 3-season descending history."""
    by_season: Dict[str, Dict[str, str]] = {}
    for rec in domestic_records or ():
        if not isinstance(rec, dict):
            continue
        season_str = str(rec.get("season") or "").strip()
        summary = {
            "season": season_str,
            "club_official": str(rec.get("club_official") or rec.get("organization_name") or rec.get("club") or "").strip(),
            "registration_stage": str(rec.get("registration_stage") or "").strip(),
            "registration_method": str(rec.get("registration_method") or "").strip(),
            "contract_category": str(
                rec.get("display_contract_category") or rec.get("contract_category") or rec.get("contract_type") or ""
            ).strip(),
            "contract_expires_on": str(rec.get("contract_expires_on") or "").strip(),
            "contract_term_official": str(
                rec.get("contract_expires_on") or rec.get("contract_term_official") or rec.get("contract_term_raw") or rec.get("contract_term") or ""
            ).strip(),
            "former_club": str(rec.get("former_club_raw") or rec.get("display_former_club") or rec.get("former_club") or "").strip(),
            "registration_status": str(
                rec.get("display_status") or rec.get("registration_status_raw") or rec.get("registration_status") or ""
            ).strip(),
            "remarks": str(rec.get("remarks") or "").strip(),
        }
        by_season[season_str] = summary

    if not by_season:
        return None, []

    sorted_desc = sorted(
        by_season.values(),
        key=lambda item: item["season"],
        reverse=True,
    )
    target_key = str(target_season or "").strip()
    domestic_current = by_season.get(target_key) or sorted_desc[0]
    domestic_history = sorted_desc[:3]
    return domestic_current, domestic_history


def _resolve_display_club_label(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.upper().startswith("ORG-CBA-"):
        from .canonical_projection import ORG_ID_TO_HISTORICAL_NAMES

        names = ORG_ID_TO_HISTORICAL_NAMES.get(text.upper())
        if names:
            return names[-1]
    return text


def _build_foreign_registration_block(
    foreign_records: Sequence[Dict[str, Any]],
    *,
    person: Dict[str, Any],
    player_name: str,
    is_public: bool = False,
) -> Optional[Dict[str, str]]:
    """Build structured foreign registration block from the latest snapshot record."""
    valid = [r for r in (foreign_records or ()) if isinstance(r, dict)]
    if not valid:
        return None
    latest = max(
        enumerate(valid),
        key=lambda pair: (str(pair[1].get("published_at") or ""), pair[0]),
    )[1]
    block: Dict[str, str] = {
        "club": str(latest.get("club") or person.get("current_club") or "").strip(),
        "player_en": str(latest.get("player_en") or person.get("player_name_en") or "").strip(),
        "player_zh": str(latest.get("player_zh") or player_name or "").strip(),
        "nationality": str(latest.get("nationality") or "").strip(),
        "position": str(latest.get("position") or person.get("position") or "").strip(),
        "jersey_number": str(latest.get("jersey_number") or person.get("jersey_number") or "").strip(),
        "published_at": str(latest.get("published_at") or "").strip(),
    }
    if not is_public:
        block["doc_id"] = str(latest.get("doc_id") or "").strip()
        block["raw_sha256"] = str(latest.get("raw_sha256") or "").strip()
    return block


def _read_csv_rows(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return [dict(r) for r in csv.DictReader(fh)]


def _read_json_or_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if path.suffix.lower() == ".jsonl":
        items: List[Dict[str, Any]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if isinstance(obj, dict):
                items.append(obj)
        return items
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return [x for x in parsed if isinstance(x, dict)]
    if isinstance(parsed, dict):
        return [parsed]
    return []


def _load_game_logs_from_dir(game_logs_dir: Path) -> List[Dict[str, Any]]:
    if not game_logs_dir.is_dir():
        return []
    records: List[Dict[str, Any]] = []
    for p in sorted(game_logs_dir.rglob("*"), key=lambda x: x.as_posix()):
        if not p.is_file() or p.suffix.lower() not in (".jsonl", ".json"):
            continue
        records.extend(_read_json_or_jsonl(p))
    return records


def _discover_instance_inputs(instance: Instance) -> Dict[str, Any]:
    """Read-only local discovery of standard Private Instance data files."""
    master_rows: List[Dict[str, Any]] = []
    foreign_rows: List[Dict[str, Any]] = []
    identity_registry: Dict[str, Any] = {"schema_version": 1, "players": [], "aliases": []}
    season_stats_records: List[Dict[str, Any]] = []
    game_stats_records: List[Dict[str, Any]] = []
    document_bundles: List[Dict[str, Any]] = []
    negative_receipts: List[Dict[str, Any]] = []
    data_cutoff: Optional[str] = None

    # 1. Domestic MASTER CSV
    for candidate in (
        instance.data_root / CONSUMER_MASTER_FILENAME,
        instance.data_root / "MASTER.csv",
        instance.root / "derived" / "MASTER.csv",
    ):
        if candidate.is_file():
            master_rows = _read_csv_rows(candidate)
            break

    # 2. Foreign registration CSV
    for candidate in (
        instance.data_root / FOREIGN_REGISTRATION_CSV_FILENAME,
        instance.data_root / "ops_sync_v041" / FOREIGN_REGISTRATION_CSV_FILENAME,
        instance.data_root / "foreign_players_registration_current.csv",
    ):
        if candidate.is_file():
            foreign_rows = _read_csv_rows(candidate)
            break

    # 3. Player identity registry
    for candidate in (
        instance.data_root / "player_identity" / "identity_registry.json",
        instance.data_root / "identity_registry.json",
    ):
        if candidate.is_file():
            try:
                loaded = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    identity_registry = loaded
            except (OSError, ValueError):
                pass
            break

    # 4. Season stats records (if present)
    for candidate in (
        instance.data_root / "season_stats.json",
        instance.data_root / "player_season_stats.json",
        instance.data_root / "season_stats.jsonl",
    ):
        if candidate.is_file():
            season_stats_records = _read_json_or_jsonl(candidate)
            break

    # 5. Game logs directory
    game_logs_dir = instance.data_root / "game_logs"
    if game_logs_dir.is_dir():
        game_stats_records = _load_game_logs_from_dir(game_logs_dir)

    # 6. Operational checkpoint bundles + cutoff timestamp
    for ckpt_candidate in (
        instance.data_root / "ops_sync_v041" / "operational_checkpoint.json",
        instance.data_root / "ops_sync" / "operational_checkpoint.json",
    ):
        if ckpt_candidate.is_file():
            try:
                ckpt = json.loads(ckpt_candidate.read_text(encoding="utf-8"))
                if isinstance(ckpt, dict):
                    if isinstance(ckpt.get("updated_at"), str):
                        data_cutoff = ckpt["updated_at"]
                    raw_bundles = ckpt.get("consumed_bundles")
                    if isinstance(raw_bundles, dict):
                        document_bundles = [
                            dict(v) for _, v in sorted(raw_bundles.items()) if isinstance(v, dict)
                        ]
                    elif isinstance(raw_bundles, list):
                        document_bundles = [dict(v) for v in raw_bundles if isinstance(v, dict)]
            except (OSError, ValueError):
                pass
            break

    # 7. Negative receipts
    for nr_candidate in (
        instance.data_root / "negative_receipts.jsonl",
        instance.data_root / "ledger" / "negative_receipts.jsonl",
    ):
        if nr_candidate.is_file():
            negative_receipts = _read_json_or_jsonl(nr_candidate)
            break

    # 8. Coverage ledger (REQ-230 P0-1)
    coverage_ledger: Optional[Dict[str, Any]] = None
    ledger_candidate = instance.data_root / "coverage_ledger.json"
    if ledger_candidate.is_file():
        try:
            loaded_ledger = json.loads(ledger_candidate.read_text(encoding="utf-8"))
            if isinstance(loaded_ledger, dict):
                coverage_ledger = loaded_ledger
        except (OSError, ValueError):
            pass

    # 9. Overseas tenures (D-01 factual index, REQ-250)
    overseas_tenures: List[Dict[str, Any]] = []
    for ov_candidate in (
        instance.data_root / "person_overseas_tenures.jsonl",
        instance.data_root / "person_overseas_tenures.json",
    ):
        if ov_candidate.is_file():
            overseas_tenures = _read_json_or_jsonl(ov_candidate)
            break

    # 10. Youth national tenures (4-state enum, REQ-250)
    youth_national_tenures: List[Dict[str, Any]] = []
    for yt_candidate in (
        instance.data_root / "youth_national_tenures.jsonl",
        instance.data_root / "youth_national_tenures.json",
    ):
        if yt_candidate.is_file():
            youth_national_tenures = _read_json_or_jsonl(yt_candidate)
            break

    # 11. Social profiles & posts (REQ-251)
    social_profiles: List[Dict[str, Any]] = []
    sp_candidate = instance.data_root / "social_profiles.json"
    if sp_candidate.is_file():
        try:
            loaded_sp = json.loads(sp_candidate.read_text(encoding="utf-8"))
            if isinstance(loaded_sp, dict) and isinstance(loaded_sp.get("profiles"), list):
                social_profiles = [x for x in loaded_sp["profiles"] if isinstance(x, dict)]
            elif isinstance(loaded_sp, list):
                social_profiles = [x for x in loaded_sp if isinstance(x, dict)]
        except (OSError, ValueError):
            pass

    social_posts: List[Dict[str, Any]] = []
    posts_candidate = instance.data_root / "social_posts.jsonl"
    if posts_candidate.is_file():
        social_posts = _read_json_or_jsonl(posts_candidate)

    # 12. REQ-272 E4: Modern staging/ & shards/ projection alignment
    person_registry_doc: Optional[Dict[str, Any]] = None
    modern_observed_until: Optional[str] = None
    # Precedence: legacy CSV < root/shards < data_root/shards < root/staging < data_root/staging.
    # Iterate in ascending precedence so newer staging/ strictly overrides stale shards/ and legacy CSVs.
    modern_dirs: List[Path] = []
    seen_mdirs: set[Path] = set()
    for d in (
        instance.root / "shards",
        instance.data_root / "shards",
        instance.root / "staging",
        instance.data_root / "staging",
    ):
        if d.is_dir():
            resolved_d = d.resolve()
            if resolved_d not in seen_mdirs:
                seen_mdirs.add(resolved_d)
                modern_dirs.append(d)
    for mdir in modern_dirs:
        if (mdir / "person_registry.json").is_file():
            try:
                loaded_pr = json.loads((mdir / "person_registry.json").read_text(encoding="utf-8"))
                if isinstance(loaded_pr, dict) and isinstance(loaded_pr.get("persons"), list):
                    if not loaded_pr.get("schema"):
                        loaded_pr["schema"] = "cba-kb.person-registry.v1"
                    person_registry_doc = loaded_pr
            except (OSError, ValueError):
                pass
        for cp_name in ("operational_checkpoint.json", "shard_manifest.json", "manifest.json"):
            cp_p = mdir / cp_name
            if cp_p.is_file():
                try:
                    cp_obj = json.loads(cp_p.read_text(encoding="utf-8"))
                    if isinstance(cp_obj, dict):
                        obs = str(cp_obj.get("observed_until") or cp_obj.get("as_of") or "").strip()
                        if obs and (modern_observed_until is None or obs > modern_observed_until):
                            modern_observed_until = obs
                except (OSError, ValueError):
                    pass
        for mr_name in ("master_rows.jsonl", "domestic_registrations.jsonl"):
            if (mdir / mr_name).is_file():
                modern_mr = _read_json_or_jsonl(mdir / mr_name)
                if modern_mr:
                    master_rows = modern_mr
                    break
        for fr_name in ("foreign_registrations.jsonl", "foreign_rows.jsonl"):
            if (mdir / fr_name).is_file():
                modern_fr = _read_json_or_jsonl(mdir / fr_name)
                if modern_fr:
                    modern_keys = {
                        str(r.get("record_key") or r.get("record_id") or "")
                        for r in modern_fr
                        if isinstance(r, Mapping) and (r.get("record_key") or r.get("record_id"))
                    }
                    fallback_fr = [
                        r for r in foreign_rows
                        if not isinstance(r, Mapping)
                        or str(r.get("record_key") or r.get("record_id") or "") not in modern_keys
                    ]
                    foreign_rows = [*modern_fr, *fallback_fr]
                    break
        for ss_name in ("season_stats.jsonl", "season_stats.json"):
            if (mdir / ss_name).is_file():
                modern_ss = _read_json_or_jsonl(mdir / ss_name)
                if modern_ss:
                    season_stats_records = modern_ss
                    break
        if (mdir / "game_logs").is_dir():
            modern_gl = _load_game_logs_from_dir(mdir / "game_logs")
            if modern_gl:
                game_stats_records = modern_gl

    if modern_observed_until and (not data_cutoff or modern_observed_until > str(data_cutoff)[:10]):
        data_cutoff = modern_observed_until

    return {
        "master_rows": master_rows,
        "foreign_rows": foreign_rows,
        "identity_registry": identity_registry,
        "person_registry": person_registry_doc,
        "season_stats_records": season_stats_records,
        "game_stats_records": game_stats_records,
        "document_bundles": document_bundles,
        "negative_receipts": negative_receipts,
        "data_cutoff": data_cutoff,
        "observed_until": modern_observed_until,
        "coverage_ledger": coverage_ledger,
        "overseas_tenures": overseas_tenures,
        "youth_national_tenures": youth_national_tenures,
        "social_profiles": social_profiles,
        "social_posts": social_posts,
    }


def _find_active_negative_receipt(
    query: str,
    negative_receipts: Sequence[Dict[str, Any]],
    *,
    now_utc: datetime,
) -> Optional[Dict[str, Any]]:
    q_norm = _norm_key(query)
    if not q_norm:
        return None
    best: Optional[tuple[datetime, Dict[str, Any]]] = None
    for rec in negative_receipts or ():
        if not isinstance(rec, dict):
            continue
        if rec.get("schema") != "cba-kb.negative-receipt.v1":
            continue
        if _norm_key(rec.get("query_person")) != q_norm:
            continue
        checked_raw = rec.get("checked_at_utc")
        ttl_hours = rec.get("ttl_hours")
        if not isinstance(checked_raw, str) or isinstance(ttl_hours, bool) or not isinstance(ttl_hours, (int, float)):
            continue
        try:
            checked_dt = datetime.fromisoformat(checked_raw.strip().replace("Z", "+00:00"))
        except ValueError:
            continue
        if checked_dt.tzinfo is None:
            checked_dt = checked_dt.replace(tzinfo=timezone.utc)
        expires_at = checked_dt + timedelta(hours=float(ttl_hours))
        if expires_at >= now_utc:
            if best is None or checked_dt > best[0]:
                best = (checked_dt, dict(rec))
    return best[1] if best is not None else None


def _season_sort_key(season: Any) -> tuple[int, int]:
    """Parse season strings like '2026-2027' or '2026' into (end_year, start_year) for descending sort."""
    s = str(season or "").strip()
    if not s:
        return (0, 0)
    m = re.match(r"^(\d{4})\s*[-/]\s*(\d{4})$", s)
    if m:
        return (int(m.group(2)), int(m.group(1)))
    m2 = re.search(r"(\d{4})", s)
    if m2:
        yr = int(m2.group(1))
        return (yr, yr)
    return (0, 0)


def resolve_authoritative_current_club(
    *,
    target_season: str = "2026-2027",
    domestic_records: Sequence[Mapping[str, Any]] = (),
    foreign_records: Sequence[Mapping[str, Any]] = (),
    roster_ledger: Sequence[Mapping[str, Any]] = (),
    role_tenures: Sequence[Mapping[str, Any]] = (),
    person_uid: Optional[str] = None,
    player_name: Optional[str] = None,
    fallback_club: Optional[str] = None,
) -> Optional[str]:
    """Deterministically resolve authoritative current_club.

    Priority:
    1. Official domestic/foreign registration rows in `target_season`.
    2. `roster_ledger` ACTIVE/RETAINED/JOINED entries in `target_season`
       (excluding DEPARTED_OR_TRANSFERRED).
    3. `role_tenures` sorted descending by `(season_end, season_start)`.
    """
    t_season = str(target_season or "2026-2027").strip()
    p_uid_norm = _norm_key(person_uid)
    p_name_norm = _norm_key(player_name)

    departed_clubs: set[str] = set()
    active_ledger_entries: List[tuple[str, str]] = []
    for row in roster_ledger or ():
        if not isinstance(row, Mapping):
            continue
        r_season = str(row.get("season") or "").strip()
        if r_season != t_season:
            continue
        r_uid = _norm_key(row.get("person_uid"))
        r_name = _norm_key(row.get("player_name") or row.get("canonical_name"))
        if p_uid_norm and r_uid:
            if r_uid != p_uid_norm:
                continue
        elif p_name_norm and r_name:
            if r_name != p_name_norm:
                continue
        elif p_uid_norm or p_name_norm:
            continue

        club_val = _resolve_display_club_label(row.get("club") or row.get("organization_name") or row.get("organization_id"))
        if not club_val:
            continue
        status = str(row.get("status") or "").strip().upper()
        movement = str(row.get("movement_category") or "").strip().upper()
        if status in {"DEPARTED_OR_TRANSFERRED", "DEPARTED", "WAIVED", "TRANSFERRED"} or movement in {
            "DEPARTED_OR_TRANSFERRED",
            "DEPARTED",
            "WAIVED",
            "TRANSFERRED",
        }:
            departed_clubs.add(_norm_key(club_val))
        elif status in {"ACTIVE", "RETAINED", "JOINED", "REGISTERED"} or (
            not status and movement in {"RETAINED", "JOINED", "SIGNED"}
        ):
            ts = str(row.get("updated_at") or row.get("published_at") or "").strip()
            active_ledger_entries.append((ts, club_val))

    # Priority 1: target_season official registration records (permutation-invariant:
    # domestic before foreign, newer published_at wins, tie breaks lexicographically by club)
    reg_target_entries: List[tuple[int, str, str]] = []
    reg_all_sorted: List[tuple[tuple[int, int], int, str]] = []
    for kind_rank, records in ((0, domestic_records or ()), (1, foreign_records or ())):
        for rec in records:
            if not isinstance(rec, Mapping):
                continue
            r_season = str(rec.get("season") or "").strip()
            c_val = str(rec.get("club_official") or rec.get("club") or rec.get("club_id") or "").strip()
            if not c_val:
                continue
            pub_ts = str(rec.get("published_at") or rec.get("updated_at") or "").strip()
            if r_season == t_season:
                reg_target_entries.append((kind_rank, pub_ts, c_val))
            reg_all_sorted.append((_season_sort_key(r_season), kind_rank, c_val))
    if reg_target_entries:
        reg_target_entries.sort(key=lambda item: item[2])
        reg_target_entries.sort(key=lambda item: item[1], reverse=True)
        reg_target_entries.sort(key=lambda item: item[0])
        return reg_target_entries[0][2]

    # Priority 2: target_season active roster_ledger (permutation-invariant)
    if active_ledger_entries:
        active_ledger_entries.sort(key=lambda item: item[1])
        active_ledger_entries.sort(key=lambda item: item[0], reverse=True)
        return active_ledger_entries[0][1]

    # Priority 3: role_tenures sorted descending by (season_end, season_start), tie-break by org_name
    valid_tenures = [t for t in (role_tenures or ()) if isinstance(t, Mapping)]
    valid_tenures.sort(
        key=lambda t: _resolve_display_club_label(t.get("organization_name") or t.get("club") or t.get("organization_id"))
    )
    valid_tenures.sort(
        key=lambda t: (
            _season_sort_key(t.get("season_end") or t.get("season")),
            _season_sort_key(t.get("season_start") or t.get("season")),
        ),
        reverse=True,
    )
    for t in valid_tenures:
        org_n = _resolve_display_club_label(t.get("organization_name") or t.get("club") or t.get("organization_id"))
        if org_n and _norm_key(org_n) not in departed_clubs:
            return org_n

    # Fallback: latest registration record (if not departed) or fallback_club
    if reg_all_sorted:
        reg_all_sorted.sort(key=lambda item: item[2])
        reg_all_sorted.sort(key=lambda item: item[1])
        reg_all_sorted.sort(key=lambda item: item[0], reverse=True)
        for _sk, _kr, c_val in reg_all_sorted:
            if _norm_key(c_val) not in departed_clubs:
                return c_val

    if fallback_club and _norm_key(fallback_club) not in departed_clubs:
        return str(fallback_club).strip() or None
    return None


def _build_candidate_pool(
    *,
    master_rows: Sequence[Dict[str, Any]],
    foreign_rows: Sequence[Dict[str, Any]],
    identity_registry: Optional[Dict[str, Any]],
    person_registry: Optional[Mapping[str, Any]] = None,
    season: str = "2026-2027",
    roster_ledger: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Build unified person candidate skeletons without merging distinct identities."""
    candidates: List[Dict[str, Any]] = []
    by_uid: Dict[str, Dict[str, Any]] = {}
    by_pid: Dict[str, Dict[str, Any]] = {}

    # 1. Seed from identity_registry
    reg = identity_registry if isinstance(identity_registry, dict) else {}
    aliases_by_uid: Dict[str, List[str]] = {}
    for a in reg.get("aliases") or ():
        if isinstance(a, dict) and a.get("player_uid") and a.get("alias"):
            aliases_by_uid.setdefault(str(a["player_uid"]), []).append(str(a["alias"]).strip())

    trusted_record_links: Dict[str, str] = {}
    for link in reg.get("record_links") or ():
        if (
            isinstance(link, dict)
            and link.get("link_status") == "same"
            and link.get("record_key")
            and link.get("player_uid")
        ):
            trusted_record_links[str(link["record_key"]).strip()] = str(link["player_uid"]).strip()

    for p in reg.get("players") or ():
        if not isinstance(p, dict):
            continue
        uid = str(p.get("player_uid") or "").strip()
        cname = str(p.get("canonical_name") or "").strip()
        pid = str(p.get("provider_player_id") or p.get("player_id") or "").strip() or None
        club_primary = str(p.get("club") or p.get("club_official") or p.get("club_id") or "").strip() or None
        clubs_hist: List[str] = []
        for raw_c in (
            p.get("club"),
            p.get("club_official"),
            *(p.get("clubs_history") or () if isinstance(p.get("clubs_history"), list) else ()),
        ):
            sc = str(raw_c or "").strip()
            if sc and sc not in clubs_hist:
                clubs_hist.append(sc)
        if not clubs_hist and club_primary:
            clubs_hist.append(club_primary)
        reg_club_tokens = {
            _norm_key(p.get("club")),
            _norm_key(p.get("club_official")),
            _norm_key(p.get("club_id")),
            *(_norm_key(x) for x in clubs_hist),
        }
        reg_club_tokens.discard("")
        if not uid and not cname:
            continue
        entry: Dict[str, Any] = {
            "player_uid": uid or None,
            "player_id": pid,
            "player_name": cname or uid,
            "player_name_en": str(p.get("name_en") or "").strip() or None,
            "aliases": list(aliases_by_uid.get(uid, [])),
            "current_club": club_primary,
            "clubs_history": clubs_hist,
            "_reg_club_tokens": reg_club_tokens,
            "registration_type": None,
            "jersey_number": None,
            "position": None,
            "domestic_records": [],
            "foreign_records": [],
        }
        candidates.append(entry)
        if uid:
            by_uid[uid] = entry
        if pid:
            by_pid.setdefault(pid, entry)

    # 1b. Seed or enrich from person_registry (PERS-* <-> linked_player_uids / provider_player_ids)
    if isinstance(person_registry, Mapping):
        for pr in person_registry.get("persons") or ():
            if not isinstance(pr, Mapping):
                continue
            pers_uid = str(pr.get("person_uid") or "").strip()
            cname = str(pr.get("canonical_name") or "").strip()
            if not pers_uid and not cname:
                continue
            ext = pr.get("external_ids") if isinstance(pr.get("external_ids"), Mapping) else {}
            linked_uids: List[str] = []
            for raw_u in (*(pr.get("linked_player_uids") or ()), pr.get("player_uid"), ext.get("player_uid")):
                su = str(raw_u or "").strip()
                if su and su not in linked_uids:
                    linked_uids.append(su)
            prov_ids: List[str] = []
            for raw_p in (
                *(pr.get("provider_player_ids") or ()),
                pr.get("cba_player_id"),
                pr.get("provider_player_id"),
                ext.get("cba_player_id"),
                ext.get("provider_player_id"),
            ):
                sp = str(raw_p or "").strip()
                if sp and sp not in prov_ids:
                    prov_ids.append(sp)

            tenures = [dict(t) for t in (pr.get("role_tenures") or ()) if isinstance(t, Mapping)]
            pr_clubs_hist: List[str] = []
            for t in tenures:
                org_n = _resolve_display_club_label(t.get("organization_name") or t.get("club") or t.get("organization_id"))
                if org_n and org_n not in pr_clubs_hist:
                    pr_clubs_hist.append(org_n)
            for raw_c in (pr.get("current_club"), pr.get("primary_club")):
                sc = str(raw_c or "").strip()
                if sc and sc not in pr_clubs_hist:
                    pr_clubs_hist.append(sc)
            pr_club_tokens = {_norm_key(x) for x in pr_clubs_hist if _norm_key(x)}

            existing_c: Optional[Dict[str, Any]] = None
            for lu in linked_uids:
                if lu in by_uid:
                    existing_c = by_uid[lu]
                    break
            if existing_c is None:
                for pp in prov_ids:
                    if pp in by_pid:
                        existing_c = by_pid[pp]
                        break

            sorted_pr_tenures = sorted(
                tenures,
                key=lambda t: (
                    _season_sort_key(t.get("season_end") or t.get("season")),
                    _season_sort_key(t.get("season_start") or t.get("season")),
                ),
                reverse=True,
            )
            inferred_pr_role = str(
                pr.get("primary_role")
                or (sorted_pr_tenures[0].get("role") if sorted_pr_tenures else "")
                or "PLAYER"
            ).strip()
            if existing_c is not None:
                if pers_uid and not existing_c.get("person_uid"):
                    existing_c["person_uid"] = pers_uid
                if prov_ids:
                    existing_c.setdefault("provider_player_ids", [])
                    for pp in prov_ids:
                        if pp not in existing_c["provider_player_ids"]:
                            existing_c["provider_player_ids"].append(pp)
                if tenures and not existing_c.get("role_tenures"):
                    existing_c["role_tenures"] = tenures
                if inferred_pr_role and not existing_c.get("entity_role"):
                    existing_c["entity_role"] = inferred_pr_role
                existing_c.setdefault("_reg_club_tokens", set()).update(pr_club_tokens)
                for a in pr.get("aliases") or ():
                    sa = str(a or "").strip()
                    if sa and sa not in existing_c["aliases"]:
                        existing_c["aliases"].append(sa)
                if pers_uid:
                    by_uid.setdefault(pers_uid, existing_c)
                for lu in linked_uids:
                    by_uid.setdefault(lu, existing_c)
                for pp in prov_ids:
                    by_pid.setdefault(pp, existing_c)
            else:
                auth_club = resolve_authoritative_current_club(
                    target_season=season,
                    role_tenures=tenures,
                    roster_ledger=roster_ledger or (),
                    person_uid=pers_uid,
                    player_name=cname,
                    fallback_club=str(pr.get("current_club") or pr.get("primary_club") or "").strip() or None,
                )
                new_pr_entry: Dict[str, Any] = {
                    "person_uid": pers_uid or None,
                    "player_uid": linked_uids[0] if linked_uids else None,
                    "player_id": prov_ids[0] if prov_ids else None,
                    "provider_player_ids": prov_ids,
                    "player_name": cname or pers_uid,
                    "player_name_en": str(pr.get("name_en") or "").strip() or None,
                    "aliases": [str(a).strip() for a in (pr.get("aliases") or ()) if str(a).strip()],
                    "current_club": auth_club,
                    "clubs_history": pr_clubs_hist,
                    "role_tenures": tenures,
                    "entity_role": inferred_pr_role,
                    "_reg_club_tokens": pr_club_tokens,
                    "registration_type": None,
                    "jersey_number": None,
                    "position": None,
                    "domestic_records": [],
                    "foreign_records": [],
                }
                candidates.append(new_pr_entry)
                if pers_uid:
                    by_uid.setdefault(pers_uid, new_pr_entry)
                for lu in linked_uids:
                    by_uid.setdefault(lu, new_pr_entry)
                for pp in prov_ids:
                    by_pid.setdefault(pp, new_pr_entry)

    def _candidate_clubs_norm(c: Dict[str, Any]) -> set[str]:
        clubs = {_norm_key(c.get("current_club"))}
        clubs.update(_norm_key(x) for x in (c.get("clubs_history") or ()))
        clubs.update(c.get("_reg_club_tokens") or ())
        for rec in c.get("domestic_records") or ():
            if isinstance(rec, dict):
                clubs.add(_norm_key(rec.get("club_official")))
                clubs.add(_norm_key(rec.get("club_id")))
        clubs.discard("")
        return clubs

    def _is_club_compatible(
        c: Dict[str, Any],
        row_clubs_norm: set[str],
        *,
        former_club_norm: str = "",
    ) -> bool:
        # Fail closed when either side lacks club evidence: missing club is never compatibility proof.
        if not row_clubs_norm:
            return False
        c_clubs = _candidate_clubs_norm(c)
        if not c_clubs:
            return False
        if c_clubs & row_clubs_norm:
            return True
        if former_club_norm and former_club_norm in c_clubs:
            return True
        return False

    # 2. Enrich or add from domestic MASTER rows (fail-closed on missing/conflicting club or unknown explicit ID)
    by_name_domestic: Dict[str, List[Dict[str, Any]]] = {}
    for c in candidates:
        nk = _norm_key(c["player_name"])
        if nk:
            by_name_domestic.setdefault(nk, []).append(c)

    unmatched_master_by_name_club: Dict[tuple[str, str], Dict[str, Any]] = {}
    for row in master_rows or ():
        if not isinstance(row, dict):
            continue
        pname = str(row.get("player") or row.get("player_name") or "").strip()
        if not pname:
            continue
        club_official = str(row.get("club_official") or row.get("club") or "").strip()
        club_id = str(row.get("club_id") or "").strip()
        club = club_official or club_id
        row_clubs_norm = {_norm_key(club_official), _norm_key(club_id)}
        row_clubs_norm.discard("")
        former_club_norm = _norm_key(row.get("former_club"))
        nk = _norm_key(pname)

        target: Optional[Dict[str, Any]] = None
        # Explicit stable identifier binding takes precedence and NEVER falls back to name merge
        row_uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
        row_pid = str(row.get("provider_player_id") or row.get("player_id") or "").strip()
        if not row_uid:
            rk = str(row.get("record_key") or "").strip()
            if rk and rk in trusted_record_links:
                row_uid = trusted_record_links[rk]

        if row_uid:
            if row_uid in by_uid:
                target = by_uid[row_uid]
            else:
                new_c = {
                    "player_uid": row_uid,
                    "player_id": row_pid or None,
                    "player_name": pname,
                    "player_name_en": None,
                    "aliases": [],
                    "current_club": club or None,
                    "clubs_history": [club] if club else [],
                    "registration_type": "DOMESTIC",
                    "jersey_number": None,
                    "position": None,
                    "domestic_records": [],
                    "foreign_records": [],
                }
                candidates.append(new_c)
                by_uid[row_uid] = new_c
                if row_pid:
                    by_pid.setdefault(row_pid, new_c)
                by_name_domestic.setdefault(nk, []).append(new_c)
                target = new_c
        elif row_pid:
            if row_pid in by_pid:
                target = by_pid[row_pid]
            else:
                new_c = {
                    "player_uid": None,
                    "player_id": row_pid,
                    "player_name": pname,
                    "player_name_en": None,
                    "aliases": [],
                    "current_club": club or None,
                    "clubs_history": [club] if club else [],
                    "registration_type": "DOMESTIC",
                    "jersey_number": None,
                    "position": None,
                    "domestic_records": [],
                    "foreign_records": [],
                }
                candidates.append(new_c)
                by_pid[row_pid] = new_c
                by_name_domestic.setdefault(nk, []).append(new_c)
                target = new_c
        else:
            existing = by_name_domestic.get(nk, [])
            compatible = [
                c for c in existing
                if _is_club_compatible(c, row_clubs_norm, former_club_norm=former_club_norm)
            ]
            if len(compatible) == 1:
                target = compatible[0]

        if target is None:
            # Never auto-merge across missing/conflicting clubs or ambiguous candidates
            key = (nk, _norm_key(club))
            if not club or key not in unmatched_master_by_name_club:
                new_c = {
                    "player_uid": None,
                    "player_id": None,
                    "player_name": pname,
                    "player_name_en": None,
                    "aliases": [],
                    "current_club": club or None,
                    "clubs_history": [club] if club else [],
                    "registration_type": "DOMESTIC",
                    "jersey_number": None,
                    "position": None,
                    "domestic_records": [],
                    "foreign_records": [],
                }
                if club:
                    unmatched_master_by_name_club[key] = new_c
                candidates.append(new_c)
                by_name_domestic.setdefault(nk, []).append(new_c)
                target = new_c
            else:
                target = unmatched_master_by_name_club[key]

        target["domestic_records"].append(dict(row))
        if not target.get("registration_type"):
            target["registration_type"] = "DOMESTIC"
        if row.get("position") and not target.get("position"):
            target["position"] = str(row.get("position")).strip() or None
        if row.get("jersey_number") and not target.get("jersey_number"):
            target["jersey_number"] = str(row.get("jersey_number")).strip() or None
        if club:
            if club not in target["clubs_history"]:
                target["clubs_history"].append(club)
            target["current_club"] = club

    # 3. Enrich or add from foreign registration rows (fail-closed on missing/conflicting club or unknown explicit ID)
    unmatched_foreign_by_key: Dict[tuple[str, str, str], Dict[str, Any]] = {}
    for row in foreign_rows or ():
        if not isinstance(row, dict):
            continue
        p_zh = str(row.get("player_zh") or "").strip()
        p_en = str(row.get("player_en") or "").strip()
        if not p_zh and not p_en:
            continue
        club = str(row.get("club") or "").strip()
        row_clubs_norm = {_norm_key(club)} if club else set()
        jersey = str(row.get("jersey_number") or "").strip() or None
        pos = str(row.get("position") or "").strip() or None

        target = None
        row_uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
        row_pid = str(row.get("provider_player_id") or row.get("player_id") or "").strip()
        if row_uid:
            if row_uid in by_uid:
                target = by_uid[row_uid]
            else:
                new_f = {
                    "player_uid": row_uid,
                    "player_id": row_pid or None,
                    "player_name": p_zh or p_en,
                    "player_name_en": p_en or None,
                    "aliases": [p_en] if p_en and p_zh else [],
                    "current_club": club or None,
                    "clubs_history": [club] if club else [],
                    "registration_type": "FOREIGN",
                    "jersey_number": jersey,
                    "position": pos,
                    "domestic_records": [],
                    "foreign_records": [],
                }
                candidates.append(new_f)
                by_uid[row_uid] = new_f
                if row_pid:
                    by_pid.setdefault(row_pid, new_f)
                target = new_f
        elif row_pid:
            if row_pid in by_pid:
                target = by_pid[row_pid]
            else:
                new_f = {
                    "player_uid": None,
                    "player_id": row_pid,
                    "player_name": p_zh or p_en,
                    "player_name_en": p_en or None,
                    "aliases": [p_en] if p_en and p_zh else [],
                    "current_club": club or None,
                    "clubs_history": [club] if club else [],
                    "registration_type": "FOREIGN",
                    "jersey_number": jersey,
                    "position": pos,
                    "domestic_records": [],
                    "foreign_records": [],
                }
                candidates.append(new_f)
                by_pid[row_pid] = new_f
                target = new_f
        else:
            matched_c: List[Dict[str, Any]] = []
            for c in candidates:
                c_keys = {
                    _norm_key(c.get("player_name")),
                    _norm_key(c.get("player_name_en")),
                    *(_norm_key(a) for a in c.get("aliases") or ()),
                }
                c_keys.discard("")
                if (p_zh and _norm_key(p_zh) in c_keys) or (p_en and _norm_key(p_en) in c_keys):
                    if _is_club_compatible(c, row_clubs_norm):
                        matched_c.append(c)
            if len(matched_c) == 1:
                target = matched_c[0]

        if target is None:
            fkey = (_norm_key(p_zh), _norm_key(p_en), _norm_key(club))
            if not club or fkey not in unmatched_foreign_by_key:
                new_f = {
                    "player_uid": None,
                    "player_id": None,
                    "player_name": p_zh or p_en,
                    "player_name_en": p_en or None,
                    "aliases": [p_en] if p_en and p_zh else [],
                    "current_club": club or None,
                    "clubs_history": [club] if club else [],
                    "registration_type": "FOREIGN",
                    "jersey_number": jersey,
                    "position": pos,
                    "domestic_records": [],
                    "foreign_records": [],
                }
                if club:
                    unmatched_foreign_by_key[fkey] = new_f
                candidates.append(new_f)
                target = new_f
            else:
                target = unmatched_foreign_by_key[fkey]

        target["foreign_records"].append(dict(row))
        target["registration_type"] = "FOREIGN"
        if p_en and not target.get("player_name_en"):
            target["player_name_en"] = p_en
        if p_en and p_en not in target["aliases"]:
            target["aliases"].append(p_en)
        if jersey:
            target["jersey_number"] = jersey
        if pos:
            target["position"] = pos
        if club:
            if club not in target["clubs_history"]:
                target["clubs_history"].append(club)
            target["current_club"] = club

    for c in candidates:
        c.pop("_reg_club_tokens", None)
        auth_club = resolve_authoritative_current_club(
            target_season=season,
            domestic_records=c.get("domestic_records") or (),
            foreign_records=c.get("foreign_records") or (),
            roster_ledger=roster_ledger or (),
            role_tenures=c.get("role_tenures") or (),
            person_uid=c.get("person_uid") or c.get("player_uid"),
            player_name=c.get("player_name"),
            fallback_club=c.get("current_club"),
        )
        c["current_club"] = auth_club
    return candidates


def resolve_person_query(
    query: str,
    *,
    instance: Optional[Instance] = None,
    master_rows: Optional[Sequence[Dict[str, Any]]] = None,
    foreign_rows: Optional[Sequence[Dict[str, Any]]] = None,
    identity_registry: Optional[Dict[str, Any]] = None,
    person_registry: Optional[Mapping[str, Any]] = None,
    season: str = "2026-2027",
    roster_ledger: Optional[Sequence[Mapping[str, Any]]] = None,
    negative_receipts: Optional[Sequence[Dict[str, Any]]] = None,
    data_cutoff: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    precomputed_pool: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Resolve a person query across domestic MASTER, foreign registration CSV, and identity registry.

    Returns status in {"RESOLVED", "UNDECIDED", "NOT_FOUND_IN_LOCAL_KB"}.
    Never auto-merges homonym candidates; never fabricates unknown persons.
    """
    if not isinstance(query, str) or not query.strip():
        raise ValueError("PERSON_QUERY_REQUIRED")

    discovered = _discover_instance_inputs(instance) if instance is not None else {}
    m_rows = list(master_rows) if master_rows is not None else list(discovered.get("master_rows") or [])
    f_rows = list(foreign_rows) if foreign_rows is not None else list(discovered.get("foreign_rows") or [])
    id_reg = identity_registry if identity_registry is not None else discovered.get("identity_registry")
    neg_recs = (
        list(negative_receipts)
        if negative_receipts is not None
        else list(discovered.get("negative_receipts") or [])
    )
    cutoff = data_cutoff if data_cutoff is not None else discovered.get("data_cutoff")
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)

    q_clean = query.strip()
    q_norm = _norm_key(q_clean)
    pool = (
        list(precomputed_pool)
        if precomputed_pool is not None
        else _build_candidate_pool(
            master_rows=m_rows,
            foreign_rows=f_rows,
            identity_registry=id_reg,
            person_registry=person_registry,
            season=season,
            roster_ledger=roster_ledger,
        )
    )

    # 1. Exact ID match (person_uid, player_uid, official player_id, or provider_player_ids)
    id_matches = [
        c for c in pool
        if (c.get("person_uid") and _norm_key(c["person_uid"]) == q_norm)
        or (c.get("player_uid") and _norm_key(c["player_uid"]) == q_norm)
        or (c.get("player_id") and _norm_key(c["player_id"]) == q_norm)
        or any(_norm_key(pp) == q_norm for pp in (c.get("provider_player_ids") or ()))
    ]
    if len(id_matches) == 1:
        person = id_matches[0]
        return {
            "status": "RESOLVED",
            "query": q_clean,
            "person": person,
            "candidates": [person],
            "local_data_cutoff": cutoff,
            "negative_receipt_hit": False,
            "negative_receipt": None,
        }

    # 2. Name / English name / alias match
    matched: List[Dict[str, Any]] = []
    for c in pool:
        keys = {
            _norm_key(c.get("player_name")),
            _norm_key(c.get("player_name_en")),
            *(_norm_key(a) for a in c.get("aliases") or ()),
        }
        keys.discard("")
        if q_norm in keys:
            matched.append(c)

    if len(matched) == 1:
        person = matched[0]
        return {
            "status": "RESOLVED",
            "query": q_clean,
            "person": person,
            "candidates": [person],
            "local_data_cutoff": cutoff,
            "negative_receipt_hit": False,
            "negative_receipt": None,
        }

    if len(matched) > 1:
        sorted_cands = sorted(
            matched,
            key=lambda c: (
                str(c.get("player_uid") or ""),
                str(c.get("player_id") or ""),
                str(c.get("current_club") or ""),
            ),
        )
        return {
            "status": "UNDECIDED",
            "query": q_clean,
            "person": None,
            "candidates": sorted_cands,
            "local_data_cutoff": cutoff,
            "negative_receipt_hit": False,
            "negative_receipt": None,
        }

    active_nr = _find_active_negative_receipt(q_clean, neg_recs, now_utc=now)
    return {
        "status": "NOT_FOUND_IN_LOCAL_KB",
        "query": q_clean,
        "person": None,
        "candidates": [],
        "local_data_cutoff": cutoff,
        "negative_receipt_hit": active_nr is not None,
        "negative_receipt": active_nr,
    }


def _person_match_tokens(person: Dict[str, Any]) -> set[str]:
    tokens = {
        _norm_key(person.get("player_uid")),
        _norm_key(person.get("player_id")),
        _norm_key(person.get("player_name")),
        _norm_key(person.get("player_name_en")),
        *(_norm_key(a) for a in person.get("aliases") or ()),
    }
    tokens.discard("")
    return tokens


def _season_stats_sort_key(rec: Dict[str, Any]) -> tuple[int, int, str, str]:
    mt = str(rec.get("match_type") or "").strip().upper()
    if mt in ("REGULAR", "1", "常规赛"):
        mt_rank = 0
    elif mt in ("PLAYOFFS", "2", "季后赛"):
        mt_rank = 1
    else:
        mt_rank = 2
    sc = str(rec.get("scope") or "").strip().upper()
    if sc == "WHOLE_SEASON":
        sc_rank = 0
    elif sc == "TEAM_SPLIT":
        sc_rank = 1
    else:
        sc_rank = 2
    team_key = str(rec.get("team_name") or rec.get("team_id") or "")
    rec_id = str(rec.get("record_id") or "")
    return (mt_rank, sc_rank, team_key, rec_id)


def _extract_provider_player_ids(
    person: Mapping[str, Any],
    extra_ids: Sequence[str] = (),
) -> set[str]:
    """Extract normalized provider player IDs for exact homonym-safe stats matching."""
    ids: set[str] = set()
    for single_key in ("player_id", "provider_player_id"):
        val = _norm_key(person.get(single_key))
        if val:
            ids.add(val)
    raw_multi = person.get("provider_player_ids")
    if isinstance(raw_multi, Sequence) and not isinstance(raw_multi, (str, bytes)):
        for item in raw_multi:
            val = _norm_key(item)
            if val:
                ids.add(val)
    for item in extra_ids or ():
        val = _norm_key(item)
        if val:
            ids.add(val)
    return ids


def _stats_record_matches_person(
    rec: Mapping[str, Any],
    *,
    uids: set[str],
    provider_ids: set[str],
    pname: str,
) -> bool:
    """Exact ID-first stats matching with zero homonym cross-contamination (REQ-242 P0-E1)."""
    r_uid = _norm_key(rec.get("player_uid"))
    if rec.get("person_uid") and _norm_key(rec["person_uid"]) in uids:
        return True
    r_pid = _norm_key(rec.get("provider_player_id") or rec.get("player_id"))
    r_name = _norm_key(rec.get("player_name"))

    if provider_ids:
        if r_pid and r_pid in provider_ids:
            return True
        if uids and r_uid in uids and (not r_pid or r_pid in provider_ids):
            return True
        return False
    if uids:
        return bool(r_uid and r_uid in uids)
    return bool(pname and r_name == pname)


def _match_season_stats(
    person: Dict[str, Any],
    season_stats_records: Sequence[Dict[str, Any]],
    *,
    season: str,
    provider_player_ids: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    uids = {_norm_key(person.get("player_uid")), _norm_key(person.get("person_uid"))}
    uids.discard("")
    provider_ids = _extract_provider_player_ids(person, provider_player_ids)
    pname = _norm_key(person.get("player_name"))

    matched: List[Dict[str, Any]] = []
    for rec in season_stats_records or ():
        if not isinstance(rec, dict):
            continue
        if season and rec.get("season") and str(rec["season"]) != str(season):
            continue
        if _stats_record_matches_person(rec, uids=uids, provider_ids=provider_ids, pname=pname):
            matched.append(rec)
    matched.sort(key=_season_stats_sort_key)
    return matched


def _match_prior_season_stats(
    person: Dict[str, Any],
    season_stats_records: Sequence[Dict[str, Any]],
    *,
    target_season: str,
    provider_player_ids: Sequence[str] = (),
) -> tuple[Optional[str], List[Dict[str, Any]]]:
    """Find the latest prior season (< target_season) stats records for a resolved person."""
    uids = {_norm_key(person.get("player_uid")), _norm_key(person.get("person_uid"))}
    uids.discard("")
    provider_ids = _extract_provider_player_ids(person, provider_player_ids)
    pname = _norm_key(person.get("player_name"))

    by_season: Dict[str, List[Dict[str, Any]]] = {}
    for rec in season_stats_records or ():
        if not isinstance(rec, dict):
            continue
        rec_season = str(rec.get("season") or "").strip()
        if not rec_season or not _is_prior_season(rec_season, target_season):
            continue
        if _stats_record_matches_person(rec, uids=uids, provider_ids=provider_ids, pname=pname):
            by_season.setdefault(rec_season, []).append(rec)

    if not by_season:
        return None, []

    latest_prior = max(
        by_season.keys(),
        key=lambda s: (_parse_season_start_year(s) or -1, s),
    )
    rows = sorted(by_season[latest_prior], key=_season_stats_sort_key)
    return latest_prior, rows


def _build_season_stats_table_rows(
    records: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for rec in sorted(records, key=_season_stats_sort_key):
        if not isinstance(rec, dict):
            continue
        rec_metrics = rec.get("metrics") if isinstance(rec.get("metrics"), dict) else {}
        prov = rec.get("provenance") if isinstance(rec.get("provenance"), dict) else {}
        core_metrics = {
            col: rec_metrics.get(col) if rec_metrics.get(col) is not None else rec.get(col)
            for col in CORE_SEASON_STATS_COLUMNS
        }
        rows.append({
            "season": str(rec.get("season") or ""),
            "match_type": str(rec.get("match_type") or "").strip() or "UNKNOWN",
            "scope": str(rec.get("scope") or "").strip() or "UNKNOWN",
            "team_id": rec.get("team_id"),
            "team_name": _resolve_display_club_label(rec.get("team_name") or rec.get("club")),
            "record_id": rec.get("record_id"),
            "captured_at": prov.get("captured_at"),
            "locator": prov.get("locator") or rec.get("record_id"),
            "metrics": core_metrics,
        })
    return rows


_CAREER_WEIGHTED_AVG_METRICS = (
    "minutes_per_game",
    "points_per_game",
    "rebounds_per_game",
    "assists_per_game",
    "steals_per_game",
    "blocks_per_game",
    "turnovers_per_game",
    "field_goals_percentage",
    "three_point_percentage",
    "free_throws_percentage",
)


def _to_number(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return None


def _compute_career_summary(rows: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Compute deduplicated career totals & GP-weighted averages without double-counting
    WHOLE_SEASON vs TEAM_SPLIT rows in the same season."""
    if not rows:
        return None
    by_season: Dict[str, List[Mapping[str, Any]]] = {}
    for r in rows:
        s_key = str(r.get("season") or "").strip() or "UNKNOWN"
        by_season.setdefault(s_key, []).append(r)

    deduped: List[Mapping[str, Any]] = []
    for s_key in sorted(by_season.keys(), key=lambda s: (_parse_season_start_year(s) or -1, s)):
        s_rows = by_season[s_key]
        whole_rows = [
            r for r in s_rows
            if str(r.get("scope") or "").strip().upper() == "WHOLE_SEASON"
        ]
        if whole_rows:
            deduped.append(whole_rows[0])
        else:
            deduped.extend(s_rows)

    total_gp = 0
    total_gs = 0
    has_gs = False
    weighted_sums: Dict[str, float] = {m: 0.0 for m in _CAREER_WEIGHTED_AVG_METRICS}
    weighted_gps: Dict[str, float] = {m: 0.0 for m in _CAREER_WEIGHTED_AVG_METRICS}

    for r in deduped:
        metrics = r.get("metrics") if isinstance(r.get("metrics"), Mapping) else r
        gp_num = _to_number(metrics.get("games_played"))
        if gp_num is None or gp_num <= 0:
            continue
        gp_int = int(round(gp_num))
        total_gp += gp_int
        gs_num = _to_number(metrics.get("games_started"))
        if gs_num is not None and gs_num >= 0:
            has_gs = True
            total_gs += int(round(gs_num))
        for col in _CAREER_WEIGHTED_AVG_METRICS:
            m_val = _to_number(metrics.get(col))
            if m_val is not None:
                weighted_sums[col] += m_val * gp_num
                weighted_gps[col] += gp_num

    if total_gp <= 0:
        return None

    summary: Dict[str, Any] = {
        "games_played": total_gp,
        "games_started": total_gs if has_gs else None,
    }
    for col in _CAREER_WEIGHTED_AVG_METRICS:
        if weighted_gps[col] > 0:
            summary[col] = round(weighted_sums[col] / weighted_gps[col], 1)
        else:
            summary[col] = None
    return summary


def _compute_season_span(seasons_seen: set[str]) -> Optional[str]:
    if not seasons_seen:
        return None
    start_years: List[int] = []
    end_years: List[int] = []
    for s in seasons_seen:
        m = re.match(r"^\s*(\d{4})\s*[-–—/]\s*(\d{4})\s*$", s)
        if m:
            start_years.append(int(m.group(1)))
            end_years.append(int(m.group(2)))
        else:
            sy = _parse_season_start_year(s)
            if sy is not None:
                start_years.append(sy)
                end_years.append(sy + 1)
    if not start_years or not end_years:
        return None
    return f"{min(start_years)}–{max(end_years)}"


def build_career_season_stats_tables(
    person: Mapping[str, Any],
    season_stats_records: Sequence[Mapping[str, Any]],
    *,
    linked_player_uids: Sequence[str] = (),
    provider_player_ids: Sequence[str] = (),
    career_coverage_mode: Optional[str] = None,
    observed_until: Optional[str] = None,
) -> Dict[str, Any]:
    """Assemble multi-season Regular Season + Playoffs career tables with Chinese team names,
    exact `provider_player_ids` matching, honest coverage metadata, and zero double-counting
    between WHOLE_SEASON and TEAM_SPLIT rows (REQ-241 P0-2, REQ-242 P0-E1)."""
    uids = {
        _norm_key(person.get("person_uid")), _norm_key(person.get("player_uid")),
        *(_norm_key(u) for u in (linked_player_uids or ())),
    }
    uids.discard("")
    provider_ids = _extract_provider_player_ids(person, provider_player_ids)
    pname = _norm_key(person.get("player_name") or person.get("canonical_name"))

    matched: List[Dict[str, Any]] = []
    for rec in season_stats_records or ():
        if not isinstance(rec, Mapping):
            continue
        if _stats_record_matches_person(rec, uids=uids, provider_ids=provider_ids, pname=pname):
            matched.append(dict(rec))

    def _career_sort_key(rec: Mapping[str, Any]) -> tuple[int, str, int, str, str]:
        s_str = str(rec.get("season") or "").strip()
        s_year = _parse_season_start_year(s_str)
        sc = str(rec.get("scope") or "").strip().upper()
        sc_rank = 0 if sc == "WHOLE_SEASON" else (1 if sc == "TEAM_SPLIT" else 2)
        team_k = str(rec.get("team_name") or rec.get("team_id") or "")
        rec_id = str(rec.get("record_id") or "")
        return (s_year if s_year is not None else 9999, s_str, sc_rank, team_k, rec_id)

    regular_rows: List[Dict[str, Any]] = []
    playoffs_rows: List[Dict[str, Any]] = []
    unclassified_rows: List[Dict[str, Any]] = []
    seasons_seen: set[str] = set()
    captured_dates: List[str] = []

    for rec in sorted(matched, key=_career_sort_key):
        s_str = str(rec.get("season") or "").strip()
        rec_metrics = rec.get("metrics") if isinstance(rec.get("metrics"), Mapping) else {}
        prov = rec.get("provenance") if isinstance(rec.get("provenance"), Mapping) else {}
        core_metrics = {
            col: rec_metrics.get(col) if rec_metrics.get(col) is not None else rec.get(col)
            for col in CORE_SEASON_STATS_COLUMNS
        }
        raw_tname = str(rec.get("team_name") or rec.get("club") or "").strip()
        raw_tid = rec.get("team_id") if rec.get("team_id") is not None else rec.get("organization_id")
        if raw_tname and not raw_tname.isdigit() and not raw_tname.upper().startswith("ORG-"):
            resolved_team_name = raw_tname
        elif raw_tid is not None and str(raw_tid).strip():
            fb_t = None if raw_tname.upper().startswith("ORG-") else (raw_tname or None)
            resolved_team_name = _resolve_team_name_zh(raw_tid, fallback_name=fb_t)
        elif raw_tname:
            fb_t = None if raw_tname.upper().startswith("ORG-") else raw_tname
            resolved_team_name = _resolve_team_name_zh(raw_tname, fallback_name=fb_t)
        else:
            resolved_team_name = "-"

        from .game_analytics import compute_shot_zone_profile

        mt_val = (
            rec.get("competition_phase")
            if rec.get("competition_phase") is not None
            else (rec.get("match_type") if rec.get("match_type") is not None else rec.get("phase"))
        )
        mt_raw = str(mt_val if mt_val is not None else "").strip()
        mt_norm = mt_raw.upper()
        if mt_norm in ("PLAYOFFS", "PLAYOFF", "2", "季后赛"):
            bucket = playoffs_rows
            comp_phase = "PLAYOFFS"
        elif mt_norm in ("REGULAR", "REGULAR_SEASON", "1", "常规赛"):
            bucket = regular_rows
            comp_phase = "REGULAR"
        else:
            bucket = unclassified_rows
            comp_phase = "UNKNOWN"

        for m_col, a_col, p_col in (
            ("field_goals_made", "field_goals_attempted", "fg_pct"),
            ("three_point_made", "three_point_attempted", "three_pt_pct"),
            ("free_throws_made", "free_throws_attempted", "ft_pct"),
        ):
            if core_metrics.get(p_col) is None:
                mv = rec_metrics.get(m_col) if rec_metrics.get(m_col) is not None else rec.get(m_col)
                av = rec_metrics.get(a_col) if rec_metrics.get(a_col) is not None else rec.get(a_col)
                if isinstance(mv, (int, float)) and not isinstance(mv, bool) and isinstance(av, (int, float)) and not isinstance(av, bool) and float(av) > 0:
                    core_metrics[p_col] = round((float(mv) / float(av)) * 100.0, 1)

        if s_str:
            seasons_seen.add(s_str)

        cap_at = prov.get("captured_at")
        if isinstance(cap_at, str) and len(cap_at.strip()) >= 10:
            date_prefix = cap_at.strip()[:10]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_prefix):
                captured_dates.append(date_prefix)

        row_obj: Dict[str, Any] = {
            "season": s_str,
            "match_type": mt_raw or comp_phase,
            "competition_phase": comp_phase,
            "scope": str(rec.get("scope") or "").strip() or "UNKNOWN",
            "team_id": raw_tid,
            "team_name": resolved_team_name,
            "record_id": rec.get("record_id"),
            "captured_at": cap_at,
            "locator": prov.get("locator") or rec.get("record_id"),
            "metrics": core_metrics,
            "shot_zone_profile": compute_shot_zone_profile(rec),
        }
        bucket.append(row_obj)

    raw_mode = str(
        career_coverage_mode
        or person.get("career_coverage_mode")
        or ""
    ).strip().upper()
    effective_mode = (
        "FULL_CBA_CAREER" if raw_mode == "FULL_CBA_CAREER" else "PARTIAL_SEASONS_OBSERVED"
    )
    effective_as_of: Optional[str] = None
    if isinstance(observed_until, str) and observed_until.strip():
        effective_as_of = observed_until.strip()[:10]
    elif captured_dates:
        effective_as_of = max(captured_dates)

    reg_seasons_seen = {
        str(r.get("season") or "").strip()
        for r in regular_rows
        if isinstance(r, Mapping)
        and str(r.get("season") or "").strip()
        and isinstance((r.get("metrics") or {}).get("games_played"), (int, float))
        and not isinstance((r.get("metrics") or {}).get("games_played"), bool)
        and float((r.get("metrics") or {}).get("games_played")) > 0
    }
    return {
        "regular_season_rows": regular_rows,
        "playoffs_rows": playoffs_rows,
        "unclassified_phase_rows": unclassified_rows,
        "regular_career_summary": _compute_career_summary(regular_rows),
        "playoffs_career_summary": _compute_career_summary(playoffs_rows),
        "seasons_count": len(reg_seasons_seen),
        "season_span": _compute_season_span(seasons_seen),
        "career_coverage_mode": effective_mode,
        "career_stats_completeness": effective_mode,
        "observed_until": effective_as_of,
        "career_stats_as_of": effective_as_of,
    }


def _match_game_stats(
    person: Dict[str, Any],
    game_stats_records: Sequence[Dict[str, Any]],
    *,
    season: str,
    provider_player_ids: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    uids = {_norm_key(person.get("player_uid")), _norm_key(person.get("person_uid"))}
    uids.discard("")
    provider_ids = _extract_provider_player_ids(person, provider_player_ids)
    pname = _norm_key(person.get("player_name"))

    matched: List[Dict[str, Any]] = []
    all_person_games: List[Dict[str, Any]] = []
    for rec in game_stats_records or ():
        if not isinstance(rec, dict):
            continue
        if _stats_record_matches_person(rec, uids=uids, provider_ids=provider_ids, pname=pname):
            all_person_games.append(rec)
            if not season or not rec.get("season") or str(rec["season"]) == str(season):
                matched.append(rec)
    if matched:
        return matched
    if not all_person_games:
        return []
    # Cross-season fallback: pick the latest available season with public game_logs
    available_seasons = [str(r.get("season") or "").strip() for r in all_person_games if str(r.get("season") or "").strip()]
    if not available_seasons:
        return all_person_games
    latest_season = max(available_seasons)
    return [r for r in all_person_games if str(r.get("season") or "").strip() == latest_season]


def _is_club_adjacent_to_name(text: str, player_name: str, club: str) -> bool:
    if not text or not player_name or not club:
        return False
    t_norm = _norm_key(text)
    p_norm = _norm_key(player_name)
    c_norm = _norm_key(club)
    if not p_norm or not c_norm or c_norm not in t_norm:
        return False
    for pattern in (
        f"{p_norm}（{c_norm}）",
        f"{p_norm}({c_norm})",
        f"{p_norm}（{c_norm}",
        f"{p_norm}({c_norm}",
        f"{c_norm}{p_norm}",
        f"{c_norm} {p_norm}",
    ):
        if pattern in t_norm:
            return True
    return False


def _match_document_bundles(
    person: Dict[str, Any],
    document_bundles: Sequence[Dict[str, Any]],
    *,
    roster_candidates: Optional[Sequence[Dict[str, Any]]] = None,
    visibility: str = "internal_full",
) -> List[Dict[str, Any]]:
    tokens = _person_match_tokens(person)
    id_tokens = {
        _norm_key(person.get("player_uid")),
        _norm_key(person.get("player_id")),
    }
    id_tokens.discard("")

    person_name_raw = str(person.get("player_name") or "").strip()
    person_name_norm = _norm_key(person_name_raw)
    person_clubs_raw: List[str] = []
    for raw_c in (
        person.get("current_club"),
        *(person.get("clubs_history") or ()),
    ):
        sc = str(raw_c or "").strip()
        if sc and sc not in person_clubs_raw:
            person_clubs_raw.append(sc)
    person_clubs_norm = {_norm_key(c) for c in person_clubs_raw} - {""}

    is_homonym = False
    other_homonym_clubs: List[str] = []
    enrich_fn = None
    if roster_candidates is not None:
        from .consumer_surface import enrich_bundle_matched_persons

        enrich_fn = enrich_bundle_matched_persons
        if person_name_norm:
            same_name = [
                c
                for c in roster_candidates
                if isinstance(c, dict)
                and _norm_key(c.get("player_name") or c.get("player")) == person_name_norm
            ]
            distinct_keys = {
                (
                    _norm_key(c.get("player_uid")),
                    _norm_key(c.get("player_id")),
                    _norm_key(c.get("current_club") or c.get("club_official") or c.get("club")),
                )
                for c in same_name
            }
            if len(distinct_keys) >= 2:
                is_homonym = True
                p_uid = _norm_key(person.get("player_uid"))
                for c in same_name:
                    c_club = str(
                        c.get("current_club") or c.get("club_official") or c.get("club") or ""
                    ).strip()
                    c_uid = _norm_key(c.get("player_uid"))
                    if c_club and _norm_key(c_club) not in person_clubs_norm:
                        if not (p_uid and c_uid and p_uid == c_uid):
                            if c_club not in other_homonym_clubs:
                                other_homonym_clubs.append(c_club)

    matched: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    for b in document_bundles or ():
        if not isinstance(b, dict):
            continue
        doc_id = str(b.get("doc_id") or "").strip()
        if doc_id and doc_id in seen_ids:
            continue

        effective_bundle = (
            enrich_fn(b, roster_candidates=roster_candidates)
            if enrich_fn is not None
            else b
        )
        mp = {_norm_key(x) for x in (effective_bundle.get("matched_persons") or ()) if x}

        if is_homonym:
            hit = bool(id_tokens and (mp & id_tokens))
            if not hit and (mp & tokens):
                text = f"{b.get('title') or ''}\n{b.get('body') or ''}"
                text_norm = _norm_key(text)
                own_adjacent = any(
                    _is_club_adjacent_to_name(text, person_name_raw, c)
                    for c in person_clubs_raw
                )
                other_adjacent = any(
                    _is_club_adjacent_to_name(text, person_name_raw, c)
                    for c in other_homonym_clubs
                )
                if own_adjacent:
                    hit = True
                elif other_adjacent:
                    hit = False
                else:
                    has_own = any(cn in text_norm for cn in person_clubs_norm)
                    has_other = any(
                        _norm_key(c) in text_norm
                        for c in other_homonym_clubs
                        if _norm_key(c)
                    )
                    hit = bool(has_own and not has_other)
        else:
            hit = bool(mp & tokens)
            if not hit:
                title_norm = _norm_key(b.get("title"))
                candidate_names: List[str] = []
                if roster_candidates:
                    candidate_names = sorted(
                        {
                            _norm_key(
                                c.get("player_name")
                                or c.get("canonical_name")
                                or c.get("player")
                                or c.get("player_zh")
                            )
                            for c in roster_candidates
                            if isinstance(c, dict)
                        }
                        - tokens
                        - {""},
                        key=lambda n: (-len(n), n),
                    )
                for tok in sorted(tokens, key=lambda t: (-len(t), t)):
                    if len(tok) < 2:
                        continue
                    occupied_title_spans: List[tuple[int, int]] = []
                    for lname in candidate_names:
                        if len(lname) > len(tok):
                            occupied_title_spans.extend(
                                find_boundary_safe_name_spans(
                                    title_norm,
                                    lname,
                                    occupied_spans=occupied_title_spans,
                                )
                            )
                    if find_boundary_safe_name_spans(
                        title_norm,
                        tok,
                        occupied_spans=occupied_title_spans,
                    ):
                        hit = True
                        break

        if hit:
            if doc_id:
                seen_ids.add(doc_id)
            raw_title = str(b.get("title") or "").strip()
            if visibility == "public_safe":
                safe_title = (
                    "-"
                    if (not raw_title or (doc_id and raw_title.casefold() == doc_id.casefold()))
                    else raw_title
                )
            else:
                safe_title = raw_title or doc_id or "-"
            matched.append({
                "doc_id": doc_id or "-",
                "source_tier": b.get("source_tier") or "T2",
                "completeness": b.get("completeness") or "full",
                "published_at": b.get("published_at"),
                "title": safe_title,
                "canonical_url": b.get("canonical_url"),
                "disclosure_posture": b.get("disclosure_posture"),
            })
    return matched


def _summarize_recent_games_safe(
    records: Sequence[Dict[str, Any]],
    *,
    window: int = 5,
) -> Dict[str, Any]:
    """Summarize recent games via strict `summarize_recent_games`, with a clean
    fallback for lightweight game-log dicts (e.g. `played=True` without full v1 schema)."""
    try:
        return summarize_recent_games(records, window=window)
    except GameStatsValidationError:
        normalized_records: List[Dict[str, Any]] = []
        for r in records:
            if not isinstance(r, Mapping):
                continue
            if isinstance(r.get("metrics"), Mapping):
                normalized_records.append(dict(r))
            elif any(k in r for k in ("points", "rebounds", "assists", "steals", "blocks", "minutes_played")):
                metrics = {
                    k: r[k]
                    for k in ("points", "rebounds", "assists", "steals", "blocks", "minutes_played")
                    if r.get(k) is not None
                }
                normalized_records.append({**r, "metrics": metrics})
        if not normalized_records:
            raise
        records = normalized_records
        ordered = sorted(
            (dict(r) for r in records),
            key=lambda r: (str(r.get("game_date") or ""), str(r.get("game_id") or "")),
            reverse=True,
        )
        played: List[Dict[str, Any]] = []
        dnp_count = 0
        for rec in ordered:
            is_dnp = rec.get("dnp") is True or rec.get("played") is False
            if is_dnp:
                dnp_count += 1
            else:
                played.append(rec)
        window_games = played[:window]
        avg_keys = ("points", "rebounds", "assists", "steals", "blocks", "minutes_played")
        averages: Dict[str, Optional[float]] = {}
        for k in avg_keys:
            vals = [
                float(g["metrics"][k])
                for g in window_games
                if isinstance(g.get("metrics"), Mapping) and g["metrics"].get(k) is not None
            ]
            averages[k] = round(sum(vals) / len(vals), 4) if vals else None

        def _sum_pair(made_key: str, att_key: str) -> tuple[Optional[int], Optional[int], Optional[float]]:
            m_vals = [
                int(g["metrics"][made_key])
                for g in window_games
                if isinstance(g.get("metrics"), Mapping) and g["metrics"].get(made_key) is not None
            ]
            a_vals = [
                int(g["metrics"][att_key])
                for g in window_games
                if isinstance(g.get("metrics"), Mapping) and g["metrics"].get(att_key) is not None
            ]
            tm = sum(m_vals) if m_vals else None
            ta = sum(a_vals) if a_vals else None
            pct = round(tm / ta, 4) if tm is not None and ta is not None and ta > 0 else None
            return tm, ta, pct

        fg_m, fg_a, fg_p = _sum_pair("field_goals_made", "field_goals_attempted")
        tp_m, tp_a, tp_p = _sum_pair("three_point_made", "three_point_attempted")
        ft_m, ft_a, ft_p = _sum_pair("free_throws_made", "free_throws_attempted")
        latest_game_date = (
            max((str(g.get("game_date") or "") for g in window_games), default=None)
            or None
        )
        captured_dates = [
            str(g["provenance"]["captured_at"]).strip()
            for g in ordered
            if isinstance(g.get("provenance"), Mapping) and g["provenance"].get("captured_at")
        ]
        return {
            "semantic_grain": "PLAYER_GAME_STATS",
            "window": window,
            "played_games_in_window": len(window_games),
            "total_played_games": len(played),
            "dnp_games_count": dnp_count,
            "averages": averages,
            "shooting_totals": {
                "fg_made": fg_m,
                "fg_attempted": fg_a,
                "fg_pct": fg_p,
                "tp_made": tp_m,
                "tp_attempted": tp_a,
                "tp_pct": tp_p,
                "ft_made": ft_m,
                "ft_attempted": ft_a,
                "ft_pct": ft_p,
            },
            "latest_game_date": latest_game_date,
            "latest_captured_at": max(captured_dates) if captured_dates else None,
            "games": [{**g, "is_revised": False} for g in window_games],
            "revision_summaries": [],
        }


def build_person_card(
    query: str,
    *,
    season: str = "2026-2027",
    recent_games_window: int = 5,
    instance: Optional[Instance] = None,
    master_rows: Optional[Sequence[Dict[str, Any]]] = None,
    foreign_rows: Optional[Sequence[Dict[str, Any]]] = None,
    identity_registry: Optional[Dict[str, Any]] = None,
    season_stats_records: Optional[Sequence[Dict[str, Any]]] = None,
    game_stats_records: Optional[Sequence[Dict[str, Any]]] = None,
    document_bundles: Optional[Sequence[Dict[str, Any]]] = None,
    negative_receipts: Optional[Sequence[Dict[str, Any]]] = None,
    output_dir: Optional[str | Path] = None,
    register_for_sync: bool = False,
    known_drive_ids: Sequence[str] = (),
    coverage_ledger: Optional[Dict[str, Any]] = None,
    observation_horizon: Optional[Dict[str, Any]] = None,
    game_stats_degraded: bool = False,
    entity_role: Optional[str] = None,
    visibility: str = "internal_full",
    card_style: str = "classic",
    coach_role_facets: Optional[Any] = None,
    person_registry: Optional[Mapping[str, Any]] = None,
    role_tenures: Optional[Sequence[Any]] = None,
    story_records: Optional[Sequence[Mapping[str, Any]]] = None,
    timeline_events: Optional[Sequence[Mapping[str, Any]]] = None,
    encyclopedia_clues: Optional[Sequence[Mapping[str, Any]]] = None,
    bio_profile: Optional[Any] = None,
    person_bio_profiles: Optional[Mapping[str, Any]] = None,
    overseas_tenures: Optional[Sequence[Mapping[str, Any]]] = None,
    youth_national_tenures: Optional[Sequence[Mapping[str, Any]]] = None,
    social_profiles: Optional[Mapping[str, Any] | Sequence[Mapping[str, Any]]] = None,
    social_posts: Optional[Sequence[Mapping[str, Any]]] = None,
    roster_ledger: Optional[Sequence[Mapping[str, Any]]] = None,
    resolved_candidate: Optional[Mapping[str, Any]] = None,
    managed_current_club: str | None = "",
    precomputed_pool: Optional[Sequence[Dict[str, Any]]] = None,
    match_results: Optional[Sequence[Mapping[str, Any]]] = None,
    combine_metrics: Optional[Sequence[Mapping[str, Any]]] = None,
    withheld_anomalies: Optional[Sequence[Mapping[str, Any]]] = None,
    data_quality_flags: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Assemble and render an on-demand research card for any player in local KB.

    Zero network calls, zero Google Drive API calls.
    """
    vis = validate_card_visibility(visibility)
    style = validate_card_style(card_style)
    discovered = _discover_instance_inputs(instance) if instance is not None else {}
    obs_horizon: Optional[Dict[str, Any]] = None
    if isinstance(observation_horizon, dict):
        obs_horizon = dict(observation_horizon)
    elif isinstance(coverage_ledger, dict):
        obs_horizon = evaluate_league_coverage(coverage_ledger)
    elif isinstance(discovered.get("coverage_ledger"), dict):
        obs_horizon = evaluate_league_coverage(discovered["coverage_ledger"])
    modern_obs = discovered.get("observed_until")
    if isinstance(modern_obs, str) and modern_obs.strip():
        modern_obs = modern_obs.strip()
        if obs_horizon is None:
            obs_horizon = {
                "observed_until": modern_obs,
                "as_of": modern_obs,
                "source": "staging_modern_projection",
            }
        else:
            prev_obs = str(obs_horizon.get("observed_until") or obs_horizon.get("as_of") or "").strip()
            if not prev_obs or modern_obs > prev_obs[:10]:
                obs_horizon["observed_until"] = modern_obs
                obs_horizon["as_of"] = modern_obs
                obs_horizon["source"] = "staging_modern_projection"
    if person_registry is None and isinstance(discovered.get("person_registry"), Mapping):
        person_registry = discovered["person_registry"]
    m_rows = list(master_rows) if master_rows is not None else list(discovered.get("master_rows") or [])
    f_rows = list(foreign_rows) if foreign_rows is not None else list(discovered.get("foreign_rows") or [])
    id_reg = identity_registry if identity_registry is not None else discovered.get("identity_registry")
    s_stats = (
        list(season_stats_records)
        if season_stats_records is not None
        else list(discovered.get("season_stats_records") or [])
    )
    g_stats = (
        list(game_stats_records)
        if game_stats_records is not None
        else list(discovered.get("game_stats_records") or [])
    )
    doc_bundles = (
        list(document_bundles)
        if document_bundles is not None
        else list(discovered.get("document_bundles") or [])
    )
    neg_recs = (
        list(negative_receipts)
        if negative_receipts is not None
        else list(discovered.get("negative_receipts") or [])
    )

    if resolved_candidate is not None:
        if not query.startswith("PERS-") or resolved_candidate.get("person_uid") != query:
            raise ValueError("RESOLVED_CANDIDATE_QUERY_MISMATCH")
        candidate = copy.deepcopy(dict(resolved_candidate))
        resolution = {
            "status": "RESOLVED", "query": query, "person": candidate, "candidates": [candidate],
            "local_data_cutoff": discovered.get("data_cutoff"),
            "negative_receipt_hit": False, "negative_receipt": None,
        }
    else:
        resolution = resolve_person_query(
            query,
            master_rows=m_rows,
            foreign_rows=f_rows,
            identity_registry=id_reg,
            person_registry=person_registry,
            season=season,
            roster_ledger=roster_ledger,
            negative_receipts=neg_recs,
            data_cutoff=discovered.get("data_cutoff"),
            precomputed_pool=precomputed_pool,
        )

    if resolution["status"] == "NOT_FOUND_IN_LOCAL_KB" and isinstance(person_registry, Mapping):
        from .person_registry import resolve_person_identity

        pr_res = resolve_person_identity(query, person_registry=person_registry)
        if pr_res.get("status") == "RESOLVED" and isinstance(pr_res.get("person"), Mapping):
            pr_person = dict(pr_res["person"])
            linked_uids = list(pr_person.get("linked_player_uids") or [])
            tenures = list(pr_person.get("role_tenures") or [])
            clubs_hist: List[str] = []
            for t in tenures:
                if isinstance(t, Mapping):
                    org_n = _resolve_display_club_label(t.get("organization_name") or t.get("club") or t.get("organization_id"))
                    if org_n and org_n not in clubs_hist:
                        clubs_hist.append(org_n)
            sorted_tenures = sorted(
                [t for t in tenures if isinstance(t, Mapping)],
                key=lambda t: (
                    _season_sort_key(t.get("season_end") or t.get("season")),
                    _season_sort_key(t.get("season_start") or t.get("season")),
                ),
                reverse=True,
            )
            latest_role = (
                str(sorted_tenures[0].get("role") or "").strip()
                if sorted_tenures
                else None
            )
            auth_club = resolve_authoritative_current_club(
                target_season=season,
                roster_ledger=roster_ledger or (),
                role_tenures=tenures,
                person_uid=pr_person.get("person_uid"),
                player_name=pr_person.get("canonical_name") or query.strip(),
                fallback_club=pr_person.get("current_club"),
            )
            synth_person: Dict[str, Any] = {
                "person_uid": pr_person.get("person_uid"),
                "player_uid": linked_uids[0] if linked_uids else None,
                "player_id": None,
                "provider_player_ids": list(pr_person.get("provider_player_ids") or []),
                "player_name": pr_person.get("canonical_name") or query.strip(),
                "player_name_en": None,
                "aliases": list(pr_person.get("aliases") or []),
                "current_club": auth_club,
                "clubs_history": clubs_hist,
                "role_tenures": tenures,
                "registration_type": None,
                "jersey_number": None,
                "position": None,
                "domestic_records": [],
                "foreign_records": [],
                "entity_role": entity_role or latest_role or "PLAYER",
            }
            resolution = {
                "status": "RESOLVED",
                "query": resolution["query"],
                "person": synth_person,
                "candidates": [synth_person],
                "local_data_cutoff": resolution["local_data_cutoff"],
                "negative_receipt_hit": False,
                "negative_receipt": None,
            }

    if resolution["status"] != "RESOLVED":
        return {
            "status": resolution["status"],
            "query": resolution["query"],
            "season": season,
            "person": None,
            "candidates": resolution["candidates"],
            "local_data_cutoff": resolution["local_data_cutoff"],
            "negative_receipt_hit": resolution["negative_receipt_hit"],
            "negative_receipt": resolution["negative_receipt"],
            "posture": None,
            "unknown_subkind": None,
            "recent_games_summary": None,
            "filename": None,
            "card_path": None,
            "card_sha256": None,
            "markdown": None,
            "drive_api_called": False,
            "network_called": False,
        }

    person = resolution["person"]
    matched_season = _match_season_stats(person, s_stats, season=season)
    matched_games = _match_game_stats(person, g_stats, season=season)
    recent_summary = (
        _summarize_recent_games_safe(matched_games, window=recent_games_window)
        if matched_games
        else None
    )
    roster_pool = (
        list(precomputed_pool)
        if doc_bundles and precomputed_pool is not None
        else (
            _build_candidate_pool(
                master_rows=m_rows,
                foreign_rows=f_rows,
                identity_registry=id_reg,
            )
            if doc_bundles
            else None
        )
    )
    citations = _match_document_bundles(
        person, doc_bundles, roster_candidates=roster_pool, visibility=vis
    )

    player_name = str(person.get("player_name") or query.strip())
    player_id = (
        person.get("player_id")
        or person.get("player_uid")
        or person.get("person_uid")
        or ("" if style == "wiki_v241" else "unassigned")
    )
    domestic_current, domestic_history = _build_domestic_registration_blocks(
        person.get("domestic_records") or (),
        target_season=season,
    )
    foreign_registration = _build_foreign_registration_block(
        person.get("foreign_records") or (),
        person=person,
        player_name=player_name,
        is_public=(vis == "public_safe"),
    )
    _reg_p_match = None
    if isinstance(person_registry, Mapping) and isinstance(person_registry.get("persons"), Sequence):
        _puid_cur = str(person.get("person_uid") or "").strip()
        for _rp in person_registry["persons"]:
            if isinstance(_rp, Mapping) and str(_rp.get("person_uid") or "").strip() == _puid_cur:
                _reg_p_match = _rp
                break
    explicit_non_active = (
        _reg_p_match is not None
        and "current_club" in _reg_p_match
        and _reg_p_match.get("current_club") is None
    )
    if _reg_p_match is not None:
        if _reg_p_match.get("last_registered_season") and not person.get("last_registered_season"):
            person["last_registered_season"] = _reg_p_match.get("last_registered_season")
        if _reg_p_match.get("last_registered_club") and not person.get("last_registered_club"):
            person["last_registered_club"] = _reg_p_match.get("last_registered_club")
    effective_club = resolve_authoritative_current_club(
        target_season=season,
        domestic_records=person.get("domestic_records") or (),
        foreign_records=person.get("foreign_records") or (),
        roster_ledger=roster_ledger or (),
        role_tenures=person.get("role_tenures") or (),
        person_uid=person.get("person_uid") or person.get("player_uid"),
        player_name=player_name,
        fallback_club=(
            (domestic_current or {}).get("club_official")
            or (foreign_registration or {}).get("club")
            or person.get("current_club")
        ),
    )
    if managed_current_club != "":
        effective_club = managed_current_club
    elif explicit_non_active and not domestic_current:
        effective_club = None
    person["current_club"] = effective_club

    prior_season_baseline: Optional[Dict[str, Any]] = None
    if matched_season:
        primary = matched_season[0]
        metrics = primary.get("metrics") or {}
        prov = primary.get("provenance") or {}
        metric_name = "points_per_game" if "points_per_game" in metrics else (
            next(iter(metrics), "points_per_game")
        )
        adopted_val = metrics.get(metric_name)
        posture = "CLEAN_OFFICIAL"
        unknown_subkind: Optional[str] = None
        payload: Dict[str, Any] = {
            "metric": metric_name,
            "grains": {
                "STATS": {
                    "posture": posture,
                    "season": str(primary.get("season") or season),
                    "match_type": str(primary.get("match_type") or "1"),
                    "scope": str(primary.get("scope") or "WHOLE_SEASON"),
                    "metric": metric_name,
                    "value": adopted_val,
                },
            },
            "evidence_transparency": {
                "posture": posture,
                "adopted_value": adopted_val,
                "subject_player_uid": person.get("player_uid"),
                "scope_meta": {
                    "player_name": player_name,
                    "player_id": str(player_id),
                    "team_id": primary.get("team_id"),
                    "team_name": primary.get("team_name") or person.get("current_club"),
                    "season": str(primary.get("season") or season),
                    "match_type": str(primary.get("match_type") or "1"),
                    "scope": str(primary.get("scope") or "WHOLE_SEASON"),
                    "games_played": metrics.get("games_played"),
                    "captured_at": prov.get("captured_at"),
                    "locator": prov.get("locator") or primary.get("record_id"),
                },
            },
        }
        payload["season_stats_table"] = _build_season_stats_table_rows(matched_season)
    else:
        posture = "UNKNOWN"
        unknown_subkind = "NO_SEASON_STATS_RECORDED_YET"
        payload = {
            "metric": "points_per_game",
            "grains": {
                "STATS": {
                    "posture": posture,
                    "season": season,
                    "match_type": "-",
                    "scope": "-",
                },
            },
            "evidence_transparency": {
                "posture": posture,
                "unknown_subkind": unknown_subkind,
                "subject_player_uid": person.get("player_uid"),
                "scope_meta": {
                    "player_name": player_name,
                    "player_id": str(player_id),
                    "team_name": person.get("current_club"),
                    "season": season,
                },
            },
        }
        prior_season, prior_recs = _match_prior_season_stats(
            person, s_stats, target_season=season
        )
        if prior_season and prior_recs:
            prior_rows = _build_season_stats_table_rows(prior_recs)
            prior_primary = prior_recs[0]
            prior_prov = (
                prior_primary.get("provenance")
                if isinstance(prior_primary.get("provenance"), dict)
                else {}
            )
            prior_season_baseline = {
                "season": prior_season,
                "target_season": season,
                "rows": prior_rows,
                "captured_at": prior_prov.get("captured_at"),
                "locator": prior_prov.get("locator") or prior_primary.get("record_id"),
            }
            payload["prior_season_baseline"] = prior_season_baseline

    effective_role = entity_role or str(person.get("entity_role") or "PLAYER")
    has_reg_records = bool(person.get("domestic_records") or person.get("foreign_records"))
    reg_obs_until = (foreign_registration or {}).get("published_at") or discovered.get("data_cutoff")
    stats_obs_until = None
    if matched_season:
        first_prov = matched_season[0].get("provenance")
        if isinstance(first_prov, dict):
            stats_obs_until = first_prov.get("captured_at")
    if not stats_obs_until and isinstance(recent_summary, dict):
        stats_obs_until = recent_summary.get("latest_captured_at")
    if not stats_obs_until:
        stats_obs_until = discovered.get("data_cutoff")
    ann_obs_until = discovered.get("data_cutoff")

    domain_horizons = build_person_domain_horizons(
        entity_role=effective_role,
        has_registration_records=has_reg_records,
        registration_observed_until=reg_obs_until,
        has_season_stats=bool(matched_season),
        has_game_stats=bool(matched_games),
        stats_observed_until=stats_obs_until,
        game_stats_degraded=bool(game_stats_degraded),
        has_official_announcements=bool(citations),
        announcements_observed_until=ann_obs_until,
        coverage_eval=obs_horizon,
    )
    payload["domain_horizons"] = domain_horizons

    reg_profile: Dict[str, Any] = {
        "player_name": player_name,
        "player_name_en": person.get("player_name_en"),
        "player_uid": person.get("player_uid"),
        "player_id": person.get("player_id"),
        "current_club": effective_club,
        "last_registered_season": person.get("last_registered_season"),
        "last_registered_club": person.get("last_registered_club"),
        "clubs_history": person.get("clubs_history") or [],
        "registration_type": person.get("registration_type"),
        "position": person.get("position"),
        "jersey_number": person.get("jersey_number"),
    }
    if domestic_current is not None:
        reg_profile["domestic_current"] = domestic_current
    if domestic_history:
        reg_profile["domestic_history"] = domestic_history
    if foreign_registration is not None:
        reg_profile["foreign_registration"] = foreign_registration
    payload["registration_profile"] = reg_profile

    if recent_summary is not None:
        if isinstance(recent_summary, dict):
            seasons_seen = [str(g.get("season") or "").strip() for g in (recent_summary.get("games") or ()) if isinstance(g, Mapping) and str(g.get("season") or "").strip()]
            if seasons_seen:
                recent_summary["display_season"] = seasons_seen[0]
            elif matched_games:
                m_seasons = [str(r.get("season") or "").strip() for r in matched_games if isinstance(r, Mapping) and str(r.get("season") or "").strip()]
                if m_seasons:
                    recent_summary["display_season"] = m_seasons[0]
        if isinstance(recent_summary, dict) and match_results:
            match_by_gid = {
                str(mr.get("game_id") or "").strip(): mr
                for mr in match_results
                if isinstance(mr, Mapping) and str(mr.get("game_id") or "").strip()
            }
            for g_item in recent_summary.get("games") or ():
                if not isinstance(g_item, dict):
                    continue
                mr = match_by_gid.get(str(g_item.get("game_id") or "").strip())
                if mr and mr.get("home_score") is not None and mr.get("away_score") is not None:
                    g_item["match_score"] = f"{mr['home_score']}-{mr['away_score']}"
        payload["recent_games_summary"] = recent_summary
    elif not (
        style in ("wiki_v240", "wiki_v241")
        and effective_role.strip().upper() in COACH_ENTITY_ROLES
        and not matched_season
    ):
        payload["single_game_stats_gap"] = {
            "available": False,
            "degraded": bool(game_stats_degraded),
        }
    puid_target = str(person.get("person_uid") or payload.get("person_uid") or "").strip()
    if combine_metrics and puid_target:
        payload["combine_metrics"] = [
            dict(cm) for cm in combine_metrics
            if isinstance(cm, Mapping) and str(cm.get("person_uid") or "").strip() == puid_target
        ]
    if withheld_anomalies and puid_target:
        payload["withheld_anomalies"] = [
            dict(wa) for wa in withheld_anomalies
            if isinstance(wa, Mapping) and str(wa.get("person_uid") or "").strip() == puid_target
        ]
    if data_quality_flags:
        payload["data_quality_flags"] = list(data_quality_flags)
    if citations:
        payload["external_citations"] = citations
    if obs_horizon is not None:
        payload["observation_horizon"] = obs_horizon

    resolved_person_uid: Optional[str] = (
        str(person.get("person_uid")).strip()
        if isinstance(person.get("person_uid"), str) and person.get("person_uid").strip()
        else None
    )
    resolved_bio: Optional[Dict[str, Any]] = None
    career_season_stats: Optional[Dict[str, Any]] = None
    lead_paragraph_dict: Optional[Dict[str, Any]] = None
    overall_verification_status: Optional[str] = None
    cit_reg: Optional[CitationRegistry] = None

    if style in ("wiki_v240", "wiki_v241"):
        payload["entity_role"] = effective_role
        if coach_role_facets is not None:
            payload["coach_role_facets"] = coach_role_facets
        if isinstance(person_registry, Mapping):
            from .person_registry import (
                resolve_person_identity,
                unify_player_and_coach_profile,
            )

            reg_res = resolve_person_identity(
                resolved_person_uid or player_name,
                person_registry=person_registry,
                player_uid=person.get("player_uid"),
            )
            if reg_res.get("status") == "RESOLVED" and reg_res.get("person_uid"):
                resolved_person_uid = str(reg_res["person_uid"])
                payload["unified_profile"] = unify_player_and_coach_profile(
                    resolved_person_uid,
                    person_registry=person_registry,
                )
        if role_tenures is not None:
            payload["role_tenures"] = list(role_tenures)
        if story_records is not None:
            entity_id_for_stories = (
                resolved_person_uid
                or str(person.get("person_uid") or "").strip()
                or str(person.get("player_uid") or "").strip()
            )
            if entity_id_for_stories:
                from .story_record import project_stories_for_entity

                payload["projected_stories"] = project_stories_for_entity(
                    story_records,
                    entity_id=entity_id_for_stories,
                    entity_kind="person",
                    visibility=vis,
                )
        if timeline_events is not None:
            payload["timeline_events"] = list(timeline_events)
        if encyclopedia_clues is not None:
            payload["encyclopedia_clues"] = list(encyclopedia_clues)

        raw_overseas = (
            list(overseas_tenures)
            if overseas_tenures is not None
            else list(discovered.get("overseas_tenures") or [])
        )
        raw_youth = (
            list(youth_national_tenures)
            if youth_national_tenures is not None
            else list(discovered.get("youth_national_tenures") or [])
        )
        entity_uid_for_tenures = (
            resolved_person_uid
            or str(person.get("person_uid") or "").strip()
        )
        if entity_uid_for_tenures and raw_overseas:
            from .overseas_tenure import project_overseas_tenures_for_person

            payload["overseas_tenures"] = project_overseas_tenures_for_person(
                raw_overseas,
                entity_uid_for_tenures,
                visibility=vis,
            )
        if entity_uid_for_tenures and raw_youth:
            from .youth_tenure import project_youth_tenures_for_person

            payload["youth_national_tenures"] = project_youth_tenures_for_person(
                raw_youth,
                entity_uid_for_tenures,
                visibility=vis,
            )

    if style == "wiki_v241":
        # Resolve bio_profile (enforce P0-E6 v2 provenance gate fail-closed)
        if bio_profile is not None:
            if hasattr(bio_profile, "to_dict") and callable(bio_profile.to_dict):
                resolved_bio = dict(bio_profile.to_dict())
            elif isinstance(bio_profile, Mapping):
                resolved_bio = dict(bio_profile)
        elif isinstance(person_bio_profiles, Mapping):
            from .person_registry import (
                PERSON_BIO_PROFILE_V2_SCHEMA,
                validate_person_bio_profiles,
            )

            bio_bundle: Mapping[str, Any] = person_bio_profiles
            if person_bio_profiles.get("schema") == PERSON_BIO_PROFILE_V2_SCHEMA:
                bio_bundle = validate_person_bio_profiles(person_bio_profiles, strict=True)
            raw_profiles = bio_bundle.get("profiles") or ()
            for prof in raw_profiles:
                pd = (
                    dict(prof.to_dict())
                    if hasattr(prof, "to_dict") and callable(prof.to_dict)
                    else (dict(prof) if isinstance(prof, Mapping) else None)
                )
                if not pd:
                    continue
                if resolved_person_uid and pd.get("person_uid") == resolved_person_uid:
                    resolved_bio = pd
                    break
                if not resolved_person_uid and _norm_key(pd.get("canonical_name")) == _norm_key(player_name):
                    resolved_bio = pd
                    break
        raw_bio_ev_refs: List[Mapping[str, Any]] = []
        if resolved_bio is not None:
            raw_bio_ev_refs = [
                dict(r) for r in (resolved_bio.get("evidence_refs") or ()) if isinstance(r, Mapping)
            ]
            if vis == "public_safe":
                resolved_bio = project_public_bio(resolved_bio)
            from .game_analytics import validate_calendar_birth_date

            _bio_obs_ref = stats_obs_until or (
                obs_horizon.get("observed_until") if isinstance(obs_horizon, Mapping) else None
            )
            if "birth_date" in resolved_bio:
                _valid_pcb_bday = validate_calendar_birth_date(resolved_bio.get("birth_date"), reference_date=_bio_obs_ref)
                if _valid_pcb_bday:
                    resolved_bio["birth_date"] = _valid_pcb_bday
                else:
                    resolved_bio.pop("birth_date", None)
            resolved_bio["current_club"] = effective_club
            payload["bio_profile"] = resolved_bio

        unified_map = payload.get("unified_profile") if isinstance(payload.get("unified_profile"), Mapping) else {}
        linked_uids = tuple(unified_map.get("linked_player_uids") or ())
        unified_provider_ids = tuple(unified_map.get("provider_player_ids") or ())
        bio_coverage_mode = (
            resolved_bio.get("career_coverage_mode")
            if isinstance(resolved_bio, Mapping)
            else None
        )
        career_obs_until = stats_obs_until or (
            obs_horizon.get("observed_until") if isinstance(obs_horizon, Mapping) else None
        )
        career_season_stats = build_career_season_stats_tables(
            person,
            s_stats,
            linked_player_uids=linked_uids,
            provider_player_ids=unified_provider_ids,
            career_coverage_mode=bio_coverage_mode,
            observed_until=career_obs_until,
        )
        payload["career_season_stats"] = career_season_stats

        cit_reg = CitationRegistry(visibility=vis)
        payload["citation_registry"] = cit_reg

        from .editorial_brief import compose_wiki_lead_paragraph

        lead_paragraph_dict = compose_wiki_lead_paragraph(
            person_name=player_name,
            bio_profile=resolved_bio,
            registration_profile=reg_profile,
            coach_role_facets=coach_role_facets,
            unified_profile=payload.get("unified_profile"),
            career_season_stats=career_season_stats,
            projected_stories=payload.get("projected_stories"),
            citation_registry=cit_reg,
            entity_role=effective_role,
            visibility=vis,
        )
        for _raw_ref in raw_bio_ev_refs:
            if _raw_ref.get("evidence_sha256") or _raw_ref.get("raw_sha256") or _raw_ref.get("source_page") is not None:
                cit_reg.register(
                    label=str(_raw_ref.get("label") or _raw_ref.get("title") or _raw_ref.get("url") or _raw_ref.get("source_url") or "").strip(),
                    url=_raw_ref.get("url") or _raw_ref.get("canonical_url") or _raw_ref.get("source_url"),
                    source_kind=_raw_ref.get("source_kind"),
                    published_at=_raw_ref.get("published_at") or _raw_ref.get("published_date"),
                    publisher=_raw_ref.get("publisher"),
                    source_id=_raw_ref.get("source_id"),
                    evidence_sha256=_raw_ref.get("evidence_sha256") or _raw_ref.get("raw_sha256"),
                    source_page=_raw_ref.get("source_page"),
                )
        if not cit_reg.entries():
            for _rl_ref in roster_ledger or ():
                if not isinstance(_rl_ref, Mapping):
                    continue
                if str(_rl_ref.get("person_uid") or "").strip() != (resolved_person_uid or str(person.get("person_uid") or "").strip()):
                    continue
                _rl_url = str(_rl_ref.get("source_url") or "").strip()
                if _rl_url.startswith(("https://", "http://")):
                    _rl_cidx = cit_reg.register(
                        label="CBA官方球员注册名单",
                        url=_rl_url,
                        source_kind="official_roster",
                        evidence_sha256=str(_rl_ref.get("evidence_sha256") or _rl_ref.get("raw_sha256") or "").strip() or None,
                        source_page=_rl_ref.get("source_page"),
                    )
                    if _rl_cidx is not None and isinstance(lead_paragraph_dict, dict):
                        _lmd = str(lead_paragraph_dict.get("lead_markdown") or "").rstrip()
                        if _lmd and f"[{_rl_cidx}]" not in _lmd:
                            lead_paragraph_dict["lead_markdown"] = f"{_lmd}{cit_reg.format_ref(_rl_cidx)}"
                    break
        payload["lead_paragraph"] = lead_paragraph_dict

        raw_sp = (
            social_profiles.get("profiles")
            if isinstance(social_profiles, Mapping) and isinstance(social_profiles.get("profiles"), Sequence)
            else (
                list(social_profiles)
                if isinstance(social_profiles, Sequence) and not isinstance(social_profiles, (str, bytes))
                else list(discovered.get("social_profiles") or [])
            )
        )
        raw_posts = (
            list(social_posts)
            if social_posts is not None
            else list(discovered.get("social_posts") or [])
        )
        social_uid = resolved_person_uid or str(person.get("person_uid") or "").strip()
        if social_uid and (raw_sp or raw_posts):
            from .social_workbench import project_social_for_person

            payload["social_section"] = project_social_for_person(
                social_uid,
                profiles=raw_sp or (),
                posts=raw_posts,
                visibility=vis,
            )

        overall_verification_status = _compute_overall_verification_status(
            domain_horizons,
            has_career_stats=bool(
                career_season_stats.get("regular_season_rows")
                or career_season_stats.get("playoffs_rows")
                or career_season_stats.get("unclassified_phase_rows")
            ),
            has_coach_facets=coach_role_facets is not None,
            has_bio=resolved_bio is not None,
        )
        payload["overall_verification_status"] = overall_verification_status

        from .canonical_projection import collect_person_registration_history
        from .club_registry import ClubRegistry
        _uid_for_hist = resolved_person_uid or str(person.get("person_uid") or person.get("player_uid") or "").strip()
        if _uid_for_hist:
            _orgs_for_hist = (
                instance.get("organizations")
                if isinstance(instance, Mapping) and isinstance(instance.get("organizations"), Sequence)
                else ()
            )
            _reg_for_hist = ClubRegistry(organizations=_orgs_for_hist) if _orgs_for_hist else None
            payload["registration_history"] = collect_person_registration_history(
                _uid_for_hist,
                m_rows,
                f_rows,
                list(roster_ledger or ()),
                registry=_reg_for_hist,
            )

    raw_markdown = render_research_card(
        payload,
        evidence_verified=True,
        visibility=vis,
        card_style=style,
    )
    markdown = scrub_raw_drive_ids_for_consumer(raw_markdown, known_drive_ids=known_drive_ids)
    if not markdown.rstrip().endswith("end_marker: true"):
        markdown = markdown.rstrip() + "\n\nend_marker: true\n"
    if vis == "public_safe":
        verify_public_safe_card_text(markdown)

    filename_middle = _resolve_filename_middle_segment(person, current_club=effective_club)
    if vis == "public_safe":
        filename = research_card_public_consumer_filename(
            player_name,
            filename_middle,
            season,
        )
    else:
        filename = research_card_consumer_filename(
            player_name,
            filename_middle,
            season,
        )
    card_bytes = markdown.encode("utf-8")
    card_sha256 = hashlib.sha256(card_bytes).hexdigest()
    card_path_str: Optional[str] = None

    if output_dir is not None:
        out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        card_file = out_path / filename
        atomic(card_file, card_bytes)
        card_path_str = str(card_file)

        if register_for_sync:
            manifest_path = out_path / "on_demand_cards_manifest.json"
            manifest: Dict[str, Any] = {"schema_version": 1, "cards": {}}
            if manifest_path.is_file():
                try:
                    loaded_m = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_m, dict) and isinstance(loaded_m.get("cards"), dict):
                        manifest = loaded_m
                except (OSError, ValueError):
                    pass
            key = str(person.get("player_uid") or player_id)
            manifest["cards"][key] = {
                "player_uid": person.get("player_uid"),
                "player_id": person.get("player_id"),
                "player_name": player_name,
                "season": season,
                "filename": filename,
                "card_sha256": card_sha256,
                "posture": posture,
                "unknown_subkind": unknown_subkind,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            atomic(
                manifest_path,
                (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8"),
            )

    result: Dict[str, Any] = {
        "status": "BUILT",
        "query": resolution["query"],
        "season": season,
        "visibility": vis,
        "card_style": style,
        "person": person,
        "person_uid": resolved_person_uid or person.get("person_uid") or person.get("player_uid"),
        "person_name": player_name,
        "entity_role": effective_role,
        "candidates": resolution["candidates"],
        "posture": posture,
        "unknown_subkind": unknown_subkind,
        "prior_season_baseline": prior_season_baseline,
        "domain_horizons": domain_horizons,
        "recent_games_summary": recent_summary,
        "filename": filename,
        "card_path": card_path_str,
        "card_sha256": card_sha256,
        "markdown": markdown,
        "drive_api_called": False,
        "network_called": False,
    }
    if style == "wiki_v241":
        result["career_season_stats"] = career_season_stats
        result["lead_paragraph"] = lead_paragraph_dict
        result["lead_plain_text"] = (
            lead_paragraph_dict.get("lead_plain_text", "")
            if isinstance(lead_paragraph_dict, Mapping)
            else ""
        )
        result["bio_profile"] = resolved_bio
        result["citations"] = cit_reg.entries() if cit_reg is not None else []
        result["overall_verification_status"] = overall_verification_status
        result["projected_stories"] = list(payload.get("projected_stories") or [])
        result["registration_profile"] = reg_profile
        result["overseas_tenures"] = list(payload.get("overseas_tenures") or [])
        result["youth_national_tenures"] = list(payload.get("youth_national_tenures") or [])
    if obs_horizon is not None:
        result["observation_horizon"] = obs_horizon
    return result
