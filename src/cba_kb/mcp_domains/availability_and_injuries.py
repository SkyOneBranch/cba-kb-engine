"""Deterministic availability status, injury timeline fusion, orthogonal pack & assertion grading (REQ-281).

Pre-split from ``analytics_and_packs.py`` to enforce ``mcp_domains/*.py <= 1,200`` lines while
implementing ``ENG-281-E1`` & ``ENG-281-E2`` homologously across HTML, PPV, SQLite, and pure-memory MCP.
"""
from __future__ import annotations

from datetime import date as _dt_date, timedelta as _dt_timedelta
import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..evidence_search import _is_official_host, classify_evidence_grade_and_badge, tier_can_access_doc
from ..game_stats import build_team_org_resolver, resolve_team_org_id
from ..mcp_auth import AuthContext, tier_allows_internal
from ..runtime_sqlite import _doc_allowed_for_low_tier

AVAILABILITY_STATUS_REQUIRED_KEYS: Tuple[str, ...] = (
    "team_completed_games",
    "player_games_played",
    "last_played_game_id",
    "last_played_game_date",
    "days_since_last_game",
    "consecutive_team_games_missed",
    "rolling_window_start_date",
    "rolling_window_end_date",
    "absence_flag",
    "active_injury_status",
    "active_injury_epistemic_basis",
)

AVAILABILITY_CLAIM_METRICS: Tuple[str, ...] = (
    "team_completed_games",
    "player_games_played",
    "days_since_last_game",
    "consecutive_team_games_missed",
)

WIRE_V33_AVAILABILITY_CODES: frozenset[str] = frozenset({
    "SEASON_ENDING_OUT",
    "OUT_INDEFINITE",
    "OUT_WEEKS",
    "DAY_TO_DAY",
    "RETURNED_TO_PLAY",
})

WIRE_V33_EPISTEMIC_BASES: frozenset[str] = frozenset({
    "OFFICIAL_MEDICAL_NOTICE",
    "CLUB_OFFICIAL_ANNOUNCEMENT",
    "COACH_OR_PRESS_STATEMENT",
    "TIER_AB_MEDIA_REPORT",
})

WIRE_V33_AUTHORITY_TIERS: frozenset[str] = frozenset({"A", "B"})

_FUSIBLE_OFFICIAL_DOMAINS = frozenset({"OFFICIAL_INJURY_REPORT", "DISCIPLINARY_SUSPENSION"})
_BLOCKED_PUBLIC_EPISTEMIC = frozenset({
    "INTERNAL_RECORD",
    "INTERNAL_CLUE",
    "REVOKED",
    "DISPUTED_CONFLICT",
    "RETRACTED",
})
_PUBLIC_ALLOWED_URS = frozenset({"PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED"})
_INJURY_CONTROL_DOMAINS = frozenset({
    "injury_availability_events",
    "injury_availability_event",
    "injury_events",
    "injury_event",
    "official_events",
    "official_event",
    "notice",
    "notices",
    "*",
})
_JOIN_EVENT_TOKENS = frozenset({
    "MID_SEASON_SIGNING",
    "SIGNING",
    "RE_SIGNING",
    "RESIGNING",
    "TRANSFER_IN",
    "JOIN",
    "NEW_REGISTRATION",
    "MID_SEASON_ROSTER_CHANGE",
    "REGISTRATION",
    "ACTIVATED",
    "LOAN_IN",
    "RETURN_TO_ROSTER",
})
_LEAVE_EVENT_SUBSTRINGS: Tuple[str, ...] = (
    "WAIV",
    "RELEAS",
    "DEREGISTER",
    "UNREGISTER",
    "CANCEL",
    "TERMINAT",
    "TRANSFER_OUT",
    "LEAVE",
    "DEPART",
    "LOAN_OUT",
    "BUYOUT",
    "CUT",
    "EXPIRE",
)
_LEAVE_ZH_TOKENS: Tuple[str, ...] = ("取消注册", "期满离队", "买断", "解约", "裁掉", "转出", "离队")
_PCT_METRICS = frozenset({"ts_pct", "efg_pct"})


