"""Thick query views embedded inside query_stats_and_games (REQ-290 E1 & E2).

Provides:
- mode="daily_slate": full-day FINAL + SCHEDULED slate with standings, news value signals, and AFUs.
- mode="team_leaders": active-roster-filtered multi-metric club leaderboard with dynamic min_games.
- mode="matches" schedule scope & summary helpers.

100% Python stdlib, zero external dependencies, strict INV-17 public-safe sanitization.
"""
from __future__ import annotations

import copy
from collections import defaultdict
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..evidence_search import extract_standing_fields, format_standing_brief
from ..game_analytics import compute_boxscore_and_top_players, compute_game_team_totals
from ..game_stats import (
    _stat_num,
    build_team_org_resolver,
    compute_match_key_players,
    normalize_quarter_scores,
    resolve_team_org_id,
)
from .news_signals_and_facts import (
    build_game_atomic_fact_units,
    build_team_names_context,
    compute_game_news_value_signals,
)
from ..mcp_auth import tier_allows_internal
from .tier_guardrails import (
    _sanitize_value_for_tier,
    project_public_stat_row,
    stat_visible_to_tier,
)

TEAM_LEADER_SORT_FIELDS: Dict[str, Tuple[str, str, str]] = {
    "minutes": ("minutes_per_game", "出场", "分钟"),
    "points": ("points_per_game", "得分", "分"),
    "rebounds": ("rebounds_per_game", "篮板", "篮板"),
    "assists": ("assists_per_game", "助攻", "助攻"),
    "steals": ("steals_per_game", "抢断", "抢断"),
    "blocks": ("blocks_per_game", "盖帽", "盖帽"),
    "tpm": ("tpm_per_game", "三分命中", "记三分"),
    "ts_pct": ("ts_pct", "真实命中率", ""),
    "efg_pct": ("efg_pct", "有效命中率", ""),
}

_NON_PLAYER_ROLES = frozenset({
    "HEAD_COACH", "COACH", "ASSISTANT_COACH", "STAFF", "EXECUTIVE", "REFEREE",
})

_UPCOMING_STATUSES = frozenset({
    "SCHEDULED", "UPCOMING", "PREGAME", "NOT_STARTED",
})

_STAT_KEY_MAP = (
    ("minutes", "minutes_played"),
    ("points", "points"),
    ("rebounds", "rebounds"),
    ("assists", "assists"),
    ("steals", "steals"),
    ("blocks", "blocks"),
    ("fgm", "field_goals_made"),
    ("fga", "field_goals_attempted"),
    ("tpm", "three_point_made"),
    ("tpa", "three_point_attempted"),
    ("ftm", "free_throws_made"),
    ("fta", "free_throws_attempted"),
)


def _is_dnp_log(gl: Mapping[str, Any], md: Mapping[str, Any]) -> bool:
    if gl.get("dnp") is True or md.get("dnp") is True or gl.get("did_not_play") is True or md.get("did_not_play") is True:
        return True
    if gl.get("played") is False or md.get("played") is False:
        return True
    st = str(gl.get("status") or md.get("status") or "").strip().upper()
    if st in ("DNP", "DID_NOT_PLAY", "INACTIVE", "NWT"):
        return True
    return False


def _default_target_season(dataset: Any, visible_matches: Sequence[Mapping[str, Any]]) -> str:
    cp = getattr(dataset, "operational_checkpoint", None) or {}
    s = str(cp.get("target_season") or "").strip()
    if s:
        return s
    seasons = sorted({str(m.get("season") or "").strip() for m in visible_matches if str(m.get("season") or "").strip()})
    if seasons:
        return seasons[-1]
    gl_seasons = sorted({
        str(g.get("season") or "").strip()
        for g in (getattr(dataset, "game_logs", ()) or ())
        if isinstance(g, Mapping) and str(g.get("season") or "").strip()
    })
    return gl_seasons[-1] if gl_seasons else ""


