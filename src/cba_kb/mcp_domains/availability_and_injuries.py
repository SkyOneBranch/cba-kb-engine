"""Deterministic availability status, injury timeline fusion, orthogonal pack & assertion grading (REQ-281).

Pre-split from ``analytics_and_packs.py`` to enforce ``mcp_domains/*.py <= 1,200`` lines while
implementing ``ENG-281-E1`` & ``ENG-281-E2`` homologously across refresh, SQLite, and pure-memory MCP.
"""
from __future__ import annotations

from datetime import date as _dt_date
import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..evidence_search import classify_evidence_grade_and_badge, tier_can_access_doc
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

_FUSIBLE_OFFICIAL_DOMAINS = frozenset({"OFFICIAL_INJURY_REPORT", "DISCIPLINARY_SUSPENSION"})
_JOIN_EVENT_TOKENS = frozenset({
    "MID_SEASON_SIGNING",
    "SIGNING",
    "TRANSFER_IN",
    "JOIN",
    "NEW_REGISTRATION",
    "MID_SEASON_ROSTER_CHANGE",
    "REGISTRATION",
})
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


def _infer_code_from_official_text(domain: str, text: str) -> str:
    if domain == "DISCIPLINARY_SUSPENSION":
        return "DISCIPLINARY_SUSPENSION"
    if "赛季报销" in text:
        return "SEASON_ENDING_OUT"
    if any(k in text for k in ("无限期", "归期未定", "手术")):
        return "OUT_INDEFINITE"
    if any(k in text for k in ("伤愈复出", "迎来复出", "重返赛场")):
        return "RETURNED_TO_PLAY"
    if any(k in text for k in ("每日观察", "赛前决定", "出战成疑")):
        return "DAY_TO_DAY"
    return "OUT_WEEKS"


def _normalize_single_injury_row(raw: Mapping[str, Any], *, default_source_table: str = "injury_availability_events") -> Optional[Dict[str, Any]]:
    eid = str(raw.get("event_id") or "").strip()
    if not eid:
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
    code = str(raw.get("availability_code") or "").strip().upper()
    if not code:
        dom = str(raw.get("event_domain") or "").strip().upper()
        txt = str(raw.get("summary_zh") or raw.get("summary") or raw.get("title") or "")
        code = _infer_code_from_official_text(dom, txt)
    basis = str(raw.get("epistemic_basis") or "").strip().upper()
    if not basis:
        basis = "OFFICIAL_MEDICAL_NOTICE"
    auth_tier = str(raw.get("authority_tier") or "A").strip().upper() or "A"
    summary_zh = str(raw.get("summary_zh") or raw.get("summary") or raw.get("title") or "").strip()[:160]
    src_tbl = str(raw.get("source_table") or default_source_table).strip()
    return {
        "event_id": eid,
        "person_uid": puid,
        "player_name": str(raw.get("player_name") or "").strip() or None,
        "organization_id": oid,
        "season": str(raw.get("season") or "").strip() or None,
        "event_date": edate,
        "availability_code": code,
        "epistemic_basis": basis,
        "authority_tier": auth_tier,
        "source_url": str(raw.get("source_url") or "").strip() or None,
        "raw_sha256": str(raw.get("raw_sha256") or "").strip().lower() or None,
        "summary_zh": summary_zh,
        "mutates_registration_status": False,
        "source_table": src_tbl,
    }