def parse_iso_ymd_strict(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = val.strip()
    if len(s) < 10 or s[4:5] != "-" or s[7:8] != "-":
        return None
    ymd = s[:10]
    if not (ymd[:4].isdigit() and ymd[5:7].isdigit() and ymd[8:10].isdigit()):
        return None
    try:
        _dt_date.fromisoformat(ymd)
    except ValueError:
        return None
    return ymd


def _prev_day_ymd(ymd: str) -> str:
    try:
        return (_dt_date.fromisoformat(ymd) - _dt_timedelta(days=1)).isoformat()
    except ValueError:
        return ymd


def _infer_code_from_official_text(domain: str, text: str) -> str:
    """Map official injury/disciplinary text strictly into Wire v3.3.0 5-value availability_codes."""
    if domain == "DISCIPLINARY_SUSPENSION":
        if any(k in text for k in ("取消本赛季", "赛季停赛", "赛季报销")):
            return "SEASON_ENDING_OUT"
        if any(k in text for k in ("无限期", "停赛待定")):
            return "OUT_INDEFINITE"
        if any(k in text for k in ("停赛1场", "停赛2场", "停赛一场", "停赛两场", "每日观察")):
            return "DAY_TO_DAY"
        return "OUT_WEEKS"
    if "赛季报销" in text:
        return "SEASON_ENDING_OUT"
    if any(k in text for k in ("无限期", "归期未定", "手术")):
        return "OUT_INDEFINITE"
    if any(k in text for k in ("伤愈复出", "迎来复出", "重返赛场")):
        return "RETURNED_TO_PLAY"
    if any(k in text for k in ("每日观察", "赛前决定", "出战成疑")):
        return "DAY_TO_DAY"
    return "OUT_WEEKS"


def _normalize_injury_visibility_and_rights(raw: Mapping[str, Any]) -> Tuple[str, Optional[str], bool, List[str], bool]:
    """Fail-closed visibility, usage_rights_stage, and revocation metadata normalization."""
    raw_vis = str(raw.get("visibility") or "").strip().lower()
    rights = raw.get("rights") if isinstance(raw.get("rights"), Mapping) else {}
    vpol = raw.get("visibility_policy") if isinstance(raw.get("visibility_policy"), Mapping) else {}
    urs = str(raw.get("usage_rights_stage") or rights.get("usage_rights_stage") or "").strip().upper() or None
    ep_st = str(raw.get("epistemic_status") or "").strip().upper()
    sens = str(raw.get("sensitivity_domain") or "").strip().lower()
    rev_set = {
        str(ch).strip()
        for ch in (*(raw.get("revoked_channels") or ()), *(rights.get("revoked_channels") or ()))
        if isinstance(ch, str) and str(ch).strip()
    }
    row_pub_rev = bool(raw.get("public_rights_revoked") is True or rights.get("public_rights_revoked") is True)
    row_site_rev = bool(raw.get("public_site_revoked") is True or rights.get("public_site_revoked") is True)
    if row_site_rev:
        rev_set.add("public_site")
    if row_pub_rev:
        rev_set.update(("public_site", "mcp_public"))
    rev_chs = sorted(rev_set)
    pub_revoked = bool(row_pub_rev or "mcp_public" in rev_set)
    site_revoked = bool(row_site_rev or "public_site" in rev_set)

    explicit_denied = (
        raw.get("public_export_allowed") is False
        or rights.get("public_export_allowed") is False
        or vpol.get("public_export_allowed") is False
        or str(rights.get("classification") or "").strip().upper() in ("RESTRICTED", "REVOKED")
        or pub_revoked
        or site_revoked
        or (sens != "" and sens != "public")
        or (ep_st in _BLOCKED_PUBLIC_EPISTEMIC)
    )
    urs_denied_public = bool(urs and urs not in _PUBLIC_ALLOWED_URS)

    if raw_vis in ("", "public_safe") and not explicit_denied and not urs_denied_public:
        return ("public_safe", urs, True, rev_chs, False)
    if raw_vis == "club_media" and urs not in ("INTERNAL_MODEL_ALLOWED", "INTERNAL_ONLY"):
        return ("club_media", urs, False, rev_chs, pub_revoked)
    if raw_vis in ("", "public_safe") and (pub_revoked or site_revoked) and not urs_denied_public:
        # Preserve authorized club_media/scout access when only public channel was revoked
        return ("club_media", urs, False, rev_chs, pub_revoked)
    if raw_vis in ("", "public_safe") and urs == "METADATA_LINK_ONLY":
        return ("club_media", urs, False, rev_chs, pub_revoked)
    return ("internal_full", urs, False, rev_chs, pub_revoked)


def _normalize_single_injury_row(
    raw: Mapping[str, Any],
    *,
    default_source_table: str = "injury_availability_events",
) -> Optional[Dict[str, Any]]:
    if bool(raw.get("cba_kb_generated_briefing")) is True:
        return None
    if str(raw.get("source_kind") or "").strip().lower() == "generated_briefing":
        return None
    if str(raw.get("status") or "ACTIVE").strip().upper() in ("WITHDRAWN", "DELETED", "RETRACTED"):
        return None
    if raw.get("deleted") is True:
        return None

    eid = str(raw.get("event_id") or "").strip()
    if not eid:
        return None
    txt_raw = str(raw.get("summary_zh") or raw.get("summary") or raw.get("title") or "").strip()
    if "DERIVED_BRIEFING_DO_NOT_INGEST" in txt_raw:
        return None

    puid_raw = raw.get("person_uid")
    puid = str(puid_raw).strip() if puid_raw is not None and str(puid_raw).strip() else None
    oid_raw = raw.get("organization_id")
    if not oid_raw:
        oids = raw.get("organization_ids")
        if isinstance(oids, (list, tuple)) and oids:
            oid_raw = oids[0]
    oid = str(oid_raw).strip() if oid_raw is not None and str(oid_raw).strip() else None
    edate = parse_iso_ymd_strict(raw.get("event_date") or raw.get("occurred_date")) or ""
    dom = str(raw.get("event_domain") or "").strip().upper()

    code = str(raw.get("availability_code") or "").strip().upper()
    if not code or code == "DISCIPLINARY_SUSPENSION":
        code = _infer_code_from_official_text(dom or code, txt_raw)
    if code not in WIRE_V33_AVAILABILITY_CODES:
        return None

    src_tbl = str(raw.get("source_table") or default_source_table).strip()
    src_url = str(raw.get("source_url") or "").strip() or None
    is_official_tbl = (src_tbl == "official_events")

    raw_tier = str(raw.get("authority_tier") or "").strip().upper()
    if raw_tier and raw_tier not in WIRE_V33_AUTHORITY_TIERS:
        return None
    raw_basis = str(raw.get("epistemic_basis") or "").strip().upper()
    if raw_basis and raw_basis not in WIRE_V33_EPISTEMIC_BASES:
        return None

    if raw_tier == "A" and raw_basis in ("OFFICIAL_MEDICAL_NOTICE", "CLUB_OFFICIAL_ANNOUNCEMENT"):
        if raw_basis == "OFFICIAL_MEDICAL_NOTICE" and not _is_official_host(src_url):
            auth_tier = "B"
            basis = "TIER_AB_MEDIA_REPORT"
        elif not src_url or not src_url.lower().startswith("https://"):
            auth_tier = "B"
            basis = "TIER_AB_MEDIA_REPORT"
        else:
            auth_tier = "A"
            basis = raw_basis
    elif raw_basis in ("COACH_OR_PRESS_STATEMENT", "TIER_AB_MEDIA_REPORT"):
        basis = raw_basis
        auth_tier = "A" if (raw_tier == "A" and _is_official_host(src_url)) else "B"
    else:
        auth_tier = "B"
        basis = "TIER_AB_MEDIA_REPORT"

    vis, urs, pub_allowed, rev_chs, pub_revoked = _normalize_injury_visibility_and_rights(raw)
    if is_official_tbl and pub_allowed:
        _r_off = raw.get("rights") if isinstance(raw.get("rights"), Mapping) else {}
        if _r_off.get("public_export_allowed") is not True and raw.get("public_export_allowed") is not True:
            pub_allowed = False
            vis = "club_media" if vis == "club_media" else "internal_full"
    summary_zh = txt_raw[:160]
    out: Dict[str, Any] = {
        "event_id": eid,
        "person_uid": puid,
        "player_name": str(raw.get("player_name") or "").strip() or None,
        "organization_id": oid,
        "season": str(raw.get("season") or "").strip() or None,
        "event_date": edate,
        "availability_code": code,
        "epistemic_basis": basis,
        "authority_tier": auth_tier,
        "source_url": src_url,
        "raw_sha256": str(raw.get("raw_sha256") or "").strip().lower() or None,
        "summary_zh": summary_zh,
        "mutates_registration_status": False,
        "source_table": src_tbl,
        "visibility": vis,
        "public_export_allowed": pub_allowed,
    }
    if urs:
        out["usage_rights_stage"] = urs
    if rev_chs:
        out["revoked_channels"] = rev_chs
    if pub_revoked:
        out["public_rights_revoked"] = True
    if raw.get("public_site_revoked") is True or "public_site" in rev_chs:
        out["public_site_revoked"] = True
    return out


def _injury_op_matches(
    op: Mapping[str, Any],
    row: Mapping[str, Any],
    person_orgs_by_uid: Optional[Mapping[str, Set[str]]] = None,
) -> bool:
    op_dom = str(op.get("domain") or "").strip().lower()
    is_person_dom = op_dom in ("person", "persons")
    if not is_person_dom and op_dom not in _INJURY_CONTROL_DOMAINS:
        return False

    puid = str(row.get("person_uid") or "").strip()
    orgs: Set[str] = set()
    if row.get("organization_id"):
        orgs.add(str(row["organization_id"]).strip())
    for o in (row.get("organization_ids") or ()):
        if o and str(o).strip():
            orgs.add(str(o).strip())
    if person_orgs_by_uid and puid and puid in person_orgs_by_uid:
        orgs.update(person_orgs_by_uid[puid])
    orgs.discard("")

    op_oid = str(op.get("organization_id") or "").strip()
    op_rec = str(op.get("record_id") or "").strip()

    if is_person_dom:
        if not puid:
            return False
        rec_ok = (op_rec == puid) or (op_rec == "*" and bool(op_oid and op_oid in orgs))
        org_ok = (not op_oid) or (not orgs) or (op_oid in orgs)
        return rec_ok and org_ok

    eid = str(row.get("event_id") or "").strip()
    base_eid = eid.split(":", 1)[0] if ":" in eid else eid
    raw_sha = str(row.get("raw_sha256") or "").strip().lower()
    cand_ids = {
        x
        for x in (
            eid,
            base_eid,
            str(row.get("record_id") or "").strip(),
            str(row.get("source_id") or "").strip(),
        )
        if x
    }
    if op_rec in ("", "*"):
        return bool(op_oid and op_oid in orgs)
    id_hit = (op_rec in cand_ids) or (bool(raw_sha) and op_rec.lower() == raw_sha)
    if not id_hit:
        return False
    return (not op_oid) or (not orgs) or (op_oid in orgs)


def apply_controls_to_injury_events(
    events: Sequence[Mapping[str, Any]],
    *,
    revocations: Sequence[Mapping[str, Any]] = (),
    deletions: Sequence[Mapping[str, Any]] = (),
    person_orgs_by_uid: Optional[Mapping[str, Set[str]]] = None,
) -> List[Dict[str, Any]]:
    """Purge deleted events across ALL tiers and bind channel-scoped revocations fail-closed."""
    out: List[Dict[str, Any]] = []
    for raw in events or ():
        if not isinstance(raw, Mapping):
            continue
        if any(_injury_op_matches(op, raw, person_orgs_by_uid) for op in (deletions or ()) if isinstance(op, Mapping)):
            continue
        row = dict(raw)
        matched_chs = {
            str(ch).strip()
            for ch in (row.get("revoked_channels") or ())
            if isinstance(ch, str) and str(ch).strip()
        }
        hit_rev = False
        for op in revocations or ():
            if isinstance(op, Mapping) and _injury_op_matches(op, row, person_orgs_by_uid):
                hit_rev = True
                chs = op.get("channels")
                if isinstance(chs, (list, tuple)) and chs:
                    for ch in chs:
                        if isinstance(ch, str) and ch.strip():
                            matched_chs.add(ch.strip())
                else:
                    matched_chs.update(("public_site", "mcp_public"))
        if hit_rev or matched_chs:
            rev_sorted = sorted(matched_chs)
            row["revoked_channels"] = rev_sorted
            if "mcp_public" in matched_chs:
                row["public_rights_revoked"] = True
                row["public_export_allowed"] = False
            if "public_site" in matched_chs:
                row["public_site_revoked"] = True
                row["public_export_allowed"] = False
            if row.get("visibility") == "public_safe" and not row.get("public_export_allowed", True):
                row["visibility"] = "club_media"
        out.append(row)
    return out


def injury_event_visible_to_tier(
    row: Mapping[str, Any],
    tier: str = "public",
    *,
    surface: str = "mcp",
) -> bool:
    """Strict tier & surface gate for injury_availability_events (HTML, PPV, SQLite, MCP)."""
    if not isinstance(row, Mapping):
        return False
    if row.get("deleted") is True or str(row.get("status") or "").strip().upper() in ("WITHDRAWN", "DELETED", "RETRACTED"):
        return False
    code = str(row.get("availability_code") or "").strip().upper()
    if code and code not in WIRE_V33_AVAILABILITY_CODES:
        return False

    vis = str(row.get("visibility") or "public_safe").strip().lower()
    urs = str(row.get("usage_rights_stage") or "").strip().upper()
    rev_chs = {str(c).strip() for c in (row.get("revoked_channels") or ()) if str(c).strip()}
    pub_allowed = row.get("public_export_allowed") is not False
    pub_revoked = bool(row.get("public_rights_revoked") is True or "mcp_public" in rev_chs)
    site_revoked = bool(row.get("public_site_revoked") is True or "public_site" in rev_chs)

    if surface == "public_site":
        return bool(
            vis == "public_safe"
            and pub_allowed
            and not pub_revoked
            and not site_revoked
            and (not urs or urs in _PUBLIC_ALLOWED_URS)
        )

    eff_tier = str(tier or "public").strip().lower()
    if eff_tier == "public":
        return bool(
            vis == "public_safe"
            and pub_allowed
            and not pub_revoked
            and not site_revoked
            and (not urs or urs in _PUBLIC_ALLOWED_URS)
        )
    if eff_tier == "club_media":
        if "club_media" in rev_chs:
            return False
        if vis not in ("public_safe", "club_media"):
            return False
        if urs in ("INTERNAL_MODEL_ALLOWED", "INTERNAL_ONLY"):
            return False
        return True
    if eff_tier in ("club_scout", "owner"):
        return vis in ("public_safe", "club_media", "internal_full")
    return False


def project_injury_event_for_tier(row: Mapping[str, Any], tier: str = "public") -> Dict[str, Any]:
    """Return clean Wire v3.3.0 injury event dict, redacting summary on METADATA_LINK_ONLY for low tiers."""
    item = dict(row)
    item["mutates_registration_status"] = False
    eff_tier = str(tier or "public").strip().lower()
    urs = str(item.get("usage_rights_stage") or "").strip().upper()
    if eff_tier in ("public", "club_media") and urs == "METADATA_LINK_ONLY":
        item["summary_zh"] = ""
    return item


def fuse_injury_and_official_events(
    injury_rows: Sequence[Mapping[str, Any]] = (),
    official_event_rows: Sequence[Mapping[str, Any]] = (),
    *,
    revocations: Sequence[Mapping[str, Any]] = (),
    deletions: Sequence[Mapping[str, Any]] = (),
    person_orgs_by_uid: Optional[Mapping[str, Set[str]]] = None,
) -> List[Dict[str, Any]]:
    """Deterministically fuse injury_availability_events.jsonl & official_events.jsonl by event_id.

    Always reads ``row.get("person_uid")`` (never ``row["person_uid"]``) so unbound/orphan rows
    never raise ``KeyError``, and applies deletions & revocations fail-closed.
    """
    by_id: Dict[str, Dict[str, Any]] = {}

    for raw in injury_rows or ():
        if not isinstance(raw, Mapping):
            continue
        norm = _normalize_single_injury_row(raw, default_source_table="injury_availability_events")
        if norm is not None:
            by_id[norm["event_id"]] = norm

    for raw_off in official_event_rows or ():
        if not isinstance(raw_off, Mapping):
            continue
        if str(raw_off.get("status") or "ACTIVE").strip().upper() in ("WITHDRAWN", "DELETED", "RETRACTED"):
            continue
        dom = str(raw_off.get("event_domain") or "").strip().upper()
        if dom not in _FUSIBLE_OFFICIAL_DOMAINS:
            continue
        base_eid = str(raw_off.get("event_id") or "").strip()
        if not base_eid:
            continue
        p_uids_raw = raw_off.get("person_uids")
        p_uids = [
            str(u).strip()
            for u in (p_uids_raw if isinstance(p_uids_raw, (list, tuple)) else ())
            if u is not None and str(u).strip()
        ]
        if not p_uids:
            single_u = str(raw_off.get("person_uid") or "").strip()
            if single_u:
                p_uids = [single_u]

        candidates: List[Tuple[str, Optional[str]]] = (
            [(base_eid, p_uids[0])]
            if len(p_uids) == 1
            else ([(f"{base_eid}:{u}", u) for u in p_uids] if len(p_uids) > 1 else [(base_eid, None)])
        )
        for cand_eid, cand_uid in candidates:
            synthetic = dict(raw_off)
            synthetic["event_id"] = cand_eid
            if cand_uid is not None:
                synthetic["person_uid"] = cand_uid
            norm_off = _normalize_single_injury_row(synthetic, default_source_table="official_events")
            if norm_off is None:
                continue
            if cand_eid in by_id:
                existing = by_id[cand_eid]
                for fill_k in ("person_uid", "organization_id", "source_url", "raw_sha256", "season", "event_date"):
                    if not existing.get(fill_k) and norm_off.get(fill_k):
                        existing[fill_k] = norm_off[fill_k]
                # Propagate stricter visibility if either copy was restricted
                if norm_off.get("public_export_allowed") is False:
                    existing["public_export_allowed"] = False
                    if existing.get("visibility") == "public_safe":
                        existing["visibility"] = norm_off.get("visibility", "internal_full")
            else:
                by_id[cand_eid] = norm_off

    fused = apply_controls_to_injury_events(
        list(by_id.values()),
        revocations=revocations,
        deletions=deletions,
        person_orgs_by_uid=person_orgs_by_uid,
    )
    fused.sort(key=lambda r: str(r.get("event_id") or ""))
    fused.sort(key=lambda r: str(r.get("event_date") or ""), reverse=True)
    return fused


def _row_positive_minutes(row: Mapping[str, Any]) -> bool:
    metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
    for k in ("minutes_played", "minutes", "min"):
        raw = metrics.get(k) if k in metrics and metrics.get(k) is not None else row.get(k)
        if raw is None or isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            return math.isfinite(float(raw)) and float(raw) > 0.0
        if isinstance(raw, str):
            s = raw.strip()
            if not s:
                continue
            if ":" in s:
                parts = s.split(":", 1)
                try:
                    return (float(parts[0]) * 60.0 + float(parts[1])) > 0.0
                except ValueError:
                    continue
            try:
                val = float(s)
                return math.isfinite(val) and val > 0.0
            except ValueError:
                continue
    return False


def annotate_injury_events_with_appearances(
    events: Sequence[Mapping[str, Any]],
    played_game_rows: Sequence[Mapping[str, Any]] = (),
    *,
    as_of_ymd: Optional[str] = None,
    as_of_game: Optional[Tuple[str, str]] = None,
    match_results: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str], Optional[str]]:
    """Apply SUPERSEDED_BY_APPEARANCE clearance strictly over FINAL games within as_of / as_of_game."""
    eff_ymd = parse_iso_ymd_strict(as_of_ymd) or (
        parse_iso_ymd_strict(as_of_game[0]) if as_of_game is not None else None
    )
    ref_game_tuple: Optional[Tuple[str, str]] = None
    if as_of_game is not None:
        rd = parse_iso_ymd_strict(as_of_game[0])
        rg = str(as_of_game[1] or "").strip()
        if rd and rg:
            ref_game_tuple = (rd, rg)

    causal_events: List[Dict[str, Any]] = []
    for raw in events or ():
        if not isinstance(raw, Mapping):
            continue
        ev = dict(raw)
        ev["mutates_registration_status"] = False
        code_chk = str(ev.get("availability_code") or "").strip().upper()
        if code_chk not in WIRE_V33_AVAILABILITY_CODES:
            continue
        edate = parse_iso_ymd_strict(ev.get("event_date")) or ""
        if eff_ymd and edate and edate > eff_ymd:
            continue
        causal_events.append(ev)

    if not causal_events:
        return ([], None, None)

    final_match_dates: Dict[str, str] = {}
    for mr in match_results or ():
        if not isinstance(mr, Mapping):
            continue
        mgid = str(mr.get("game_id") or "").strip()
        if mgid and str(mr.get("status") or "").strip().upper() == "FINAL":
            final_match_dates[mgid] = parse_iso_ymd_strict(mr.get("game_date")) or ""

    pos_game_dates: List[str] = []
    for gl in played_game_rows or ():
        if not isinstance(gl, Mapping):
            continue
        if gl.get("did_not_play") is True or str(gl.get("dnp_reason") or "").strip():
            continue
        row_st = str(gl.get("status") or gl.get("game_status") or "").strip().upper()
        if row_st and row_st != "FINAL":
            continue
        gid = str(gl.get("game_id") or "").strip()
        if not gid or gid not in final_match_dates:
            continue
        gd = final_match_dates[gid] or parse_iso_ymd_strict(gl.get("_eff_date") or gl.get("game_date"))
        if not gd:
            continue
        if eff_ymd and gd > eff_ymd:
            continue
        if ref_game_tuple is not None and (gd, gid) > ref_game_tuple:
            continue
        if _row_positive_minutes(gl):
            pos_game_dates.append(gd)

    rtp_dates = [
        ed
        for ev in causal_events
        if str(ev.get("availability_code") or "").strip().upper() == "RETURNED_TO_PLAY"
        and (ed := parse_iso_ymd_strict(ev.get("event_date"))) is not None
    ]

    annotated: List[Dict[str, Any]] = []
    for ev in causal_events:
        out_ev = dict(ev)
        code = str(out_ev.get("availability_code") or "").strip().upper()
        edate = parse_iso_ymd_strict(out_ev.get("event_date")) or ""
        has_later_game = bool(edate and any(gd > edate for gd in pos_game_dates))
        has_rtp = (code == "RETURNED_TO_PLAY") or bool(edate and any(rd >= edate for rd in rtp_dates))
        if has_rtp or has_later_game:
            out_ev["resolution_status"] = "SUPERSEDED_BY_APPEARANCE"
            out_ev["status"] = "SUPERSEDED_BY_APPEARANCE"
        else:
            out_ev["resolution_status"] = "ACTIVE"
            out_ev["status"] = "ACTIVE"
        annotated.append(out_ev)

    annotated.sort(key=lambda r: str(r.get("event_id") or ""))
    annotated.sort(key=lambda r: str(r.get("event_date") or ""), reverse=True)

    chron = sorted(
        annotated,
        key=lambda r: (
            str(r.get("event_date") or ""),
            1 if str(r.get("availability_code") or "").strip().upper() == "RETURNED_TO_PLAY" else 0,
            str(r.get("event_id") or ""),
        ),
    )
    latest = chron[-1]
    if latest.get("resolution_status") == "SUPERSEDED_BY_APPEARANCE" or str(latest.get("availability_code") or "").upper() == "RETURNED_TO_PLAY":
        return (annotated, None, None)
    return (
        annotated,
        str(latest.get("availability_code") or "").strip() or None,
        str(latest.get("epistemic_basis") or "").strip() or None,
    )