def _default_slate_date(
    dataset: Any,
    visible_matches: Sequence[Mapping[str, Any]],
    season: str,
) -> str:
    cp = getattr(dataset, "operational_checkpoint", None) or {}
    for k in ("observed_until", "data_as_of_date", "as_of_date"):
        v = str(cp.get(k) or "").strip()[:10]
        if len(v) == 10 and v[4] == "-" and v[7] == "-":
            return v
    dates = sorted({
        str(m.get("game_date") or "").strip()[:10]
        for m in visible_matches
        if (not season or str(m.get("season") or "").strip() == season)
        and len(str(m.get("game_date") or "").strip()[:10]) == 10
    })
    return dates[-1] if dates else ""


def _resolve_club_org_id(dataset: Any, club_q: str, team_lookup: Mapping[str, str]) -> str:
    cq = str(club_q or "").strip()
    if not cq:
        return ""
    if cq.upper().startswith("ORG-"):
        return cq.upper()
    hit = resolve_team_org_id(cq, resolver=team_lookup)
    if hit:
        return str(hit).strip().upper()
    for org in getattr(dataset, "organizations", ()) or ():
        if not isinstance(org, Mapping):
            continue
        oid = str(org.get("organization_id") or "").strip().upper()
        if not oid:
            continue
        if hasattr(dataset, "_club_matches") and dataset._club_matches(oid, cq):
            return oid
        for fld in ("canonical_name", "short_name", "official_name"):
            val = str(org.get(fld) or "").strip()
            if val and (cq == val or cq in val or val in cq):
                return oid
    return ""


def _active_roster_player_uids(
    dataset: Any,
    org_id: str,
    season: str,
    visible_logs: Sequence[Mapping[str, Any]],
    team_lookup: Mapping[str, str],
) -> Set[str]:
    """Return active current-season player UIDs for (org_id, season), excluding coaches & retired."""
    p_by_uid = getattr(dataset, "by_person_uid", None) or getattr(dataset, "_person_by_uid", None) or {}
    uids: Set[str] = set()

    def _is_player(uid: str) -> bool:
        if not uid or uid.startswith("PERS-HIST-"):
            return False
        prec = p_by_uid.get(uid)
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
        return True

    for mr in getattr(dataset, "master_rows", ()) or ():
        if not isinstance(mr, Mapping):
            continue
        if str(mr.get("organization_id") or "").strip().upper() == org_id and (
            not season or str(mr.get("season") or "").strip() == season
        ):
            u = str(mr.get("person_uid") or "").strip()
            if _is_player(u):
                uids.add(u)

    for fr in getattr(dataset, "foreign_rows", ()) or ():
        if not isinstance(fr, Mapping):
            continue
        f_oid = resolve_team_org_id(
            fr.get("organization_id"), fr.get("club"), fr.get("team"), resolver=team_lookup
        ) or str(fr.get("organization_id") or "").strip().upper()
        if f_oid.upper() == org_id and (not season or str(fr.get("season") or "").strip() == season):
            u = str(fr.get("person_uid") or "").strip()
            if _is_player(u):
                uids.add(u)

    for gl in visible_logs:
        if season and str(gl.get("season") or "").strip() != season:
            continue
        gl_oid = resolve_team_org_id(
            gl.get("team_id"), gl.get("organization_id"), gl.get("club"), resolver=team_lookup
        ) or str(gl.get("team_id") or "").strip().upper()
        if gl_oid.upper() == org_id:
            u = str(gl.get("person_uid") or gl.get("player_uid") or "").strip()
            if _is_player(u):
                uids.add(u)

    return uids


