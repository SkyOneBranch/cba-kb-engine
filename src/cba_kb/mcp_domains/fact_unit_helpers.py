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
            prev_ext = _exact_int_or_none(det.get("previous_extreme"))
            extreme_kind = str(det.get("extreme_kind") or "").strip().upper()
            season_s = str(det.get("season") or "").strip()
            eids = sig.get("entity_ids") if isinstance(sig.get("entity_ids"), list) else []
            eid = str(eids[0]).strip() if eids else (h_oid or "LEAGUE")
            summ = str(sig.get("summary_zh") or "").strip()
            if val is not None:
                ename = h_name if eid == h_oid else (a_name if eid == a_oid else eid)
                if extreme_kind == "SEASON_MAX_MARGIN":
                    m_fam = "season_record_extreme_margin"
                    unit_zh: Optional[str] = "分差"
                    canon = summ or f"{ename}单场净胜{val}分，创{season_s}赛季最大分差纪录"
                    variants = [v for v in (summ, f"{ename}净胜{val}分", f"分差{val}分", f"最大分差{val}分") if v]
                elif extreme_kind == "TEAM_SEASON_HIGH_SCORE":
                    m_fam = "season_record_extreme_team_high_score"
                    unit_zh = "分"
                    canon = summ or f"{ename}全场轰下{val}分，创{season_s}赛季全联盟单场最高得分纪录"
                    variants = [v for v in (summ, f"{ename}单场{val}分", f"全联盟单场最高{val}分") if v]
                elif extreme_kind == "TEAM_SEASON_LOW_SCORE":
                    m_fam = "season_record_extreme_team_low_score"
                    unit_zh = "分"
                    canon = summ or f"{ename}全场仅得{val}分，创{season_s}赛季全联盟单场最低得分纪录"
                    variants = [v for v in (summ, f"{ename}仅得{val}分", f"全联盟单场最低{val}分") if v]
                else:
                    m_fam = f"season_record_extreme_{extreme_kind.lower()}" if extreme_kind else "season_record_extreme"
                    unit_zh = None
                    canon = summ or f"{ename}创赛季纪录({val})"
                    variants = [v for v in (summ,) if v] or [canon]
                units.append({
                    "entity_id": eid,
                    "entity_name": ename,
                    "metric_family": m_fam,
                    "extreme_kind": extreme_kind or None,
                    "season": season_s or None,
                    "unit_zh": unit_zh,
                    "previous_extreme": prev_ext,
                    "canonical_phrase_zh": canon,
                    "accepted_variants_zh": list(dict.fromkeys(variants)),
                    "numbers": [val],
                })
    return units


_INACTIVE_ROSTER_STATUSES = frozenset({
    "CANCELLED", "CANCELED", "DELETED", "TERMINATED", "WAIVED",
    "RELEASED", "INACTIVE", "EXPIRED", "RETIRED", "DEREGISTERED",
})


def effective_roster_ref_date(dataset: Any, ref_date: Optional[str] = None) -> Optional[str]:
    from .causal_views import cutoff_inclusive_ymd
    """Return a deterministic YYYY-MM-DD reference date from explicit ref_date, dataset._cutoff, or observed_until."""
    for cand in (
        ref_date,
        (cutoff_inclusive_ymd(getattr(dataset, "_cutoff", None)) if getattr(dataset, "_cutoff", None) is not None else None),
        getattr(dataset, "observed_until", None),
    ):
        s = str(cand or "").strip()[:10]
        if len(s) == 10 and s[4:5] == "-" and s[7:8] == "-":
            return s
    return None


def row_within_validity_window(row: Mapping[str, Any], ref_date: Optional[str]) -> bool:
    st = str(row.get("status_code") or row.get("registration_status") or row.get("status") or "").strip().upper()
    if st in _INACTIVE_ROSTER_STATUSES:
        return False
    if ref_date and len(ref_date) == 10:
        ef = str(row.get("effective_from") or row.get("effective_at") or row.get("valid_from") or row.get("start_date") or "").strip()[:10]
        et = str(row.get("effective_to") or row.get("valid_to") or row.get("end_date") or "").strip()[:10]
        if ef and len(ef) == 10 and ef > ref_date:
            return False
        if et and len(et) == 10 and et < ref_date:
            return False
    return True


