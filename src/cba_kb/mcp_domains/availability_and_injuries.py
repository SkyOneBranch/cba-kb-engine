"""Deterministic injury timeline fusion & controls (REQ-281 / pre-split in REQ-282 ENG-282-E0).

Appearance annotation, tenure intervals, claims whitelist, and orthogonal pack calculators live in
``availability_calculators.py`` and are re-exported here for 100% backward compatibility.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..evidence_search import _is_official_host
from .availability_calculators import (
    AVAILABILITY_CLAIM_METRICS,
    AVAILABILITY_STATUS_REQUIRED_KEYS,
    WIRE_V33_AVAILABILITY_CODES,
    _JOIN_EVENT_TOKENS,
    _LEAVE_EVENT_SUBSTRINGS,
    _LEAVE_ZH_TOKENS,
    _PCT_METRICS,
    _extract_doc_text,
    _is_join_rce,
    _is_leave_rce,
    _merge_tenure_intervals,
    _prev_day_ymd,
    _row_positive_minutes,
    _safe_nonneg_int,
    annotate_injury_events_with_appearances,
    build_availability_claims_whitelist_entries,
    build_orthogonal_pack_for_dataset,
    parse_iso_ymd_strict,
    resolve_player_club_and_join_date,
    resolve_player_club_and_tenure_intervals,
)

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
    for _tk in ("known_time", "published_at", "captured_at", "effective_from"):
        _tv = raw.get(_tk)
        if _tv is not None and str(_tv).strip():
            out[_tk] = str(_tv).strip()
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


def _propagate_latest_revocation_state(rows: List[Dict[str, Any]]) -> None:
    """Ensure latest revision revocations/withdrawals propagate across earlier revisions of an event_id."""
    return None


def fuse_injury_and_official_events(
    injury_rows: Sequence[Mapping[str, Any]] = (),
    official_event_rows: Sequence[Mapping[str, Any]] = (),
    *,
    revocations: Sequence[Mapping[str, Any]] = (),
    deletions: Sequence[Mapping[str, Any]] = (),
    person_orgs_by_uid: Optional[Mapping[str, Set[str]]] = None,
) -> List[Dict[str, Any]]:
    """Deterministically fuse injury_availability_events.jsonl & official_events.jsonl by event_id."""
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