def _merge_tenure_intervals(
    raw_intervals: Sequence[Tuple[Optional[str], Optional[str]]],
) -> List[Tuple[Optional[str], Optional[str]]]:
    valid: List[Tuple[Optional[str], Optional[str]]] = []
    for s, e in raw_intervals:
        if s and e and e < s:
            continue
        valid.append((s, e))
    if not valid:
        return []
    valid.sort(key=lambda iv: (iv[0] or "0000-00-00", iv[1] or "9999-99-99"))
    merged: List[Tuple[Optional[str], Optional[str]]] = [valid[0]]
    for cur_s, cur_e in valid[1:]:
        prev_s, prev_e = merged[-1]
        if prev_e is None:
            continue
        if cur_s is None or cur_s <= prev_e:
            new_e = None if cur_e is None else max(prev_e, cur_e)
            merged[-1] = (prev_s, new_e)
        else:
            merged.append((cur_s, cur_e))
    return merged


def _is_leave_rce(etype: str, summary_zh: str) -> bool:
    if any(tok in etype for tok in _LEAVE_EVENT_SUBSTRINGS):
        return True
    if etype in ("", "MID_SEASON_ROSTER_CHANGE", "ROSTER_CHANGE") and any(z in summary_zh for z in _LEAVE_ZH_TOKENS):
        return True
    return False