def fuse_injury_and_official_events(
    injury_rows: Sequence[Mapping[str, Any]] = (),
    official_event_rows: Sequence[Mapping[str, Any]] = (),
) -> List[Dict[str, Any]]:
    """Deterministically fuse injury_availability_events.jsonl & official_events.jsonl by event_id.

    Always reads ``row.get("person_uid")`` (never ``row["person_uid"]``) so unbound/orphan rows
    never raise ``KeyError``.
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
        if str(raw_off.get("status") or "ACTIVE").strip().upper() == "WITHDRAWN":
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
            else:
                by_id[cand_eid] = norm_off

    fused = list(by_id.values())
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
            return float(raw) > 0.0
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
                return float(s) > 0.0
            except ValueError:
                continue
    return False


def annotate_injury_events_with_appearances(
    events: Sequence[Mapping[str, Any]],
    played_game_rows: Sequence[Mapping[str, Any]] = (),
    *,
    as_of_ymd: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str], Optional[str]]:
    """Apply SUPERSEDED_BY_APPEARANCE clearance and derive (active_injury_status, active_injury_epistemic_basis)."""
    causal_events: List[Dict[str, Any]] = []
    for raw in events or ():
        if not isinstance(raw, Mapping):
            continue
        ev = dict(raw)
        ev["mutates_registration_status"] = False
        edate = parse_iso_ymd_strict(ev.get("event_date")) or ""
        if as_of_ymd and edate and edate > as_of_ymd:
            continue
        causal_events.append(ev)

    if not causal_events:
        return ([], None, None)

    pos_game_dates: List[str] = []
    for gl in played_game_rows or ():
        if not isinstance(gl, Mapping):
            continue
        if gl.get("did_not_play") is True or str(gl.get("dnp_reason") or "").strip():
            continue
        st = str(gl.get("status") or gl.get("game_status") or "FINAL").strip().upper()
        if st and st != "FINAL":
            continue
        gd = parse_iso_ymd_strict(gl.get("_eff_date") or gl.get("game_date"))
        if not gd:
            continue
        if as_of_ymd and gd > as_of_ymd:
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

    # Latest chronological event determines current active injury status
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


def resolve_player_club_and_join_date(
    dataset: Any,
    person_uid: str,
    *,
    season: Optional[str] = None,
    explicit_club_id: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Determine (club_id, join_date_ymd) for a player in target season, respecting mid-season signings."""
    uid = str(person_uid or "").strip()
    season_s = str(season or "").strip()
    p = (getattr(dataset, "by_person_uid", {}) or {}).get(uid) or {}
    club_id = str(explicit_club_id or "").strip() or None
    if not club_id and isinstance(p, Mapping):
        if season_s:
            for t in reversed(list(p.get("role_tenures") or ())):
                if isinstance(t, Mapping) and str(t.get("season") or "").strip() == season_s and t.get("organization_id"):
                    club_id = str(t.get("organization_id")).strip()
                    break
        if not club_id:
            club_id = str(p.get("primary_organization_id") or p.get("organization_id") or "").strip() or None

    join_candidates: List[str] = []
    for rce in (getattr(dataset, "roster_change_events", ()) or ()):
        if not isinstance(rce, Mapping) or str(rce.get("person_uid") or "").strip() != uid:
            continue
        if club_id and rce.get("organization_id") and str(rce.get("organization_id")).strip() != club_id:
            continue
        if season_s and rce.get("season") and str(rce.get("season")).strip() != season_s:
            continue
        etype = str(rce.get("event_type") or "").strip().upper()
        if not etype or etype in _JOIN_EVENT_TOKENS or "SIGN" in etype or "JOIN" in etype or "TRANSFER" in etype:
            jd = parse_iso_ymd_strict(rce.get("effective_date") or rce.get("event_date"))
            if jd:
                join_candidates.append(jd)

    if isinstance(p, Mapping):
        for t in p.get("role_tenures") or ():
            if not isinstance(t, Mapping):
                continue
            if club_id and t.get("organization_id") and str(t.get("organization_id")).strip() != club_id:
                continue
            if season_s and t.get("season") and str(t.get("season")).strip() != season_s:
                continue
            td = parse_iso_ymd_strict(t.get("start_date") or t.get("effective_from") or t.get("effective_at"))
            if td:
                join_candidates.append(td)

    if not join_candidates:
        for coll in (getattr(dataset, "master_rows", ()) or (), getattr(dataset, "roster_ledger", ()) or ()):
            for row in coll:
                if not isinstance(row, Mapping) or str(row.get("person_uid") or "").strip() != uid:
                    continue
                if club_id and row.get("organization_id") and str(row.get("organization_id")).strip() != club_id:
                    continue
                if season_s and row.get("season") and str(row.get("season")).strip() != season_s:
                    continue
                rd = parse_iso_ymd_strict(row.get("join_date") or row.get("effective_at"))
                if rd:
                    join_candidates.append(rd)

    join_date = min(join_candidates) if join_candidates else None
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