def compute_daily_slate(
    dataset: Any,
    *,
    active_on_date: Optional[str],
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    club: Optional[str],
    season: Optional[str],
    as_of: Optional[str] = None,
    as_of_game: Optional[str] = None,
    tier: str,
    standings_by_org_season: Mapping[Tuple[str, str], Mapping[str, Any]],
    bypass_materialized: bool = False,
) -> Dict[str, Any]:
    """Build daily_slate view for a date or inclusive [date_from, date_to] range."""
    is_historical = bool(
        bypass_materialized
        or getattr(dataset, "_cutoff", None) is not None
        or (as_of and str(as_of).strip())
        or (as_of_game and str(as_of_game).strip())
    )
    visible_matches = [
        mr for mr in (getattr(dataset, "match_results", ()) or ())
        if isinstance(mr, Mapping) and stat_visible_to_tier(mr, tier)
    ]
    cutoff_tuple: Optional[Tuple[str, str]] = None
    as_of_g = str(as_of_game or "").strip() or None
    as_of_s = str(as_of or "").strip()[:10] or None
    if as_of_g:
        if hasattr(dataset, "_resolve_as_of_game"):
            cutoff_tuple = dataset._resolve_as_of_game(as_of_g)
        else:
            for mr in visible_matches:
                if str(mr.get("game_id") or "").strip() == as_of_g:
                    cutoff_tuple = (str(mr.get("game_date") or "").strip()[:10], as_of_g)
                    break
            if cutoff_tuple is None:
                raise ValueError(f"AS_OF_GAME_NOT_FOUND: {as_of_g}")
    elif as_of_s:
        cutoff_tuple = (as_of_s, "\uffff")

    if cutoff_tuple is not None:
        visible_matches = [
            mr for mr in visible_matches
            if (str(mr.get("game_date") or "").strip()[:10], str(mr.get("game_id") or "").strip()) <= cutoff_tuple
        ]

    season_q = str(season or "").strip()
    club_q = str(club or "").strip()
    d_from = str(date_from or "").strip()[:10]
    d_to = str(date_to or "").strip()[:10]
    if d_from and d_to and d_from > d_to:
        raise ValueError(f"Invalid date range for daily_slate: date_from={d_from!r} > date_to={d_to!r}")

    a_date = str(active_on_date or "").strip()[:10]
    is_range_mode = bool((d_from or d_to) and not a_date)
    if a_date:
        target_date = a_date
        eff_from = max(d_from, a_date) if d_from else a_date
        eff_to = min(d_to, a_date) if d_to else a_date
    elif is_range_mode:
        target_date = d_from if (d_from and d_from == d_to) else ""
        eff_from = d_from
        eff_to = d_to
    else:
        target_date = _default_slate_date(dataset, visible_matches, season_q)
        eff_from = target_date
        eff_to = target_date

    # Materialized fast path (unfiltered single-day public slate, strictly non-historical)
    can_hit_mat = (
        not is_historical
        and not club_q
        and not season_q
        and bool(target_date)
        and eff_from == target_date
        and eff_to == target_date
        and tier == "public"
    )
    if can_hit_mat:
        mat = getattr(dataset, "materialized_analytics", None)
        if isinstance(mat, Mapping):
            slates = mat.get("daily_slate")
            if isinstance(slates, Mapping) and target_date in slates:
                return copy.deepcopy(slates[target_date])

    visible_logs = [
        g for g in (getattr(dataset, "game_logs", ()) or ())
        if isinstance(g, Mapping) and stat_visible_to_tier(g, tier)
        and (cutoff_tuple is None or (str(g.get("game_date") or "").strip()[:10], str(g.get("game_id") or "").strip()) <= cutoff_tuple)
    ]
    visible_season_stats = [
        s for s in (getattr(dataset, "season_stats", ()) or ())
        if isinstance(s, Mapping) and stat_visible_to_tier(s, tier)
    ]
    logs_by_gid: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for g in visible_logs:
        gid_k = str(g.get("game_id") or "").strip()
        if gid_k:
            logs_by_gid[gid_k].append(g)

    team_lookup = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    games_out: List[Dict[str, Any]] = []
    all_afus: List[Dict[str, Any]] = []

    for mr in visible_matches:
        gdate = str(mr.get("game_date") or "").strip()[:10]
        if eff_from and eff_to and eff_from > eff_to:
            continue
        if eff_from and gdate < eff_from:
            continue
        if eff_to and gdate > eff_to:
            continue
        m_sea = str(mr.get("season") or "").strip()
        if season_q and m_sea != season_q:
            continue
        h_oid = (resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=team_lookup) or str(mr.get("home_org_id") or "")).strip().upper()
        a_oid = (resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=team_lookup) or str(mr.get("away_org_id") or "")).strip().upper()
        if club_q:
            h_m = dataset._club_matches(h_oid or mr.get("home_team"), club_q) or dataset._club_matches(mr.get("home_team"), club_q)
            a_m = dataset._club_matches(a_oid or mr.get("away_team"), club_q) or dataset._club_matches(mr.get("away_team"), club_q)
            if not (h_m or a_m):
                continue

        gid = str(mr.get("game_id") or "").strip()
        status = str(mr.get("status") or "").strip().upper()
        st_rows_all = list(standings_by_org_season.values())
        team_names_ctx = {
            "home": build_team_names_context(
                dataset, h_oid, season=m_sea, standings_rows=st_rows_all,
                match_team_fallback=mr.get("home_team_name") or mr.get("home_team"),
                as_of_date=gdate or None,
            ) if h_oid else None,
            "away": build_team_names_context(
                dataset, a_oid, season=m_sea, standings_rows=st_rows_all,
                match_team_fallback=mr.get("away_team_name") or mr.get("away_team"),
                as_of_date=gdate or None,
            ) if a_oid else None,
        }
        st_h_raw = standings_by_org_season.get((h_oid, m_sea)) if h_oid else None
        st_a_raw = standings_by_org_season.get((a_oid, m_sea)) if a_oid else None
        st_h = extract_standing_fields(st_h_raw) if st_h_raw else None
        st_a = extract_standing_fields(st_a_raw) if st_a_raw else None
        if isinstance(st_h, dict):
            st_h["brief"] = format_standing_brief(st_h_raw)
        if isinstance(st_a, dict):
            st_a["brief"] = format_standing_brief(st_a_raw)
        standings_ctx = {"home": st_h, "away": st_a}

        match_header = {
            "game_id": gid,
            "season": m_sea,
            "match_date": gdate,
            "game_date": gdate,
            "round": mr.get("round"),
            "match_type": mr.get("match_type"),
            "status": status,
            "home_org_id": h_oid,
            "away_org_id": a_oid,
            "home_team_name": mr.get("home_team_name") or mr.get("home_team"),
            "away_team_name": mr.get("away_team_name") or mr.get("away_team"),
            "home_score": mr.get("home_score"),
            "away_score": mr.get("away_score"),
        }

        norm_qs = None
        boxscore = None
        team_totals = None
        key_players = None
        if status == "FINAL":
            norm_qs, _ = normalize_quarter_scores(
                mr.get("quarter_scores"),
                home_score=mr.get("home_score"),
                away_score=mr.get("away_score"),
            )
            g_logs = logs_by_gid.get(gid, ())
            boxscore, _ = compute_boxscore_and_top_players(
                mr, g_logs, organizations=dataset.organizations, team_lookup=team_lookup,
            )
            team_totals = compute_game_team_totals(
                mr, g_logs, organizations=dataset.organizations, team_lookup=team_lookup,
            )
            key_players = compute_match_key_players(
                mr, g_logs, organizations=dataset.organizations, resolver=team_lookup,
            )

        nv_score, nv_signals, _ = compute_game_news_value_signals(
            dataset,
            target_match=mr,
            match_header=match_header,
            quarter_scores=norm_qs,
            boxscore=boxscore,
            standings_context=standings_ctx,
            team_names=team_names_ctx,
            all_matches=visible_matches,
            visible_logs=visible_logs,
            visible_season_stats=visible_season_stats,
            tier=tier,
        )
        game_afus = build_game_atomic_fact_units(
            match_header, norm_qs, team_totals, boxscore, team_names_ctx,
            news_value_signals=nv_signals,
        )
        all_afus.extend(game_afus)

        games_out.append({
            "game_id": gid,
            "season": m_sea,
            "game_date": gdate,
            "round": mr.get("round"),
            "match_type": mr.get("match_type"),
            "status": status,
            "home_org_id": h_oid,
            "away_org_id": a_oid,
            "home_team": mr.get("home_team"),
            "away_team": mr.get("away_team"),
            "home_score": mr.get("home_score"),
            "away_score": mr.get("away_score"),
            "team_names": team_names_ctx,
            "home_standing": st_h,
            "away_standing": st_a,
            "news_value_score": nv_score,
            "news_value_signals": nv_signals[:3],
            "key_players": key_players,
            "atomic_fact_units": game_afus,
            "evidence_grade": "A",
            "source_badge": "[A·CBA官方数据]",
            "epistemic_status": "CANONICAL_FACT",
        })

    games_out.sort(key=lambda g: (-int(g.get("news_value_score") or 0), g["status"] != "FINAL", g["game_id"]))
    default_sea = season_q or (games_out[0]["season"] if games_out else _default_target_season(dataset, visible_matches))
    res = {
        "status": "FOUND" if games_out else "NOT_FOUND",
        "mode": "daily_slate",
        "date": target_date,
        "active_on_date": target_date,
        "date_from": eff_from or None,
        "date_to": eff_to or None,
        "season": default_sea,
        "count": len(games_out),
        "completed_count": sum(1 for g in games_out if g["status"] == "FINAL"),
        "upcoming_count": sum(1 for g in games_out if g["status"] in _UPCOMING_STATUSES),
        "games": games_out,
        "records": games_out,
        "atomic_fact_units": all_afus,
        "effective_tier": tier,
    }
    return _sanitize_value_for_tier(res, tier)


