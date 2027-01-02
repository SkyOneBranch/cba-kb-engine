"""Tactical attribution, deterministic score-flow analysis & AFU minting (REQ-299 ENG-299-E4).

100% Python stdlib. Reads the 5th read-only SQLite mount (``cbamatch_tactical_index.sqlite3``)
strictly on demand via ``?mode=ro&immutable=1`` with 0 bytes materialized into ``shared_core.tar.gz``.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..refresh_stages.cbamatch_tactical_mount import (
    is_public_tactical_row,
    open_tactical_sqlite_ro,
    pick_col,
    probe_approved_tactical_mount,
    table_cols,
)
from .news_signals_and_facts import build_team_names_context
from .tactical_score_flow_helpers import (
    FORFEIT_OR_NON_FINAL_STATUS,
    NON_ADDITIVE_OVERLAP_WARNING_ZH,
    TACTICAL_METRIC_KEYS,
    _DATE_COLS,
    _GID_COLS,
    _ORG_COLS,
    _TEAM_NAME_COLS,
    _games_table_names,
    _gid_where,
    _metrics_table_name,
    _none_metrics_map,
    _parse_score_process_rows,
    _row_side_norm,
    _to_float_opt,
    _to_int_opt,
    compute_score_flow_analysis,
    mint_tactical_atomic_fact_units,
)
from .tier_guardrails import _sanitize_value_for_tier

__all__ = [
    "FORFEIT_OR_NON_FINAL_STATUS",
    "NON_ADDITIVE_OVERLAP_WARNING_ZH",
    "TACTICAL_METRIC_KEYS",
    "build_game_tactical_attribution",
    "compute_score_flow_analysis",
    "enrich_game_dossier_with_tactical",
    "mint_tactical_atomic_fact_units",
    "query_tactical_game_attribution",
    "query_team_tactical_profile",
]


def _open_tactical_conn(
    dataset: Any, *, tactical_snapshot_dir: Optional[Path | str] = None,
) -> Tuple[Optional[sqlite3.Connection], Dict[str, Any]]:
    probe = probe_approved_tactical_mount(
        instance_dir=getattr(dataset, "_snapshot_dir", None),
        tactical_snapshot_dir=tactical_snapshot_dir or getattr(dataset, "_tactical_snapshot_dir", None),
        shard_dir=getattr(dataset, "_shard_dir", None) or getattr(dataset, "_publication_rights_root", None),
    )
    if not probe.get("tactical_archive_mounted") or not probe.get("tactical_db_path"):
        return None, probe
    try:
        return open_tactical_sqlite_ro(probe["tactical_db_path"]), probe
    except (sqlite3.Error, OSError, ValueError):
        return None, probe


def _extract_metrics_from_row(row: sqlite3.Row, cols: Set[str], *, force_none: bool = False) -> Dict[str, Optional[float]]:
    if force_none:
        return _none_metrics_map()
    return {k: _to_float_opt(pick_col(row, cols, k, "lead_time" if k == "lead_time_seconds" else k)) for k in TACTICAL_METRIC_KEYS}


def _compute_prior_deltas(
    conn: sqlite3.Connection, metrics_tbl: str, tm_cols: Set[str], *, org_id: str, season: str,
    target_date: str, target_gid: str, cur_metrics: Mapping[str, Optional[float]], as_of: Optional[str] = None,
) -> Tuple[Dict[str, Optional[float]], Dict[str, Optional[float]], int, int]:
    org_col = next((c for c in _ORG_COLS if c in tm_cols), None)
    gid_col = next((c for c in _GID_COLS if c in tm_cols), None)
    date_col = next((c for c in _DATE_COLS if c in tm_cols), None)
    if not (org_id and metrics_tbl and org_col and gid_col):
        return _none_metrics_map(), _none_metrics_map(), 0, 0
    where_parts, params = [f"{org_col} = ?"], [org_id]
    if season and "season" in tm_cols:
        where_parts.append("season = ?")
        params.append(season)
    cutoff_ymd = str(as_of or "").strip()[:10]
    prior: List[Tuple[str, str, Dict[str, Optional[float]]]] = []
    for r in conn.execute(f"SELECT * FROM {metrics_tbl} WHERE {' AND '.join(where_parts)}", params).fetchall():
        if not is_public_tactical_row(r, tm_cols):
            continue
        if str(pick_col(r, tm_cols, "data_status", default="AVAILABLE") or "").strip().upper() == FORFEIT_OR_NON_FINAL_STATUS:
            continue
        r_gids = {str(r[c] or "").strip() for c in _GID_COLS if c in tm_cols and r[c]}
        r_gid = str(r[gid_col] or "").strip()
        r_date = str((r[date_col] if date_col else "") or "").strip()[:10]
        if target_gid in r_gids or r_gid == target_gid:
            continue
        if cutoff_ymd and r_date and r_date > cutoff_ymd:
            continue
        if target_date and r_date and (r_date, r_gid) >= (target_date, target_gid):
            continue
        prior.append((r_date, r_gid, _extract_metrics_from_row(r, tm_cols)))
    prior.sort(key=lambda it: (it[0], it[1]))
    last5 = prior[-5:]

    def _delta(sample: Sequence[Tuple[str, str, Dict[str, Optional[float]]]]) -> Dict[str, Optional[float]]:
        out: Dict[str, Optional[float]] = {}
        for k in TACTICAL_METRIC_KEYS:
            cv, vals = cur_metrics.get(k), [m[k] for _, _, m in sample if m.get(k) is not None]
            out[k] = round(float(cv) - (sum(vals) / len(vals)), 4) if (cv is not None and vals) else None
        return out

    return _delta(last5), _delta(prior), len(last5), len(prior)


def _unavailable_tactical_pair(game_id: str, reason: str) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
    ta = {
        "tactical_status": "UNAVAILABLE", "reason": reason, "data_status": "UNAVAILABLE", "game_id": game_id,
        "non_additive_overlap_warning": True, "non_additive_overlap_warning_zh": NON_ADDITIVE_OVERLAP_WARNING_ZH,
        "home": None, "away": None, "home_minus_away": {},
        "vs_last5_delta": {"home": {}, "away": {}}, "vs_season_avg_delta": {"home": {}, "away": {}},
    }
    return ta, compute_score_flow_analysis((), game_id=game_id), []


def build_game_tactical_attribution(
    dataset: Any, game_id: str, *, target_match: Optional[Mapping[str, Any]] = None,
    team_names: Optional[Mapping[str, Any]] = None, tactical_snapshot_dir: Optional[Path | str] = None, as_of: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
    """Direct O(1) read-only SQLite lookup returning (tactical_attribution, score_flow_analysis, afus)."""
    gid = str(game_id or "").strip()
    if not gid:
        return _unavailable_tactical_pair(gid, "MISSING_GAME_ID")
    conn, _ = _open_tactical_conn(dataset, tactical_snapshot_dir=tactical_snapshot_dir)
    if conn is None:
        return _unavailable_tactical_pair(gid, "TACTICAL_ARCHIVE_NOT_MOUNTED")
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        m_row, m_cols = None, set()
        for g_tbl in _games_table_names(tables):
            g_cols = table_cols(conn, g_tbl)
            w_sql, w_p = _gid_where(g_cols, gid)
            cand_m = conn.execute(f"SELECT * FROM {g_tbl} WHERE {w_sql} LIMIT 1", w_p).fetchone()
            if cand_m is not None and is_public_tactical_row(cand_m, g_cols):
                m_row, m_cols = cand_m, g_cols
                break

        metrics_tbl = _metrics_table_name(tables)
        tm_rows, tm_cols = [], set()
        if metrics_tbl is not None:
            tm_cols = table_cols(conn, metrics_tbl)
            w_sql, w_p = _gid_where(tm_cols, gid)
            tm_rows = [r for r in conn.execute(f"SELECT * FROM {metrics_tbl} WHERE {w_sql}", w_p).fetchall() if is_public_tactical_row(r, tm_cols)]

        sp_rows: List[Dict[str, Any]] = []
        if "tactical_score_process" in tables:
            sp_cols = table_cols(conn, "tactical_score_process")
            w_sql, w_p = _gid_where(sp_cols, gid)
            sp_rows = _parse_score_process_rows(conn.execute(f"SELECT * FROM tactical_score_process WHERE {w_sql}", w_p).fetchall(), sp_cols)

        if m_row is None and not tm_rows and not sp_rows:
            return _unavailable_tactical_pair(gid, "GAME_NOT_IN_TACTICAL_ARCHIVE")

        tm = target_match or {}
        season = str((pick_col(m_row, m_cols, "season") if m_row else None) or (pick_col(tm_rows[0], tm_cols, "season") if tm_rows else None) or tm.get("season") or "").strip()
        game_date = str((pick_col(m_row, m_cols, *_DATE_COLS) if m_row else None) or (pick_col(tm_rows[0], tm_cols, *_DATE_COLS) if tm_rows else None) or tm.get("game_date") or "").strip()[:10]
        h_oid = str((pick_col(m_row, m_cols, "home_org_id") if m_row else None) or tm.get("home_org_id") or "").strip()
        a_oid = str((pick_col(m_row, m_cols, "away_org_id") if m_row else None) or tm.get("away_org_id") or "").strip()
        h_name = str((pick_col(m_row, m_cols, "home_team_name", "home_org_name", "home_team") if m_row else None) or tm.get("home_team_name") or h_oid).strip()
        a_name = str((pick_col(m_row, m_cols, "away_team_name", "away_org_name", "away_team") if m_row else None) or tm.get("away_team_name") or a_oid).strip()
        h_score = _to_int_opt(pick_col(m_row, m_cols, "home_score") if (m_row and pick_col(m_row, m_cols, "home_score") is not None) else tm.get("home_score"))
        a_score = _to_int_opt(pick_col(m_row, m_cols, "away_score") if (m_row and pick_col(m_row, m_cols, "away_score") is not None) else tm.get("away_score"))

        raw_statuses = ({str(pick_col(m_row, m_cols, "data_status", default="") or "").strip().upper()} if m_row else set()) | {
            str(pick_col(r, tm_cols, "data_status", default="") or "").strip().upper() for r in tm_rows
        }
        is_forfeit = FORFEIT_OR_NON_FINAL_STATUS in raw_statuses

        home_row = away_row = None
        for r in tm_rows:
            sd, r_oid = _row_side_norm(r, tm_cols), str(pick_col(r, tm_cols, *_ORG_COLS, default="") or "").strip()
            if sd == "home" or (not sd and h_oid and r_oid == h_oid):
                home_row, h_oid = r, h_oid or r_oid
                h_name = h_name or str(pick_col(r, tm_cols, *_TEAM_NAME_COLS, default="") or h_oid).strip()
            elif sd == "away" or (not sd and a_oid and r_oid == a_oid):
                away_row, a_oid = r, a_oid or r_oid
                a_name = a_name or str(pick_col(r, tm_cols, *_TEAM_NAME_COLS, default="") or a_oid).strip()

        h_met = _extract_metrics_from_row(home_row, tm_cols, force_none=is_forfeit) if home_row else _none_metrics_map()
        a_met = _extract_metrics_from_row(away_row, tm_cols, force_none=is_forfeit) if away_row else _none_metrics_map()
        if is_forfeit:
            hma, t_status, d_status = _none_metrics_map(), FORFEIT_OR_NON_FINAL_STATUS, FORFEIT_OR_NON_FINAL_STATUS
            h_v5 = h_vs = a_v5 = a_vs = _none_metrics_map()
            h_n5 = h_ns = a_n5 = a_ns = 0
        else:
            hma = {k: (round(h_met[k] - a_met[k], 4) if (h_met.get(k) is not None and a_met.get(k) is not None) else None) for k in TACTICAL_METRIC_KEYS}
            h_v5, h_vs, h_n5, h_ns = _compute_prior_deltas(conn, metrics_tbl or "", tm_cols, org_id=h_oid, season=season, target_date=game_date, target_gid=gid, cur_metrics=h_met, as_of=as_of)
            a_v5, a_vs, a_n5, a_ns = _compute_prior_deltas(conn, metrics_tbl or "", tm_cols, org_id=a_oid, season=season, target_date=game_date, target_gid=gid, cur_metrics=a_met, as_of=as_of)
            t_status = "AVAILABLE" if (home_row is not None or away_row is not None) else "UNAVAILABLE"
            d_status = "OK" if t_status == "AVAILABLE" else "UNAVAILABLE"

        ta: Dict[str, Any] = {
            "tactical_status": t_status, "data_status": d_status, "game_id": gid, "season": season or None,
            "game_date": game_date or None, "non_additive_overlap_warning": True,
            "non_additive_overlap_warning_zh": NON_ADDITIVE_OVERLAP_WARNING_ZH,
            "home": {"organization_id": h_oid or None, "team_name": h_name or None, "metrics": h_met, "last5_sample_games": h_n5, "season_sample_games": h_ns, "vs_last5_delta": h_v5, "vs_season_avg_delta": h_vs},
            "away": {"organization_id": a_oid or None, "team_name": a_name or None, "metrics": a_met, "last5_sample_games": a_n5, "season_sample_games": a_ns, "vs_last5_delta": a_v5, "vs_season_avg_delta": a_vs},
            "home_minus_away": hma, "vs_last5_delta": {"home": h_v5, "away": a_v5}, "vs_season_avg_delta": {"home": h_vs, "away": a_vs},
        }
        if t_status == "AVAILABLE":
            for k in TACTICAL_METRIC_KEYS:
                ta[k] = {
                    "home": h_met.get(k),
                    "away": a_met.get(k),
                    "home_minus_away": hma.get(k),
                    "vs_last5_delta": h_v5.get(k),
                    "vs_season_avg_delta": h_vs.get(k),
                    "away_vs_last5_delta": a_v5.get(k),
                    "away_vs_season_avg_delta": a_vs.get(k),
                }
        sf = compute_score_flow_analysis(
            () if is_forfeit else sp_rows, game_id=gid, home_score=h_score, away_score=a_score,
            home_team_name=h_name or None, away_team_name=a_name or None, home_org_id=h_oid or None, away_org_id=a_oid or None,
        )
        eff_tn = team_names if team_names is not None else (
            {
                "home": build_team_names_context(dataset, h_oid, season=season or None, match_team_fallback=h_name or None, as_of_date=game_date or None) if h_oid else None,
                "away": build_team_names_context(dataset, a_oid, season=season or None, match_team_fallback=a_name or None, as_of_date=game_date or None) if a_oid else None,
            } if dataset is not None else None
        )
        afus = mint_tactical_atomic_fact_units(dataset, game_id=gid, tactical_attribution=ta, score_flow_analysis=sf, team_names=eff_tn)
        return ta, sf, afus
    finally:
        conn.close()


def enrich_game_dossier_with_tactical(
    dataset: Any, dossier: Dict[str, Any], *, target_match: Optional[Mapping[str, Any]] = None,
    tactical_snapshot_dir: Optional[Path | str] = None, as_of: Optional[str] = None,
) -> Dict[str, Any]:
    """Attach tactical_attribution, score_flow_analysis & tactical AFUs on demand (skipped during MV build)."""
    if getattr(dataset, "_skip_tactical_enrichment", False):
        return dossier
    gid = str(dossier.get("game_id") or "").strip()
    mh = dossier.get("match_header") if isinstance(dossier.get("match_header"), Mapping) else {}
    tm_arg = target_match if target_match is not None else {
        "game_id": gid, "season": mh.get("season"), "game_date": mh.get("match_date"),
        "home_org_id": mh.get("home_org_id"), "away_org_id": mh.get("away_org_id"),
        "home_team_name": mh.get("home_team_name"), "away_team_name": mh.get("away_team_name"),
        "home_score": mh.get("home_score"), "away_score": mh.get("away_score"),
    }
    ta, sf, afus = build_game_tactical_attribution(
        dataset, gid, target_match=tm_arg,
        team_names=dossier.get("team_names") if isinstance(dossier.get("team_names"), Mapping) else None,
        tactical_snapshot_dir=tactical_snapshot_dir, as_of=as_of,
    )
    dossier["tactical_attribution"], dossier["score_flow_analysis"] = ta, sf
    if afus:
        cur = list(dossier.get("atomic_fact_units") or ())
        seen = {(u.get("entity_id"), u.get("metric_family"), u.get("canonical_phrase_zh")) for u in cur if isinstance(u, Mapping)}
        for u in afus:
            k = (u.get("entity_id"), u.get("metric_family"), u.get("canonical_phrase_zh"))
            if k not in seen:
                cur.append(u)
                seen.add(k)
        dossier["atomic_fact_units"] = cur
    return dossier


def query_tactical_game_attribution(
    dataset: Any, arguments: Mapping[str, Any], *, tier: str = "public", tactical_snapshot_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Handler for query_stats_and_games(mode='tactical_game_attribution')."""
    raw_gid = arguments.get("game_id")
    if not raw_gid and isinstance(arguments.get("game_ids"), (list, tuple)) and arguments["game_ids"]:
        raw_gid = arguments["game_ids"][0]
    gid = str(raw_gid or "").strip()
    if not gid:
        raise ValueError("game_id is required for mode='tactical_game_attribution'")
    tm = next((m for m in (getattr(dataset, "match_results", ()) or ()) if isinstance(m, Mapping) and str(m.get("game_id") or "").strip() == gid), None)
    ta, sf, afus = build_game_tactical_attribution(
        dataset, gid, target_match=tm, tactical_snapshot_dir=tactical_snapshot_dir, as_of=str(arguments.get("as_of") or "").strip() or None,
    )
    t_st = str(ta.get("tactical_status") or "UNAVAILABLE")
    return _sanitize_value_for_tier({
        "status": "FOUND" if t_st == "AVAILABLE" else t_st, "mode": "tactical_game_attribution", "game_id": gid,
        "tactical_status": t_st, "tactical_attribution": ta, "score_flow_analysis": sf, "atomic_fact_units": afus,
        "non_additive_overlap_warning": True, "non_additive_overlap_warning_zh": NON_ADDITIVE_OVERLAP_WARNING_ZH, "effective_tier": tier,
    }, tier)