def _compare_op(observed: float, operator: str, target: float) -> Optional[bool]:
    op = str(operator or "").strip()
    if op == ">=":
        return observed >= target
    if op == ">":
        return observed > target
    if op == "<=":
        return observed <= target
    if op == "<":
        return observed < target
    if op in ("==", "="):
        return abs(observed - target) < 1e-6
    if op == "!=":
        return abs(observed - target) >= 1e-6
    return None


def _parse_target_number(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str) and raw.strip():
        try:
            val = float(raw.strip())
            return val if math.isfinite(val) else None
        except ValueError:
            return None
    return None


def resolve_assertions_for_dataset(dataset: Any, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
    """Deterministic post-baseline FINAL assertion grading (CONFIRMED / REFUTED / PENDING_GAMES / INCONCLUSIVE)."""
    from ..game_analytics import _metric_of, _parse_iso_ymd

    assertions = args.get("assertions")
    if not isinstance(assertions, list):
        raise ValueError("ASSERTIONS_MUST_BE_LIST")
    tier = auth_context.effective_tier
    vis_logs = dataset._visible_game_logs(tier)
    lookup = build_team_org_resolver(dataset.organizations)

    final_matches: Dict[str, Mapping[str, Any]] = {}
    team_wl_all: Dict[str, List[int]] = {}
    team_wl_by_season: Dict[Tuple[str, str], List[int]] = {}
    for mr in dataset.match_results or ():
        if not isinstance(mr, Mapping):
            continue
        gid = str(mr.get("game_id") or "").strip()
        if not gid or str(mr.get("status") or "").strip().upper() != "FINAL":
            continue
        final_matches[gid] = mr
        h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
        a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
        hs, aws = mr.get("home_score"), mr.get("away_score")
        ms = str(mr.get("season") or "").strip()
        if h_o and a_o and isinstance(hs, (int, float)) and isinstance(aws, (int, float)) and hs != aws:
            for oid, won in ((h_o, hs > aws), (a_o, aws > hs)):
                team_wl_all.setdefault(oid, [0, 0])[0 if won else 1] += 1
                if ms:
                    team_wl_by_season.setdefault((ms, oid), [0, 0])[0 if won else 1] += 1

    def _team_win_pct(oid: Optional[str], season_val: Optional[str]) -> Optional[float]:
        if not oid:
            return None
        rec = team_wl_by_season.get((str(season_val).strip(), oid)) if season_val else None
        if not rec:
            rec = team_wl_all.get(oid)
        if not rec or (rec[0] + rec[1]) <= 0:
            return None
        return rec[0] / float(rec[0] + rec[1])

    def _opp_matches(opp_oid: Optional[str], opp_filter: str, season_val: Optional[str]) -> bool:
        fl = opp_filter.strip().lower()
        if not fl or fl == "all":
            return True
        if fl == "win_pct_gt_050":
            wp = _team_win_pct(opp_oid, season_val)
            return wp is not None and wp > 0.5
        if fl == "win_pct_lte_050":
            wp = _team_win_pct(opp_oid, season_val)
            return wp is not None and wp <= 0.5
        target_opp = resolve_team_org_id(opp_filter, resolver=lookup) or opp_filter.strip()
        return bool(opp_oid and opp_oid == target_opp)

    results: List[Dict[str, Any]] = []
    for idx, item in enumerate(assertions):
        if not isinstance(item, Mapping):
            continue
        aid = str(item.get("assertion_id") or f"assertion-{idx}").strip()
        entity_id = dataset._resolve_assertion_entity_id(item, lookup)
        metric = str(item.get("metric") or "").strip().lower()
        operator = str(item.get("operator") or ">=").strip()
        raw_target = item.get("target_value") if "target_value" in item else item.get("threshold")
        target_num = _parse_target_number(raw_target)
        season = item.get("season")
        opp_filter = str(item.get("opponent_filter") or "all").strip()
        baseline_gids = {str(g).strip() for g in (item.get("baseline_game_ids") or ()) if str(g).strip()}

        raw_wg = item.get("window_games")
        window_games: Optional[int] = None
        if raw_wg is not None and not isinstance(raw_wg, bool):
            try:
                wg_i = int(raw_wg)
                if wg_i > 0:
                    window_games = wg_i
            except (TypeError, ValueError):
                window_games = None
        min_games = max(1, int(item.get("min_games") or 1)) if window_games is None else window_games

        baseline_date = _parse_iso_ymd(item.get("baseline_date") or item.get("baseline_observed_until"))
        if not baseline_date and item.get("baseline_generation_id"):
            cl = getattr(dataset, "changes_ledger", {}) or {}
            if str(cl.get("prior_generation_id") or "") == str(item["baseline_generation_id"]):
                baseline_date = _parse_iso_ymd(cl.get("prior_observed_until"))

        if entity_id.startswith("ORG-"):
            post_matches: List[Tuple[Mapping[str, Any], bool]] = []
            for gid, mr in sorted(final_matches.items(), key=lambda kv: (str(kv[1].get("game_date") or ""), kv[0])):
                if gid in baseline_gids or (season and str(mr.get("season") or "").strip() != season):
                    continue
                gd = _parse_iso_ymd(mr.get("game_date"))
                if baseline_date and (not gd or gd <= baseline_date):
                    continue
                h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
                a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
                if h_o == entity_id and _opp_matches(a_o, opp_filter, season):
                    post_matches.append((mr, True))
                elif a_o == entity_id and _opp_matches(h_o, opp_filter, season):
                    post_matches.append((mr, False))
            eval_gids = [str(m.get("game_id") or "") for m, _ in post_matches]
            if len(eval_gids) < min_games:
                results.append({"assertion_id": aid, "status": "PENDING_GAMES", "observed_value": None, "evaluated_game_ids": eval_gids})
                continue
            if window_games is not None:
                post_matches = post_matches[:window_games]
                eval_gids = eval_gids[:window_games]

            obs: Optional[float] = None
            if metric == "wins":
                obs = float(sum(1 for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float)) and ((m["home_score"] > m["away_score"]) if ih else (m["away_score"] > m["home_score"]))))
            elif metric == "losses":
                obs = float(sum(1 for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float)) and ((m["home_score"] < m["away_score"]) if ih else (m["away_score"] < m["home_score"]))))
            elif metric == "points_for_avg":
                vals = [float(m["home_score"] if ih else m["away_score"]) for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float))]
                obs = round(sum(vals) / len(vals), 2) if vals else None
            elif metric in _PCT_METRICS:
                eval_set = set(eval_gids)
                t_logs = [
                    gl for gl in vis_logs
                    if str(gl.get("game_id") or "").strip() in eval_set
                    and not (gl.get("did_not_play") is True or str(gl.get("dnp_reason") or "").strip())
                    and resolve_team_org_id(gl.get("organization_id"), gl.get("team_name"), gl.get("club_name"), resolver=lookup) == entity_id
                ]
                if t_logs:
                    n_t = len(t_logs)
                    fga_v = [v for r in t_logs if (v := _metric_of(r, "field_goals_attempted")) is not None]
                    if metric == "ts_pct":
                        pts_v = [v for r in t_logs if (v := _metric_of(r, "points")) is not None]
                        fta_v = [v for r in t_logs if (v := _metric_of(r, "free_throws_attempted")) is not None]
                        if len(pts_v) == n_t and len(fga_v) == n_t and len(fta_v) == n_t:
                            denom = 2.0 * (sum(fga_v) + 0.44 * sum(fta_v))
                            obs = round(sum(pts_v) / denom, 4) if denom > 0 else None
                    elif metric == "efg_pct":
                        fgm_v = [v for r in t_logs if (v := _metric_of(r, "field_goals_made")) is not None]
                        fg3_v = [v for r in t_logs if (v := _metric_of(r, "three_point_made")) is not None]
                        if len(fgm_v) == n_t and len(fg3_v) == n_t and len(fga_v) == n_t and sum(fga_v) > 0:
                            obs = round((sum(fgm_v) + 0.5 * sum(fg3_v)) / sum(fga_v), 4)
        else:
            post_logs: List[Mapping[str, Any]] = []
            for gl in vis_logs:
                if str(gl.get("person_uid") or gl.get("player_uid") or "").strip() != entity_id:
                    continue
                if gl.get("did_not_play") is True or str(gl.get("dnp_reason") or "").strip():
                    continue
                row_status = str(gl.get("status") or gl.get("game_status") or "").strip().upper()
                if row_status and row_status != "FINAL":
                    continue
                if season and str(gl.get("season") or "").strip() != season:
                    continue
                gid = str(gl.get("game_id") or "").strip()
                if not gid or gid in baseline_gids or gid not in final_matches:
                    continue
                mr = final_matches[gid]
                gd = _parse_iso_ymd(mr.get("game_date")) or _parse_iso_ymd(gl.get("game_date"))
                if baseline_date and (not gd or gd <= baseline_date):
                    continue
                if opp_filter and opp_filter.lower() != "all":
                    h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
                    a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
                    p_org = resolve_team_org_id(gl.get("organization_id"), gl.get("team_name"), gl.get("club_name"), resolver=lookup)
                    opp_o = a_o if p_org == h_o else (h_o if p_org == a_o else resolve_team_org_id(gl.get("opponent_org_id"), gl.get("opponent"), resolver=lookup))
                    if not _opp_matches(opp_o, opp_filter, season):
                        continue
                post_logs.append(gl)
            post_logs.sort(key=lambda r: (str(_parse_iso_ymd(final_matches[str(r.get("game_id") or "").strip()].get("game_date")) or r.get("game_date") or ""), str(r.get("game_id") or "")))
            eval_gids = [str(r.get("game_id") or "") for r in post_logs if r.get("game_id")]
            if len(eval_gids) < min_games:
                results.append({"assertion_id": aid, "status": "PENDING_GAMES", "observed_value": None, "evaluated_game_ids": eval_gids})
                continue
            if window_games is not None:
                post_logs = post_logs[:window_games]
                eval_gids = eval_gids[:window_games]

            avg_map = {
                "points_avg": "points", "pts_avg": "points", "pts": "points",
                "rebounds_avg": "rebounds", "reb_avg": "rebounds", "reb": "rebounds",
                "assists_avg": "assists", "ast_avg": "assists", "ast": "assists",
                "minutes_avg": "minutes_played", "min_avg": "minutes_played",
            }
            tot_map = {"total_pts": "points", "total_reb": "rebounds", "total_ast": "assists"}
            obs = None
            n_pl = len(post_logs)
            if metric in avg_map:
                vals = [v for r in post_logs if (v := _metric_of(r, avg_map[metric])) is not None]
                obs = round(sum(vals) / len(vals), 2) if vals else None
            elif metric in tot_map:
                vals = [v for r in post_logs if (v := _metric_of(r, tot_map[metric])) is not None]
                obs = round(sum(vals), 2) if len(vals) == n_pl and vals else None
            elif metric == "ts_pct":
                pts_v = [v for r in post_logs if (v := _metric_of(r, "points")) is not None]
                fga_v = [v for r in post_logs if (v := _metric_of(r, "field_goals_attempted")) is not None]
                fta_v = [v for r in post_logs if (v := _metric_of(r, "free_throws_attempted")) is not None]
                if len(pts_v) == n_pl and len(fga_v) == n_pl and len(fta_v) == n_pl:
                    denom = 2.0 * (sum(fga_v) + 0.44 * sum(fta_v))
                    obs = round(sum(pts_v) / denom, 4) if denom > 0 else None
            elif metric == "efg_pct":
                fgm_v = [v for r in post_logs if (v := _metric_of(r, "field_goals_made")) is not None]
                fg3_v = [v for r in post_logs if (v := _metric_of(r, "three_point_made")) is not None]
                fga_v = [v for r in post_logs if (v := _metric_of(r, "field_goals_attempted")) is not None]
                if len(fgm_v) == n_pl and len(fg3_v) == n_pl and len(fga_v) == n_pl and sum(fga_v) > 0:
                    obs = round((sum(fgm_v) + 0.5 * sum(fg3_v)) / sum(fga_v), 4)

        if obs is None or target_num is None:
            results.append({"assertion_id": aid, "status": "INCONCLUSIVE", "observed_value": obs, "evaluated_game_ids": eval_gids})
            continue
        target_cmp = (target_num / 100.0) if (metric in _PCT_METRICS and 0.0 <= obs <= 1.0 and 1.0 < target_num <= 100.0) else target_num
        passed = _compare_op(obs, operator, target_cmp)
        status = "INCONCLUSIVE" if passed is None else ("CONFIRMED" if passed else "REFUTED")
        results.append({"assertion_id": aid, "status": status, "observed_value": obs, "evaluated_game_ids": eval_gids})

    return {"results": results}