def _leader_sort_key(row: Mapping[str, Any], sort_by: str) -> Tuple[bool, float, bool, float, bool, float, str]:
    field = TEAM_LEADER_SORT_FIELDS[sort_by][0]
    val = row.get(field)
    val_missing = not isinstance(val, (int, float)) or isinstance(val, bool)
    primary = float(val) if not val_missing else 0.0
    pts_v = row.get("points_per_game")
    pts_missing = not isinstance(pts_v, (int, float)) or isinstance(pts_v, bool)
    pts = float(pts_v) if not pts_missing else 0.0
    mins_v = row.get("minutes_per_game")
    mins_missing = not isinstance(mins_v, (int, float)) or isinstance(mins_v, bool)
    mins = float(mins_v) if not mins_missing else 0.0
    return (val_missing, -primary, pts_missing, -pts, mins_missing, -mins, str(row.get("person_uid") or ""))


def _build_leader_afus(leaders: Sequence[Dict[str, Any]], sort_by: str, team_name: str, season: str) -> List[Dict[str, Any]]:
    field, label_zh, unit_zh = TEAM_LEADER_SORT_FIELDS[sort_by]
    afus: List[Dict[str, Any]] = []
    for idx, row in enumerate(leaders):
        uid = str(row.get("person_uid") or "").strip()
        pname = str(row.get("player_name") or uid).strip()
        val = row.get(field)
        gp = row.get("games_played")
        row_afus: List[Dict[str, Any]] = []
        if uid and isinstance(val, (int, float)):
            if sort_by in ("ts_pct", "efg_pct"):
                pct = round(float(val) * 100.0, 1)
                phrase = f"{pname}本季{label_zh}{pct:.1f}%"
                variants = [phrase, f"{pname}{label_zh}{pct:.1f}%"]
                nums: List[Any] = [round(float(val), 3), pct]
            else:
                val_r = round(float(val), 1)
                phrase = f"{pname}本季场均{val_r:.1f}{unit_zh}"
                variants = [phrase, f"{pname}场均{label_zh}{val_r:.1f}{unit_zh}"]
                nums = [val_r]
            unit_obj = {
                "entity_id": uid,
                "entity_name": pname,
                "metric_family": f"team_leader_{sort_by}",
                "canonical_phrase_zh": phrase,
                "accepted_variants_zh": variants,
                "numbers": nums,
                "games_played": gp,
                "team_name": team_name,
                "season": season,
            }
            row_afus.append(unit_obj)
            if idx < 5:
                afus.append(unit_obj)
        row["atomic_fact_units"] = row_afus
    return afus


