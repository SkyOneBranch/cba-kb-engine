"""Helper functions for E3 atomic fact units and active-roster injury filtering (REQ-290)."""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Set


_NON_PLAYER_ROLES = frozenset({
    "HEAD_COACH", "COACH", "ASSISTANT_COACH", "STAFF", "EXECUTIVE", "REFEREE",
})


def _exact_int_or_none(v: Any) -> Optional[int]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return None


def mint_rebound_pair_and_signal_afus(
    *,
    h_oid: str,
    a_oid: str,
    h_name: str,
    a_name: str,
    team_totals: Optional[Mapping[str, Any]],
    news_value_signals: Optional[Sequence[Mapping[str, Any]]],
) -> List[Dict[str, Any]]:
    """Mint team_stat_pair AFUs for oreb/dreb and pregame baseline AFUs for season-high/extreme signals."""
    units: List[Dict[str, Any]] = []
    if isinstance(team_totals, Mapping) and h_oid and a_oid:
        tt_h = team_totals.get("home") if isinstance(team_totals.get("home"), Mapping) else {}
        tt_a = team_totals.get("away") if isinstance(team_totals.get("away"), Mapping) else {}
        for stat_k, label_zh, alt_zh in (
            ("oreb", "前场篮板", "进攻篮板"),
            ("dreb", "后场篮板", "防守篮板"),
        ):
            hv_s = _exact_int_or_none(tt_h.get(stat_k))
            av_s = _exact_int_or_none(tt_a.get(stat_k))
            if hv_s is not None and av_s is not None:
                units.append({
                    "entity_id": f"{h_oid}:{a_oid}",
                    "entity_name": f"{h_name}对阵{a_name}",
                    "metric_family": "team_stat_pair",
                    "stat_key": stat_k,
                    "canonical_phrase_zh": f"{label_zh}{h_name}{hv_s}比{av_s}{a_name}",
                    "accepted_variants_zh": [
                        f"{label_zh}{hv_s}比{av_s}",
                        f"{alt_zh}{hv_s}比{av_s}",
                        f"{h_name}{label_zh}{hv_s}个",
                        f"{a_name}{label_zh}{av_s}个",
                    ],
                    "numbers": [hv_s, av_s],
                })

    for sig in news_value_signals or ():
        if not isinstance(sig, Mapping):
            continue
        scode = str(sig.get("code") or "").strip().upper()
        det = sig.get("details") if isinstance(sig.get("details"), Mapping) else {}
        if scode == "PLAYER_SEASON_HIGH":
            pu = str(det.get("person_uid") or "").strip()
            pname = str(det.get("player_name") or pu).strip()
            prior_avg = det.get("prior_season_avg_pts")
            prior_high = _exact_int_or_none(det.get("prior_season_high_pts"))
            if pu and isinstance(prior_avg, (int, float)) and not isinstance(prior_avg, bool):
                avg_r = round(float(prior_avg), 1)
                units.append({
                    "entity_id": pu,
                    "entity_name": pname,
                    "metric_family": "pregame_season_avg_pts",
                    "canonical_phrase_zh": f"{pname}赛前场均{avg_r:.1f}分",
                    "accepted_variants_zh": [
                        f"赛前场均{avg_r:.1f}分",
                        f"赛季场均{avg_r:.1f}分",
                        f"{pname}赛前场均{avg_r:.1f}分",
                    ],
                    "numbers": [avg_r],
                })
            if pu and prior_high is not None:
                units.append({
                    "entity_id": pu,
                    "entity_name": pname,
                    "metric_family": "prior_season_high_pts",
                    "canonical_phrase_zh": f"{pname}本季前序最高{prior_high}分",
                    "accepted_variants_zh": [
                        f"前序最高{prior_high}分",
                        f"此前赛季最高{prior_high}分",
                        f"{pname}前序最高{prior_high}分",
                    ],
                    "numbers": [prior_high],
                })
        elif scode == "SEASON_RECORD_EXTREME":
            val = _exact_int_or_none(det.get("value"))
            eids = sig.get("entity_ids") if isinstance(sig.get("entity_ids"), list) else []
            eid = str(eids[0]).strip() if eids else (h_oid or "LEAGUE")
            summ = str(sig.get("summary_zh") or "").strip()
            if val is not None:
                ename = h_name if eid == h_oid else (a_name if eid == a_oid else eid)
                units.append({
                    "entity_id": eid,
                    "entity_name": ename,
                    "metric_family": "season_record_extreme",
                    "canonical_phrase_zh": summ or f"{ename}创赛季纪录{val}分",
                    "accepted_variants_zh": [summ, f"{val}分"] if summ else [f"{val}分"],
                    "numbers": [val],
                })
    return units


def collect_active_roster_uids_for_side(
    dataset: Any,
    idx: Mapping[str, Any],
    side_oid: str,
    m_season: str,
) -> Optional[Set[str]]:
    """Collect active current-season player UIDs for (side_oid, m_season) or None if unavailable."""
    if not m_season or dataset is None:
        return None
    s_uids: Set[str] = set()
    for mr_r in getattr(dataset, "master_rows", ()) or ():
        if (
            isinstance(mr_r, Mapping)
            and str(mr_r.get("organization_id") or "").strip() == side_oid
            and str(mr_r.get("season") or "").strip() == m_season
        ):
            u_m = str(mr_r.get("person_uid") or "").strip()
            if u_m:
                s_uids.add(u_m)
    for fr_r in getattr(dataset, "foreign_rows", ()) or ():
        if (
            isinstance(fr_r, Mapping)
            and str(fr_r.get("organization_id") or "").strip() == side_oid
            and str(fr_r.get("season") or "").strip() == m_season
        ):
            u_f = str(fr_r.get("person_uid") or "").strip()
            if u_f:
                s_uids.add(u_f)
    for (u_l, s_l), gl_list in (idx.get("logs_by_uid_season") or {}).items():
        if s_l == m_season and gl_list:
            if any(str(g.get("team_id") or "").strip() == side_oid for _, _, g in gl_list):
                s_uids.add(u_l)
    return s_uids or None


def is_active_player_for_injury_signal(
    pu: str,
    p_by_uid: Mapping[str, Any],
    active_uids_side: Optional[Set[str]],
) -> bool:
    """Return True iff person_uid is an active roster player (excluding coaches & retired players)."""
    if not pu:
        return True
    if pu.startswith("PERS-HIST-"):
        return False
    prec = p_by_uid.get(pu)
    if isinstance(prec, Mapping):
        prole = str(prec.get("primary_role") or "").strip().upper()
        proles = {str(r).strip().upper() for r in (prec.get("roles") or ()) if str(r).strip()}
        if prole in _NON_PLAYER_ROLES:
            return False
        if proles and "PLAYER" not in proles:
            return False
    if active_uids_side is not None and pu not in active_uids_side:
        return False
    return True