def _is_join_rce(etype: str, summary_zh: str) -> bool:
    if _is_leave_rce(etype, summary_zh):
        return False
    if not etype or etype in _JOIN_EVENT_TOKENS:
        return True
    return any(tok in etype for tok in ("SIGN", "JOIN", "TRANSFER", "REGISTER", "ACTIVATE", "LOAN_IN", "RETURN"))


def resolve_player_club_and_tenure_intervals(
    dataset: Any,
    person_uid: str,
    *,
    season: Optional[str] = None,
    explicit_club_id: Optional[str] = None,
    as_of_ymd: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], List[Tuple[Optional[str], Optional[str]]]]:
    """Determine (club_id, first_join_date, active_tenure_intervals) respecting multi-stint tenures."""
    uid = str(person_uid or "").strip()
    season_s = str(season or "").strip()
    cutoff_d = parse_iso_ymd_strict(as_of_ymd)
    p = (getattr(dataset, "by_person_uid", {}) or {}).get(uid) or {}
    club_id = str(explicit_club_id or "").strip() or None

    person_tenures = list(p.get("role_tenures") or ()) if isinstance(p, Mapping) else []
    if not club_id and isinstance(p, Mapping):
        if season_s:
            for t in reversed(person_tenures):
                if not isinstance(t, Mapping) or not t.get("organization_id"):
                    continue
                t_sea = str(t.get("season") or "").strip()
                t_s0 = str(t.get("season_start") or t_sea).strip()
                t_s1 = str(t.get("season_end") or t_sea or t_s0).strip()
                if t_sea == season_s or (t_s0 and t_s1 and t_s0 <= season_s <= t_s1):
                    ts_ymd = parse_iso_ymd_strict(t.get("start_date") or t.get("effective_from") or t.get("effective_at"))
                    if cutoff_d and ts_ymd and ts_ymd > cutoff_d:
                        continue
                    club_id = str(t.get("organization_id")).strip()
                    break
        if not club_id:
            club_id = str(p.get("primary_organization_id") or p.get("organization_id") or "").strip() or None

    # 1) Replay roster_change_events chronologically for multi-stint join/leave transitions
    rce_for_uid: List[Tuple[str, int, Mapping[str, Any]]] = []
    for idx_r, rce in enumerate(getattr(dataset, "roster_change_events", ()) or ()):
        if not isinstance(rce, Mapping) or str(rce.get("person_uid") or "").strip() != uid:
            continue
        if season_s and rce.get("season") and str(rce.get("season")).strip() != season_s:
            continue
        ev_d = parse_iso_ymd_strict(rce.get("effective_date") or rce.get("event_date"))
        if not ev_d:
            continue
        if cutoff_d and ev_d > cutoff_d:
            continue
        rce_for_uid.append((ev_d, idx_r, rce))
    rce_for_uid.sort(key=lambda item: (item[0], str(item[2].get("event_id") or ""), item[1]))

    rce_intervals: List[Tuple[Optional[str], Optional[str]]] = []
    has_open = False
    open_start: Optional[str] = None
    saw_leave_for_club = False
    for ev_d, _, rce in rce_for_uid:
        r_oid = str(rce.get("organization_id") or "").strip()
        etype = str(rce.get("event_type") or "").strip().upper()
        summ = str(rce.get("summary_zh") or rce.get("summary") or "").strip()
        is_target_org = (not club_id) or (not r_oid) or (r_oid == club_id)
        if is_target_org and _is_join_rce(etype, summ):
            if not has_open:
                has_open = True
                open_start = ev_d
        elif (is_target_org and _is_leave_rce(etype, summ)) or (
            club_id and r_oid and r_oid != club_id and _is_join_rce(etype, summ)
        ):
            saw_leave_for_club = True
            end_d = _prev_day_ymd(ev_d)
            if has_open:
                if open_start is None or end_d >= open_start:
                    rce_intervals.append((open_start, end_d))
                has_open = False
                open_start = None
            elif not rce_intervals:
                rce_intervals.append((None, end_d))
    if has_open:
        rce_intervals.append((open_start, None))

    # 2) Explicit [start_date, end_date] intervals on person.role_tenures (including coalesced tenure_stints)
    tenure_explicit: List[Tuple[Optional[str], Optional[str]]] = []
    has_bounded_tenure = False
    for t in person_tenures:
        if not isinstance(t, Mapping):
            continue
        if club_id and t.get("organization_id") and str(t.get("organization_id")).strip() != club_id:
            continue
        t_sea = str(t.get("season") or "").strip()
        t_s0 = str(t.get("season_start") or t_sea).strip()
        t_s1 = str(t.get("season_end") or t_sea or t_s0).strip()
        if season_s and t_sea and t_sea != season_s and not (t_s0 and t_s1 and t_s0 <= season_s <= t_s1):
            continue
        stints_raw = t.get("tenure_stints")
        if isinstance(stints_raw, (list, tuple)) and stints_raw:
            for st in stints_raw:
                if not isinstance(st, Mapping):
                    continue
                if season_s and st.get("season") and str(st.get("season")).strip() != season_s:
                    continue
                sts = parse_iso_ymd_strict(st.get("start_date"))
                ste = parse_iso_ymd_strict(st.get("end_date"))
                if cutoff_d and sts and sts > cutoff_d:
                    continue
                if sts or ste:
                    if ste is not None:
                        has_bounded_tenure = True
                    tenure_explicit.append((sts, ste))
            continue
        ts = parse_iso_ymd_strict(t.get("start_date") or t.get("effective_from") or t.get("effective_at") or t.get("join_date"))
        te = parse_iso_ymd_strict(t.get("end_date") or t.get("effective_to") or t.get("leave_date") or t.get("terminated_at"))
        if cutoff_d and ts and ts > cutoff_d:
            continue
        if ts or te:
            if te is not None:
                has_bounded_tenure = True
            tenure_explicit.append((ts, te))

    if len(tenure_explicit) >= 2:
        intervals = _merge_tenure_intervals(tenure_explicit)
    elif rce_intervals and (len(rce_intervals) >= 2 or saw_leave_for_club):
        intervals = _merge_tenure_intervals(rce_intervals)
    elif has_bounded_tenure:
        intervals = _merge_tenure_intervals(tenure_explicit)
    elif rce_intervals or tenure_explicit:
        all_starts = [s for s, _ in [*rce_intervals, *tenure_explicit] if s]
        first_s = min(all_starts) if all_starts else None
        intervals = [(first_s, None)] if first_s else []
    else:
        fallback_joins: List[str] = []
        for coll in (getattr(dataset, "master_rows", ()) or (), getattr(dataset, "roster_ledger", ()) or ()):
            for row in coll:
                if not isinstance(row, Mapping) or str(row.get("person_uid") or "").strip() != uid:
                    continue
                if club_id and row.get("organization_id") and str(row.get("organization_id")).strip() != club_id:
                    continue
                if season_s and row.get("season") and str(row.get("season")).strip() != season_s:
                    continue
                rd = parse_iso_ymd_strict(row.get("join_date") or row.get("effective_at"))
                if rd and (not cutoff_d or rd <= cutoff_d):
                    fallback_joins.append(rd)
        first_fb = min(fallback_joins) if fallback_joins else None
        intervals = [(first_fb, None)] if first_fb else []

    starts_only = [s for s, _ in intervals if s is not None]
    first_join_date = min(starts_only) if (intervals and len(starts_only) == len(intervals)) else None
    return (club_id, first_join_date, intervals)