def compute_team_leaders(
    dataset: Any,
    *,
    club: str,
    season: Optional[str],
    sort_by: Optional[str],
    min_games: Optional[int],
    active_roster_only: bool,
    limit: Optional[int],
    as_of: Optional[str],
    as_of_game: Optional[str],
    tier: str,
    bypass_materialized: bool = False,
) -> Dict[str, Any]:
    """Compute club leaderboard with active-roster filter, dynamic min_games & multi-metric sorting."""
    sort_key = str(sort_by or "minutes").strip().lower()
    if sort_key not in TEAM_LEADER_SORT_FIELDS:
        raise ValueError(f"Invalid sort_by for team_leaders: {sort_key!r}")

    team_lookup = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    org_id = _resolve_club_org_id(dataset, club, team_lookup)
    visible_matches = [
        mr for mr in (getattr(dataset, "match_results", ()) or ())
        if isinstance(mr, Mapping) and stat_visible_to_tier(mr, tier)
    ]
    target_season = str(season or "").strip() or _default_target_season(dataset, visible_matches)
    as_of_s = str(as_of or "").strip()[:10] or None
    as_of_g = str(as_of_game or "").strip() or None

    eff_limit = 10 if limit is None else int(limit)
    if eff_limit < 1:
        raise ValueError(f"Invalid limit for team_leaders: {limit!r}")
    is_historical = bool(
        bypass_materialized
        or getattr(dataset, "_cutoff", None) is not None
        or as_of_s is not None
        or as_of_g is not None
    )

    # Materialized fast path (unfiltered, strictly non-historical, default active_roster_only & min_games)
    if (
        not is_historical
        and org_id
        and target_season
        and active_roster_only is True
        and min_games is None
        and tier == "public"
    ):
        mat = getattr(dataset, "materialized_analytics", None)
        if isinstance(mat, Mapping):
            tl_map = mat.get("team_leaders")
            hit_key = f"{org_id}|{target_season}"
            if isinstance(tl_map, Mapping) and hit_key in tl_map:
                cached = copy.deepcopy(tl_map[hit_key])
                rows = list(cached.get("leaders") or [])
                rows.sort(key=lambda r: _leader_sort_key(r, sort_key))
                rows = rows[:eff_limit]
                for idx, r in enumerate(rows, start=1):
                    r["rank"] = idx
                tname = str(cached.get("club_name") or org_id)
                afus = _build_leader_afus(rows, sort_key, tname, target_season)
                cached["sort_by"] = sort_key
                cached["count"] = len(rows)
                cached["leaders"] = rows
                cached["records"] = rows
                cached["atomic_fact_units"] = afus
                cached["status"] = "FOUND" if rows else "NOT_FOUND"
                cached["effective_tier"] = tier
                return cached

    if not org_id:
        return _sanitize_value_for_tier({
            "status": "NOT_FOUND",
            "mode": "team_leaders",
            "organization_id": None,
            "club": club,
            "season": target_season,
            "sort_by": sort_key,
            "active_roster_only": active_roster_only,
            "min_games": int(min_games) if min_games is not None else 1,
            "effective_min_games": int(min_games) if min_games is not None else 1,
            "team_completed_games": 0,
            "count": 0,
            "leaders": [],
            "records": [],
            "atomic_fact_units": [],
            "effective_tier": tier,
        }, tier)

    # Causal horizon cutoff (fail-closed on unknown as_of_game)
    cutoff_tuple: Optional[Tuple[str, str]] = None
    if as_of_g:
        if hasattr(dataset, "_resolve_as_of_game"):
            cutoff_tuple = dataset._resolve_as_of_game(as_of_g)
        else:
            for mr in visible_matches:
                if str(mr.get("game_id") or "").strip() == as_of_g:
                    cutoff_tuple = (str(mr.get("game_date") or "").strip()[:10], as_of_g)
                    break
            if cutoff_tuple is None:
                raise ValueError(f"AS_OF_GAME_NOT_FOUND: {as_of_g}")
    elif as_of_s:
        cutoff_tuple = (as_of_s, "\uffff")

    def _within_cutoff(gdate: str, gid: str) -> bool:
        if cutoff_tuple is None:
            return True
        return (gdate[:10], gid) <= cutoff_tuple

    # Count team completed games in target_season
    team_completed_games = 0
    for mr in visible_matches:
        if target_season and str(mr.get("season") or "").strip() != target_season:
            continue
        if str(mr.get("status") or "").strip().upper() != "FINAL":
            continue
        gdate = str(mr.get("game_date") or "").strip()[:10]
        gid = str(mr.get("game_id") or "").strip()
        if not _within_cutoff(gdate, gid):
            continue
        h_o = (resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=team_lookup) or "").strip().upper()
        a_o = (resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=team_lookup) or "").strip().upper()
        if org_id in (h_o, a_o):
            team_completed_games += 1

    effective_min_games = int(min_games) if min_games is not None else (3 if team_completed_games >= 5 else 1)

    visible_logs = [
        g for g in (getattr(dataset, "game_logs", ()) or ())
        if isinstance(g, Mapping) and stat_visible_to_tier(g, tier)
        and _within_cutoff(str(g.get("game_date") or "").strip()[:10], str(g.get("game_id") or "").strip())
    ]

    active_uids: Optional[Set[str]] = None
    if active_roster_only:
        active_uids = _active_roster_player_uids(dataset, org_id, target_season, visible_logs, team_lookup)

    # Aggregate stats per player (Unknown != 0; exclude explicit DNP rows)
    agg: Dict[str, Dict[str, Any]] = {}
    p_by_uid = getattr(dataset, "by_person_uid", None) or getattr(dataset, "_person_by_uid", None) or {}
    for gl in visible_logs:
        gl_sea = str(gl.get("season") or "").strip()
        if active_roster_only:
            if target_season and gl_sea != target_season:
                continue
        else:
            if season and gl_sea != target_season:
                continue
        gl_oid = (resolve_team_org_id(
            gl.get("team_id"), gl.get("organization_id"), gl.get("club"), resolver=team_lookup
        ) or str(gl.get("team_id") or "")).strip().upper()
        if gl_oid != org_id:
            continue
        uid = str(gl.get("person_uid") or gl.get("player_uid") or "").strip()
        if not uid:
            continue
        if active_uids is not None and uid not in active_uids:
            continue
        gid = str(gl.get("game_id") or "").strip()
        metrics = gl.get("metrics") if isinstance(gl.get("metrics"), Mapping) else {}
        md = dict(metrics)
        rd = dict(gl)
        if _is_dnp_log(rd, md):
            continue

        rec = agg.get(uid)
        if rec is None:
            prec = p_by_uid.get(uid) if isinstance(p_by_uid, Mapping) else None
            pname = str(
                (prec.get("canonical_name") if isinstance(prec, Mapping) else None)
                or gl.get("player_name")
                or uid
            ).strip()
            rec = {
                "person_uid": uid,
                "player_name": pname,
                "gids": set(),
                "sums": {dst: 0.0 for dst, _ in _STAT_KEY_MAP},
                "counts": {dst: 0 for dst, _ in _STAT_KEY_MAP},
            }
            agg[uid] = rec
        if gid:
            if gid in rec["gids"]:
                continue
            rec["gids"].add(gid)
        else:
            rec["gids"].add(f"_anon_{len(rec['gids'])}")

        for dst, key in _STAT_KEY_MAP:
            v = _stat_num(md, rd, key)
            if v is not None:
                rec["sums"][dst] += float(v)
                rec["counts"][dst] += 1

    leaders: List[Dict[str, Any]] = []
    for uid, rec in agg.items():
        gp = len(rec["gids"])
        if gp < effective_min_games:
            continue
        sums = rec["sums"]
        cnts = rec["counts"]

        def _pg(k: str) -> Optional[float]:
            return round(sums[k] / cnts[k], 1) if cnts[k] > 0 else None

        def _tot_int(k: str) -> Optional[int]:
            return int(round(sums[k])) if cnts[k] > 0 else None

        fga = sums["fga"] if cnts["fga"] > 0 else 0.0
        fta = sums["fta"] if cnts["fta"] > 0 else 0.0
        ts_den = 2.0 * (fga + 0.44 * fta)
        efg_pct = (
            round((sums["fgm"] + 0.5 * sums["tpm"]) / fga, 3)
            if cnts["fga"] > 0 and cnts["fgm"] > 0 and fga > 0
            else None
        )
        ts_pct = (
            round(sums["points"] / ts_den, 3)
            if cnts["points"] > 0 and (cnts["fga"] > 0 or cnts["fta"] > 0) and ts_den > 0
            else None
        )
        leaders.append({
            "rank": 0,
            "person_uid": uid,
            "player_name": rec["player_name"],
            "organization_id": org_id,
            "season": target_season,
            "games_played": gp,
            "minutes_per_game": _pg("minutes"),
            "points_per_game": _pg("points"),
            "rebounds_per_game": _pg("rebounds"),
            "assists_per_game": _pg("assists"),
            "steals_per_game": _pg("steals"),
            "blocks_per_game": _pg("blocks"),
            "tpm_per_game": _pg("tpm"),
            "efg_pct": efg_pct,
            "ts_pct": ts_pct,
            "totals": {
                "minutes": round(sums["minutes"], 1) if cnts["minutes"] > 0 else None,
                "points": _tot_int("points"),
                "rebounds": _tot_int("rebounds"),
                "assists": _tot_int("assists"),
                "steals": _tot_int("steals"),
                "blocks": _tot_int("blocks"),
                "fgm": _tot_int("fgm"),
                "fga": _tot_int("fga"),
                "tpm": _tot_int("tpm"),
                "tpa": _tot_int("tpa"),
                "ftm": _tot_int("ftm"),
                "fta": _tot_int("fta"),
            },
        })

    leaders.sort(key=lambda r: _leader_sort_key(r, sort_key))
    leaders = leaders[:eff_limit]
    for idx, r in enumerate(leaders, start=1):
        r["rank"] = idx

    tname_ctx = build_team_names_context(dataset, org_id, season=target_season, standings_rows=getattr(dataset, "club_season_standings", ()) or ())
    club_name = str(
        (tname_ctx.get("display_competition_name") if isinstance(tname_ctx, Mapping) else None)
        or (tname_ctx.get("canonical_name") if isinstance(tname_ctx, Mapping) else None)
        or org_id
    )
    afus = _build_leader_afus(leaders, sort_key, club_name, target_season)
    res = {
        "status": "FOUND" if leaders else "NOT_FOUND",
        "mode": "team_leaders",
        "organization_id": org_id,
        "club_name": club_name,
        "team_names": tname_ctx,
        "season": target_season,
        "sort_by": sort_key,
        "active_roster_only": active_roster_only,
        "min_games": effective_min_games,
        "effective_min_games": effective_min_games,
        "team_completed_games": team_completed_games,
        "count": len(leaders),
        "leaders": leaders,
        "records": leaders,
        "atomic_fact_units": afus,
        "effective_tier": tier,
    }
    return _sanitize_value_for_tier(res, tier)