def is_active_player_record(
    pu: str,
    p_by_uid: Mapping[str, Any],
    *,
    season: str = "",
    ref_date: Optional[str] = None,
) -> bool:
    """Return True iff person_uid is an active player (not coach/staff/retired/historical)."""
    if not pu:
        return False
    u_up = pu.upper()
    if u_up.startswith(("PERS-GRASS-", "PERS-COACH-", "PERS-STAFF-")):
        return False
    prec = p_by_uid.get(pu)
    if u_up.startswith("PERS-HIST-"):
        if not (isinstance(prec, Mapping) and str(prec.get("current_club") or "").strip()):
            return False
    if isinstance(prec, Mapping):
        pstatus = str(prec.get("career_status") or prec.get("status") or "").strip().upper()
        if prec.get("is_retired") is True or pstatus in ("RETIRED", "INACTIVE_HISTORICAL"):
            return False
        prole = str(prec.get("primary_role") or prec.get("role") or "").strip().upper()
        proles = {str(r).strip().upper() for r in (prec.get("roles") or ()) if str(r).strip()}
        if prole in _NON_PLAYER_ROLES:
            return False
        if proles and "PLAYER" not in proles:
            return False
        tenures = prec.get("role_tenures")
        if isinstance(tenures, list) and tenures and season:
            season_roles = {
                str(rt.get("role") or "").strip().upper()
                for rt in tenures
                if isinstance(rt, Mapping)
                and str(rt.get("season") or "").strip() == season
                and row_within_validity_window(rt, ref_date)
            }
            if season_roles and "PLAYER" not in season_roles and season_roles & _NON_PLAYER_ROLES:
                return False
    return True


def _resolve_active_roster_with_authority(
    dataset: Any,
    org_id: str,
    season: str,
    *,
    visible_logs: Sequence[Mapping[str, Any]] = (),
    team_lookup: Optional[Mapping[str, str]] = None,
    ref_date: Optional[str] = None,
) -> Set[str]:
    """Return active current-season player UIDs for (org_id, season).

    Prefers authoritative roster/registration records when present for (org_id, season) so waived,
    transferred, or expired players who appeared in earlier games are not re-admitted from game logs.
    """
    from ..game_stats import resolve_team_org_id

    target_oid = str(org_id or "").strip().upper()
    if not target_oid or dataset is None:
        return set(), False
    p_by_uid = getattr(dataset, "by_person_uid", None) or getattr(dataset, "_person_by_uid", None) or {}
    eff_ref = effective_roster_ref_date(dataset, ref_date)
    m_rows = getattr(dataset, "master_rows", ()) or ()
    f_rows = getattr(dataset, "foreign_rows", ()) or ()
    rl_rows = getattr(dataset, "roster_ledger", ()) or ()
    ts_rows = getattr(dataset, "registration_time_slices", ()) or ()
    ds_epoch = dataset._mutation_epoch() if hasattr(dataset, "_mutation_epoch") else 0
    tl_id = id(team_lookup) if team_lookup is not None else 0
    cache_key = (
        id(m_rows), len(m_rows), id(f_rows), len(f_rows),
        id(rl_rows), len(rl_rows), id(ts_rows), len(ts_rows),
        id(p_by_uid), len(p_by_uid), ds_epoch, target_oid, season, eff_ref, tl_id,
    )
    auth_cache = getattr(dataset, "_cached_active_roster_auth", None)
    if not isinstance(auth_cache, dict):
        auth_cache = {}
        try:
            dataset._cached_active_roster_auth = auth_cache
        except AttributeError:
            pass
    cached_hit = auth_cache.get(cache_key)
    if isinstance(cached_hit, tuple) and len(cached_hit) == 3:
        c_active, c_seen, has_auth_roster = cached_hit
        active_uids: Set[str] = set(c_active)
        seen_auth_uids: Set[str] = set(c_seen)
        if has_auth_roster:
            return active_uids, True
    else:
        active_uids = set()
        seen_auth_uids = set()
        has_auth_roster = False

        def _row_org(r: Mapping[str, Any]) -> str:
            raw_oid = str(r.get("organization_id") or r.get("team_id") or "").strip()
            if team_lookup is not None:
                resolved = resolve_team_org_id(
                    raw_oid, r.get("club"), r.get("team"), resolver=team_lookup
                )
                if resolved:
                    return str(resolved).strip().upper()
            return raw_oid.upper()

        for src_rows in (m_rows, f_rows, rl_rows, ts_rows):
            for r in src_rows:
                if type(r) is not dict and not isinstance(r, Mapping):
                    continue
                if _row_org(r) != target_oid:
                    continue
                if season and str(r.get("season") or "").strip() != season:
                    continue
                u = str(r.get("person_uid") or r.get("player_uid") or "").strip()
                if not u:
                    continue
                has_auth_roster = True
                seen_auth_uids.add(u)
                if row_within_validity_window(r, eff_ref) and is_active_player_record(
                    u, p_by_uid, season=season, ref_date=eff_ref
                ):
                    active_uids.add(u)
        if len(auth_cache) > 512:
            auth_cache.clear()
        auth_cache[cache_key] = (frozenset(active_uids), frozenset(seen_auth_uids), has_auth_roster)

    if not has_auth_roster and visible_logs:
        for gl in visible_logs:
            if type(gl) is not dict and not isinstance(gl, Mapping):
                continue
            if season and str(gl.get("season") or "").strip() != season:
                continue
            raw_gl_oid = str(gl.get("organization_id") or gl.get("team_id") or "").strip()
            if team_lookup is not None:
                res_gl = resolve_team_org_id(raw_gl_oid, gl.get("club"), gl.get("team"), resolver=team_lookup)
                gl_oid = str(res_gl).strip().upper() if res_gl else raw_gl_oid.upper()
            else:
                gl_oid = raw_gl_oid.upper()
            if gl_oid == target_oid:
                u = str(gl.get("person_uid") or gl.get("player_uid") or "").strip()
                if u and u not in seen_auth_uids and is_active_player_record(
                    u, p_by_uid, season=season, ref_date=eff_ref
                ):
                    active_uids.add(u)

    return active_uids, has_auth_roster