def resolve_player_club_and_join_date(
    dataset: Any,
    person_uid: str,
    *,
    season: Optional[str] = None,
    explicit_club_id: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Backward-compatible wrapper returning (club_id, first_join_date)."""
    club_id, join_date, _ = resolve_player_club_and_tenure_intervals(
        dataset,
        person_uid,
        season=season,
        explicit_club_id=explicit_club_id,
    )
    return (club_id, join_date)


def build_availability_claims_whitelist_entries(
    person_uid: str,
    entity_name: Optional[str],
    availability_status: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    """Register non-null objective integer availability metrics in claims_whitelist (preserving 0)."""
    entries: List[Dict[str, Any]] = []
    if not isinstance(availability_status, Mapping):
        return entries
    disp = str(entity_name or person_uid).strip()
    for metric in AVAILABILITY_CLAIM_METRICS:
        val = availability_status.get(metric)
        if val is not None and not isinstance(val, bool) and isinstance(val, int):
            entries.append(
                {
                    "claim_id": f"{person_uid}:{metric}",
                    "entity_id": person_uid,
                    "entity": disp,
                    "metric": metric,
                    "value": val,
                    "source_kind": "OFFICIAL_AVAILABILITY_AUDIT",
                }
            )
    return entries


# ---------------------------------------------------------------------------
# Pre-split helpers from analytics_and_packs.py (orthogonal pack & assertions)
# ---------------------------------------------------------------------------
def _safe_nonneg_int(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None:
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return 0


def _extract_doc_text(doc: Mapping[str, Any]) -> str:
    for k in ("short_excerpt", "excerpt", "summary", "text", "content"):
        v = doc.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    paras = doc.get("paragraphs")
    if isinstance(paras, (list, tuple)):
        joined = " ".join(p.strip() for p in paras if isinstance(p, str) and p.strip())
        if joined:
            return joined
    return ""


def build_orthogonal_pack_for_dataset(
    dataset: Any,
    *,
    person_uid: Optional[str],
    organization_id: Optional[str],
    tier: str,
) -> List[Dict[str, Any]]:
    """Collapse evidence across content_envelopes, evidence_docs, and runtime_sqlite by origin_source_key."""
    allow_internal = tier_allows_internal(tier)
    grouped: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    lookup = build_team_org_resolver(dataset.organizations)
    person_name_cf = dataset._person_display_name(person_uid).casefold() if person_uid else ""

    docs_source: List[Mapping[str, Any]] = []
    seen_sids: Set[str] = set()
    for src_seq in (getattr(dataset, "content_envelopes", ()) or (), dataset.evidence_docs or ()):
        for d in src_seq:
            if not isinstance(d, Mapping):
                continue
            sid = str(d.get("source_id") or d.get("envelope_id") or d.get("chunk_id") or "").strip()
            if sid and sid in seen_sids:
                continue
            docs_source.append(d)
            if sid:
                seen_sids.add(sid)

    sq_path = getattr(dataset, "_runtime_sqlite_path", None)
    if sq_path is not None and Path(sq_path).is_file():
        from ..runtime_sqlite import load_evidence_meta_ro

        for sq_doc in load_evidence_meta_ro(
            Path(sq_path),
            expected_sha256=getattr(dataset, "_runtime_sqlite_sha256", None),
            allow_internal=allow_internal,
        ):
            sid = str(sq_doc.get("source_id") or sq_doc.get("envelope_id") or sq_doc.get("chunk_id") or "").strip()
            if not sid or sid not in seen_sids:
                docs_source.append(sq_doc)
                if sid:
                    seen_sids.add(sid)

    for doc in docs_source:
        if not isinstance(doc, Mapping):
            continue
        vis = str(doc.get("visibility") or "public_safe").strip().lower()
        urs = str(doc.get("usage_rights_stage") or "").strip().upper()
        if not allow_internal:
            if tier == "public":
                rev_chs_doc = {str(c).strip() for c in (doc.get("revoked_channels") or ()) if str(c).strip()}
                rights_doc = doc.get("rights") if isinstance(doc.get("rights"), Mapping) else {}
                rev_chs_doc.update(str(c).strip() for c in (rights_doc.get("revoked_channels") or ()) if str(c).strip())
                if (
                    doc.get("public_rights_revoked") is True
                    or doc.get("public_site_revoked") is True
                    or rights_doc.get("public_rights_revoked") is True
                    or rights_doc.get("public_site_revoked") is True
                    or "mcp_public" in rev_chs_doc
                    or "public_site" in rev_chs_doc
                    or urs in ("INTERNAL_MODEL_ALLOWED", "INTERNAL_ONLY")
                    or ((doc.get("public_export_allowed") is False or rights_doc.get("public_export_allowed") is False) and urs not in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED", "METADATA_LINK_ONLY"))
                    or (vis != "public_safe" and urs not in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED", "METADATA_LINK_ONLY"))
                ):
                    continue
            if not _doc_allowed_for_low_tier(doc):
                continue
            if vis == "internal_full" and urs not in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED", "METADATA_LINK_ONLY"):
                continue
            if not tier_can_access_doc(doc, tier) and urs not in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED", "METADATA_LINK_ONLY"):
                continue

        doc_uids = {str(u).strip() for u in (doc.get("person_uids") or ()) if u}
        mentioned_p = {str(m).strip().casefold() for m in (doc.get("mentioned_persons") or ()) if m}
        doc_orgs = {str(o).strip() for o in (doc.get("organization_ids") or ()) if o}
        doc_orgs.update(str(o).strip() for o in (doc.get("club_ids") or ()) if o)
        for mc in (doc.get("mentioned_clubs") or ()):
            resolved_mc = resolve_team_org_id(mc, resolver=lookup)
            if resolved_mc:
                doc_orgs.add(resolved_mc)
            elif isinstance(mc, str) and mc.strip():
                doc_orgs.add(mc.strip())

        p_hit = bool(person_uid and (person_uid in doc_uids or (person_name_cf and person_name_cf in mentioned_p)))
        o_hit = bool(organization_id and organization_id in doc_orgs)
        if person_uid and not p_hit and not o_hit:
            continue
        if not person_uid and organization_id and not o_hit:
            continue

        sid_val = str(doc.get("source_id") or doc.get("envelope_id") or doc.get("chunk_id") or "").strip()
        origin_key = str(doc.get("origin_source_key") or sid_val).strip()
        if not origin_key:
            continue

        grade, badge, ep_status = classify_evidence_grade_and_badge(doc)
        url = str(doc.get("source_url") or doc.get("canonical_url") or doc.get("url") or "").strip()
        raw_text = _extract_doc_text(doc)
        if not allow_internal:
            if urs == "METADATA_LINK_ONLY":
                excerpt: Optional[str] = None
            elif urs in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED") or not urs:
                from ..content_envelope import truncate_public_excerpt

                excerpt = truncate_public_excerpt(raw_text) if raw_text else None
            else:
                continue
        else:
            excerpt = raw_text[:240] if raw_text else None

        init_count = _safe_nonneg_int(doc.get("corroborating_repost_count"))
        raw_reposts = [str(u).strip() for u in (doc.get("repost_urls") or ()) if isinstance(u, str) and str(u).strip()]
        auth_tier = str(doc.get("authority_tier") or "").strip() or None

        if origin_key not in grouped:
            order.append(origin_key)
            repost_urls: List[str] = [ru for ru in raw_reposts if ru != url]
            repost_urls = list(dict.fromkeys(repost_urls))
            grouped[origin_key] = {
                "origin_source_key": origin_key,
                "evidence_id": sid_val or origin_key,
                "source_id": sid_val or origin_key,
                "authority_tier": auth_tier,
                "title": str(doc.get("title") or ""),
                "source_url": url or None,
                "evidence_grade": grade,
                "source_badge": badge,
                "epistemic_status": ep_status,
                "usage_rights_stage": urs or ("INTERNAL_MODEL_ALLOWED" if vis == "internal_full" else "PUBLIC_QUOTE_ALLOWED"),
                "short_excerpt": excerpt,
                "summary": excerpt or "",
                "published_at": doc.get("published_at"),
                "corroborating_repost_count": max(init_count, len(repost_urls)),
                "repost_urls": repost_urls,
            }
        else:
            entry = grouped[origin_key]
            if url and url != entry.get("source_url") and url not in entry["repost_urls"]:
                entry["repost_urls"].append(url)
            for ru in raw_reposts:
                if ru != entry.get("source_url") and ru not in entry["repost_urls"]:
                    entry["repost_urls"].append(ru)
            entry["corroborating_repost_count"] = max(
                int(entry.get("corroborating_repost_count") or 0),
                init_count,
                len(entry["repost_urls"]),
            )
    return [grouped[k] for k in order]
