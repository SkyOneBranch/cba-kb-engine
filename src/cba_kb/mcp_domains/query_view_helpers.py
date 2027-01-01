"""Team leaders query view helpers for thick_query_views (ENG-298-E1 refactor)."""
from __future__ import annotations
import copy
from collections import defaultdict
from datetime import date as _date
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from ..known_time import parse_as_of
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
from .causal_views import can_reuse_public_materialized_for_tier
from .tier_guardrails import (
    _sanitize_value_for_tier,
    project_public_stat_row,
    stat_visible_to_tier,
)
from .thick_query_views import (
    TEAM_LEADER_SORT_FIELDS, _STAT_KEY_MAP, _active_roster_player_uids, _default_target_season, _is_dnp_log, _leader_sort_key, _resolve_club_org_id, _resolve_strict_cutoff_tuple,
)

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
    _unbounded_materialization: bool = False,
) -> Dict[str, Any]:
    """Compute club leaderboard with active-roster filter, dynamic min_games & multi-metric sorting."""
    sort_key = str(sort_by or "minutes").strip().lower()
    if sort_key not in TEAM_LEADER_SORT_FIELDS:
        raise ValueError(f"Invalid sort_by for team_leaders: {sort_key!r}")
    if not isinstance(active_roster_only, bool):
        raise ValueError(f"Invalid active_roster_only for team_leaders: {active_roster_only!r}")

    team_lookup = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    org_id = _resolve_club_org_id(dataset, club, team_lookup)
    visible_matches = (
        dataset._visible_match_results(tier)
        if hasattr(dataset, "_visible_match_results")
        else [
            mr for mr in (getattr(dataset, "match_results", ()) or ())
            if (type(mr) is dict or isinstance(mr, Mapping)) and stat_visible_to_tier(mr, tier)
        ]
    )
    target_season = str(season or "").strip() or _default_target_season(dataset, visible_matches)
    cutoff_tuple = _resolve_strict_cutoff_tuple(dataset, as_of, as_of_game, visible_matches)

    if _unbounded_materialization:
        eff_limit: Optional[int] = None
    else:
        if limit is None:
            eff_limit = 10
        elif isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 200:
            eff_limit = int(limit)
        else:
            raise ValueError(f"Invalid limit for team_leaders (must be 1..200): {limit!r}")
    is_historical = bool(bypass_materialized or cutoff_tuple is not None)

    # Materialized fast path (unfiltered, strictly non-historical, default active_roster_only & min_games)
    if (
        not is_historical
        and org_id
        and target_season
        and active_roster_only is True
        and min_games is None
        and can_reuse_public_materialized_for_tier(
            dataset, tier, domains=("match_results", "game_logs", "season_stats")
        )
    ):
        mat = getattr(dataset, "materialized_analytics", None)
        if isinstance(mat, Mapping):
            tl_map = mat.get("team_leaders")
            hit_key = f"{org_id}|{target_season}"
            if isinstance(tl_map, Mapping) and hit_key in tl_map:
                cached = copy.deepcopy(tl_map[hit_key])
                rows = list(cached.get("leaders") or [])
                rows.sort(key=lambda r: _leader_sort_key(r, sort_key))
                if eff_limit is not None:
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

    # Causal horizon cutoff already validated & resolved above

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
        active_uids = _active_roster_player_uids(
            dataset,
            org_id,
            target_season,
            visible_logs,
            team_lookup,
            ref_date=cutoff_tuple[0] if cutoff_tuple is not None else None,
        )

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
                "efg_fgm": 0.0,
                "efg_tpm": 0.0,
                "efg_fga": 0.0,
                "efg_n": 0,
                "ts_pts": 0.0,
                "ts_fga": 0.0,
                "ts_fta": 0.0,
                "ts_n": 0,
            }
            agg[uid] = rec
        if gid:
            if gid in rec["gids"]:
                continue
            rec["gids"].add(gid)
        else:
            rec["gids"].add(f"_anon_{len(rec['gids'])}")

        row_vals: Dict[str, Optional[float]] = {}
        for dst, key in _STAT_KEY_MAP:
            v = _stat_num(md, rd, key)
            row_vals[dst] = float(v) if v is not None else None
            if v is not None:
                rec["sums"][dst] += float(v)
                rec["counts"][dst] += 1
        # Joint-component accumulation for advanced ratios (Unknown != 0; Q2-05)
        if row_vals["fgm"] is not None and row_vals["tpm"] is not None and row_vals["fga"] is not None:
            rec["efg_fgm"] += row_vals["fgm"]
            rec["efg_tpm"] += row_vals["tpm"]
            rec["efg_fga"] += row_vals["fga"]
            rec["efg_n"] += 1
        if row_vals["points"] is not None and row_vals["fga"] is not None and row_vals["fta"] is not None:
            rec["ts_pts"] += row_vals["points"]
            rec["ts_fga"] += row_vals["fga"]
            rec["ts_fta"] += row_vals["fta"]
            rec["ts_n"] += 1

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

        efg_pct = (
            round((rec["efg_fgm"] + 0.5 * rec["efg_tpm"]) / rec["efg_fga"], 3)
            if rec["efg_n"] > 0 and rec["efg_fga"] > 0
            else None
        )
        ts_den = 2.0 * (rec["ts_fga"] + 0.44 * rec["ts_fta"])
        ts_pct = (
            round(rec["ts_pts"] / ts_den, 3)
            if rec["ts_n"] > 0 and ts_den > 0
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
    if eff_limit is not None:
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
