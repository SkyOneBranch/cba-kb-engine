"""10-year registration anchoring and role tenure normalization (REQ-269 M1)."""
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
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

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
    from ..club_registry import ClubRegistry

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
    tenure_anchor_by_key: Dict[Tuple[str, str, str], set[str]] = defaultdict(set)
    for p_obj in persons:
        if not isinstance(p_obj, Mapping):
            continue
        p_uid = str(p_obj.get("person_uid") or "").strip()
        if not p_uid.startswith("PERS-") or p_uid.startswith("PERS-GRASS-"):
            continue
        p_names = {_norm_nm(p_obj.get("canonical_name"))}
        for al in p_obj.get("aliases") or ():
            if isinstance(al, str) and al.strip():
                p_names.add(_norm_nm(al))
        p_names.discard("")
        for t in p_obj.get("role_tenures") or ():
            if not isinstance(t, Mapping):
                continue
            t_role = str(t.get("role") or "PLAYER").strip().upper()
            if t_role and t_role != "PLAYER":
                continue
            t_seasons: List[str] = []
            if t.get("season"):
                t_seasons.append(str(t["season"]).strip())
            else:
                s0 = str(t.get("season_start") or "").strip()
                s1 = str(t.get("season_end") or "").strip()
                if s0 and (not s1 or s0 == s1):
                    t_seasons.append(s0)
            for t_ss in t_seasons:
                t_oid = _canon_oid(t.get("organization_id") or t.get("organization_name"), t_ss)
                if t_ss and t_oid:
                    for p_nm in p_names:
                        tenure_anchor_by_key[(p_nm, t_ss, t_oid)].add(p_uid)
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
        elif not cands:
            t_cands = tenure_anchor_by_key.get((nm, ss, oid), set())
            if len(t_cands) == 1:
                uid = next(iter(t_cands))
                _bind_row(r, uid, "CORROBORATED_BY_ROLE_TENURE")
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
    from ..club_registry import ClubRegistry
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
        def _extract_stints(r_obj: Mapping[str, Any]) -> list[dict]:
            existing_st = r_obj.get("tenure_stints")
            if isinstance(existing_st, list) and existing_st:
                return [dict(x) for x in existing_st if isinstance(x, Mapping)]
            sd = r_obj.get("start_date") or r_obj.get("effective_from") or r_obj.get("join_date")
            ed = r_obj.get("end_date") or r_obj.get("effective_to") or r_obj.get("leave_date")
            if sd or ed:
                return [{"season": r_obj.get("season") or r_obj.get("season_start"), "start_date": sd, "end_date": ed}]
            return []

        cur_start, cur_end, cur_row = items[0]
        cur_refs = list(cur_row.get("evidence_refs") or ())
        cur_stints = _extract_stints(cur_row)
        for nxt_start, nxt_end, nxt_row in items[1:]:
            # Coalesce overlapping or consecutive seasons (e.g. 2025-2026 + 2026-2027 -> nxt_start == cur_end)
            if nxt_start <= cur_end:
                cur_end = max(cur_end, nxt_end)
                cur_refs = _merge_evidence_refs(cur_refs, nxt_row.get("evidence_refs") or ())
                nxt_stints = _extract_stints(nxt_row)
                if cur_stints or nxt_stints:
                    cur_stints.extend(nxt_stints)
                    if len(cur_stints) >= 2:
                        cur_row["tenure_stints"] = cur_stints
                    if any(not st.get("end_date") for st in cur_stints):
                        cur_row.pop("end_date", None)
                for k, v in nxt_row.items():
                    if k not in ("season_start", "season_end", "season", "evidence_refs", "tenure_stints", "end_date") and v is not None and not cur_row.get(k):
                        cur_row[k] = v
            else:
                cur_row["season_start"] = f"{cur_start}-{cur_start + 1}"
                cur_row["season_end"] = f"{cur_end - 1}-{cur_end}"
                if cur_refs:
                    cur_row["evidence_refs"] = cur_refs
                coalesced.append(cur_row)
                cur_start, cur_end, cur_row = nxt_start, nxt_end, nxt_row
                cur_refs = list(nxt_row.get("evidence_refs") or ())
                cur_stints = _extract_stints(nxt_row)
        cur_row["season_start"] = f"{cur_start}-{cur_start + 1}"
        cur_row["season_end"] = f"{cur_end - 1}-{cur_end}"
        if cur_refs:
            cur_row["evidence_refs"] = cur_refs
        coalesced.append(cur_row)

    person["role_tenures"] = [*coalesced, *non_season.values()]