def resolve_active_roster_player_uids(
    dataset: Any,
    org_id: str,
    season: str,
    *,
    visible_logs: Sequence[Mapping[str, Any]] = (),
    team_lookup: Optional[Mapping[str, str]] = None,
    ref_date: Optional[str] = None,
) -> Set[str]:
    """Return active current-season player UIDs for (org_id, season)."""
    active_uids, _ = _resolve_active_roster_with_authority(
        dataset, org_id, season, visible_logs=visible_logs, team_lookup=team_lookup, ref_date=ref_date
    )
    return active_uids


def collect_active_roster_uids_for_side(
    dataset: Any,
    idx: Mapping[str, Any],
    side_oid: str,
    m_season: str,
    *,
    ref_date: Optional[str] = None,
) -> Optional[Set[str]]:
    """Collect active current-season player UIDs for (side_oid, m_season) or None if unavailable."""
    if not m_season or dataset is None:
        return None
    uids, has_auth_roster = _resolve_active_roster_with_authority(
        dataset, side_oid, m_season, visible_logs=(), ref_date=ref_date
    )
    if has_auth_roster:
        return uids
    side_logs: List[Mapping[str, Any]] = []
    for (_, s_l), gl_list in (idx.get("logs_by_uid_season") or {}).items():
        if s_l == m_season and gl_list:
            for _, _, g in gl_list:
                if type(g) is dict or isinstance(g, Mapping):
                    side_logs.append(g)
    if side_logs:
        uids, _ = _resolve_active_roster_with_authority(
            dataset, side_oid, m_season, visible_logs=side_logs, ref_date=ref_date
        )
    return uids or None


def is_active_player_for_injury_signal(
    pu: str,
    p_by_uid: Mapping[str, Any],
    active_uids_side: Optional[Set[str]],
    *,
    season: str = "",
    ref_date: Optional[str] = None,
) -> bool:
    """Return True iff person_uid is an active roster player (excluding coaches & retired players)."""
    if not pu:
        return True
    if not is_active_player_record(pu, p_by_uid, season=season, ref_date=ref_date):
        return False
    if active_uids_side is not None and pu not in active_uids_side:
        return False
    return True