def _resolve_club_oid(dataset: Any, club_q: str, season: Optional[str] = None) -> Optional[str]:
    q = str(club_q or "").strip()
    if not q:
        return None
    if q.upper().startswith("ORG-"):
        return q.upper()
    club_reg = getattr(dataset, "club_registry", None)
    if club_reg is not None:
        r = club_reg.resolve_strict(q, season=season)
        if getattr(r, "is_resolved", False) and getattr(r, "organization_id", None):
            return str(r.organization_id).strip().upper()
    q_low = q.casefold()
    for org in getattr(dataset, "organizations", ()) or ():
        if not isinstance(org, Mapping):
            continue
        oid = str(org.get("organization_id") or "").strip().upper()
        cands = [org.get(k) for k in ("canonical_name", "short_name", "competition_name", "display_competition_name", "corporate_name", "short_tag")] + list(org.get("aliases") or ())
        if any(q_low == str(c).strip().casefold() or q_low in str(c).strip().casefold() for c in cands if c):
            return oid
    return None


def query_team_tactical_profile(
    dataset: Any, arguments: Mapping[str, Any], *, tier: str = "public", tactical_snapshot_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Handler for query_stats_and_games(mode='team_tactical_profile')."""
    club_q = str(arguments.get("club") or "").strip()
    if not club_q:
        raise ValueError("club is required for mode='team_tactical_profile'")
    season_q = str(arguments.get("season") or "").strip() or None
    win_raw = arguments.get("window_games")
    window_n = int(win_raw) if isinstance(win_raw, int) and not isinstance(win_raw, bool) and win_raw >= 1 else 5
    cutoff_ymd = str(arguments.get("as_of") or arguments.get("date_to") or "").strip()[:10]
    oid = _resolve_club_oid(dataset, club_q, season=season_q)
    tn_ctx = build_team_names_context(dataset, oid, season=season_q) if oid else None
    t_name = (tn_ctx.get("competition_name") if isinstance(tn_ctx, Mapping) else None) or club_q
    base_empty = {
        "mode": "team_tactical_profile", "organization_id": oid, "team_name": t_name, "team_names": tn_ctx,
        "season": season_q, "tactical_status": "UNAVAILABLE", "games_sampled": 0, "window_games": window_n,
        "season_avg": _none_metrics_map(), "last_n_avg": _none_metrics_map(), "last_n_vs_season_delta": _none_metrics_map(),
        "non_additive_overlap_warning": True, "non_additive_overlap_warning_zh": NON_ADDITIVE_OVERLAP_WARNING_ZH,
        "recent_games": [], "effective_tier": tier,
    }
    conn, _ = _open_tactical_conn(dataset, tactical_snapshot_dir=tactical_snapshot_dir)
    if conn is None or not oid:
        return _sanitize_value_for_tier({"status": "UNAVAILABLE" if conn is None else "NOT_FOUND", **base_empty}, tier)
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        metrics_tbl = _metrics_table_name(tables)
        if metrics_tbl is None:
            return _sanitize_value_for_tier({"status": "NOT_FOUND", **base_empty}, tier)
        tm_cols = table_cols(conn, metrics_tbl)
        org_col = next((c for c in _ORG_COLS if c in tm_cols), "organization_id")
        gid_col = next((c for c in _GID_COLS if c in tm_cols), "game_id")
        date_col = next((c for c in _DATE_COLS if c in tm_cols), None)
        where_parts, params = [f"{org_col} = ?"], [oid]
        if season_q and "season" in tm_cols:
            where_parts.append("season = ?")
            params.append(season_q)
        valid_games: List[Dict[str, Any]] = []
        for r in conn.execute(f"SELECT * FROM {metrics_tbl} WHERE {' AND '.join(where_parts)}", params).fetchall():
            if not is_public_tactical_row(r, tm_cols):
                continue
            if str(pick_col(r, tm_cols, "data_status", default="AVAILABLE") or "").strip().upper() == FORFEIT_OR_NON_FINAL_STATUS:
                continue
            gd = str((r[date_col] if date_col else "") or "").strip()[:10]
            if cutoff_ymd and gd and gd > cutoff_ymd:
                continue
            valid_games.append({
                "game_id": str(r[gid_col] or "").strip(), "game_date": gd,
                "season": str(pick_col(r, tm_cols, "season", default="") or "").strip(),
                "side": _row_side_norm(r, tm_cols) or None, "metrics": _extract_metrics_from_row(r, tm_cols),
            })
        valid_games.sort(key=lambda g: (g["game_date"], g["game_id"]))
        if not valid_games:
            return _sanitize_value_for_tier({"status": "NOT_FOUND", **base_empty}, tier)
        last_n = valid_games[-window_n:]
        avg_of = lambda items: {
            k: (round(sum(vals) / len(vals), 4) if (vals := [it["metrics"][k] for it in items if it["metrics"].get(k) is not None]) else None)
            for k in TACTICAL_METRIC_KEYS
        }
        sea_avg, ln_avg = avg_of(valid_games), avg_of(last_n)
        deltas = {k: (round(ln_avg[k] - sea_avg[k], 4) if (ln_avg[k] is not None and sea_avg[k] is not None) else None) for k in TACTICAL_METRIC_KEYS}
        return _sanitize_value_for_tier({
            **base_empty, "status": "FOUND", "season": season_q or (valid_games[-1]["season"] or None),
            "tactical_status": "AVAILABLE", "games_sampled": len(valid_games), "window_games": len(last_n),
            "season_avg": sea_avg, "last_n_avg": ln_avg, "last_n_vs_season_delta": deltas, "recent_games": list(reversed(last_n)),
        }, tier)
    finally:
        conn.close()
