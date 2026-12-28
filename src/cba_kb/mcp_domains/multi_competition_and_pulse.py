"""Multi-competition Round 4 SQLite queries, cross-stage trajectories & fan_pulse isolation (REQ-296 E2/E3).

100% Python stdlib. Enforces read-only immutable SQLite access via ``cbanet_multi_mount``,
4-tier All-Age Sports Data Parity (``YOUTH_U_SERIES`` & ``SDZQ`` as ``PUBLIC_FACTUAL_STATS``),
Homonym Isolation (``needs_human_disambiguation`` -> split trajectories, no aggregation),
fail-closed historical ``as_of`` / ``as_of_game`` isolation, and Fan Pulse Epistemic Isolation.
"""
from __future__ import annotations

import copy, json, sqlite3
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from ..refresh_stages.cbanet_multi_mount import (
    CANONICAL_CBANET_SUBSYSTEMS, FAN_PULSE_EPISTEMIC_STATUS, FAN_PULSE_EVIDENCE_GRADE,
    RIGHTS_PUBLIC_FACTUAL_STATS, load_fan_pulse_rows, normalize_cbanet_subsystem,
    open_cbanet_sqlite_ro, pick_col, probe_approved_cbanet_mount, table_cols,
)
from .cbanet_cutoff_helpers import (
    MATCH_TS_KEYS, UPCOMING_STATUSES, YMD_RE, agg_within_cutoff, col_s as _col_s,
    extract_cbanet_cutoff, find_cbanet_match_row, fp_within_cutoff, gap_reason,
    json_dict as _json_dict, json_dict_list as _json_dict_list, json_str_list as _json_str_list,
    lookup_cbanet_game_bound, match_within_cutoff, norm_counts as _norm_counts,
    norm_key as _norm_key, norm_match_row as _norm_match_row, norm_stat_row as _norm_stat_row,
    norm_sub as _norm_sub, not_found_game_dossier, not_found_person_dossier, row_ts_dict,
    s_strip as _s, safe_bool as _safe_bool, safe_float as _safe_float, safe_int as _safe_int,
    season_match as _season_match, seg_within_cutoff, slate_meta as _slate_meta,
    table_names as _table_names, team_match as _team_match,
)

__all__ = [
    "CANONICAL_CBANET_SUBSYSTEMS", "build_cbanet_game_dossier", "build_cbanet_person_dossier",
    "enrich_kb_status_with_cbanet_and_pulse", "get_cbanet_archive_context",
    "get_cbanet_healthz_fields", "get_game_fan_pulse_summary",
    "get_person_recent_fan_pulse", "lookup_person_cross_trajectories",
    "normalize_competition_scope", "query_cbanet_stats_and_games", "resolve_cbanet_as_of_game",
]

_HUMAN_BRIDGE_STATUSES = frozenset({"LINK_APPROVED_HUMAN", "APPROVED_HUMAN"})


def normalize_competition_scope(competition_scope: Any = None, subsystem: Any = None) -> str:
    """Normalize competition_scope/subsystem aliases to canonical token (default 'CBA')."""
    rs, rb = _s(competition_scope), _s(subsystem)
    chosen = rs if (rs and rs.upper() not in ("CBA", "CBA_5V5")) else (rb or rs)
    if not chosen:
        return "CBA"
    if (norm := normalize_cbanet_subsystem(chosen)) is not None:
        return norm
    up = chosen.upper().replace("-", "_").replace(" ", "_")
    if up in ("CBA", "CBA_5V5"):
        return "CBA"
    if up in ("ALL", "MULTI", "ALL_NON_CBA", "NON_CBA"):
        return "ALL"
    raise ValueError(f"Unsupported competition_scope/subsystem: {chosen!r}")


def _extract_db_path(ctx: Mapping[str, Any]) -> Optional[Path]:
    for k in ("cbanet_db_path", "db_path", "sqlite_path"):
        if raw := _s(ctx.get(k)):
            return Path(raw)
    return (Path(cdir) / "cbanet_non_cba_index.sqlite3") if (cdir := _s(ctx.get("cbanet_dir"))) else None


def _probe_for_dataset(dataset: Any, cbanet_snapshot_dir: Optional[Path | str] = None) -> Dict[str, Any]:
    return probe_approved_cbanet_mount(
        instance_dir=getattr(dataset, "_snapshot_dir", None),
        cbanet_snapshot_dir=cbanet_snapshot_dir or getattr(dataset, "_cbanet_snapshot_dir", None),
        shard_dir=getattr(dataset, "_shard_dir", None),
    )


def _build_ctx_from_map(src: Mapping[str, Any], *, fallback_db: Any = None) -> Dict[str, Any]:
    m = bool(src.get("mounted") or src.get("cbanet_archive_mounted"))
    return {
        **src, "mounted": m, "cbanet_archive_mounted": m,
        "cbanet_manifest_sha256": (src.get("cbanet_manifest_sha256") or src.get("manifest_sha256")) if m else None,
        "cbanet_subsystem_match_counts": _norm_counts(src.get("cbanet_subsystem_match_counts") or src.get("subsystem_match_counts") or src.get("subsystem_counts")) if m else {},
        "cbanet_cross_person_trajectory_count": int(src.get("cbanet_cross_person_trajectory_count") or src.get("cross_person_trajectory_count") or 0) if m else 0,
        "cbanet_db_path": src.get("cbanet_db_path") or src.get("db_path") or fallback_db,
    }


def get_cbanet_archive_context(dataset: Any, *, cbanet_snapshot_dir: Optional[Path | str] = None) -> Dict[str, Any]:
    """Return Round 4 cbanet_archive mount metadata from materialized views, checkpoint, or live probe."""
    if cbanet_snapshot_dir is None:
        mat = getattr(dataset, "materialized_analytics", None)
        if isinstance(mat, Mapping) and isinstance(mat.get("cbanet_archive"), Mapping):
            return _build_ctx_from_map(mat["cbanet_archive"])
        if isinstance(cached := getattr(dataset, "_live_cbanet_archive_cache", None), Mapping):
            return dict(cached)
    probe, cp = _probe_for_dataset(dataset, cbanet_snapshot_dir), getattr(dataset, "operational_checkpoint", None)
    use_cp = not probe.get("cbanet_archive_mounted") and cbanet_snapshot_dir is None and isinstance(cp, Mapping) and cp.get("cbanet_archive_mounted")
    ctx = _build_ctx_from_map(cp, fallback_db=probe.get("cbanet_db_path")) if use_cp else _build_ctx_from_map(probe)
    if cbanet_snapshot_dir is None:
        try:
            setattr(dataset, "_live_cbanet_archive_cache", ctx)
        except Exception:
            pass
    return ctx


def _open_cbanet_conn(dataset: Any, *, cbanet_snapshot_dir: Optional[Path | str] = None) -> Tuple[Optional[sqlite3.Connection], Dict[str, Any]]:
    ctx = get_cbanet_archive_context(dataset, cbanet_snapshot_dir=cbanet_snapshot_dir)
    if not ctx.get("cbanet_archive_mounted"):
        return None, ctx
    db_path = _extract_db_path(ctx)
    if db_path is None or not db_path.is_file():
        raw_p = (p := _probe_for_dataset(dataset, cbanet_snapshot_dir)).get("cbanet_db_path") or p.get("db_path")
        db_path = Path(str(raw_p)) if raw_p else None
    try:
        return (open_cbanet_sqlite_ro(db_path), ctx) if db_path is not None else (None, ctx)
    except (sqlite3.Error, OSError, ValueError):
        return None, ctx


def resolve_cbanet_as_of_game(
    dataset: Any, as_of_game: Any, *, subsystem: Any = None, cbanet_snapshot_dir: Optional[Path | str] = None,
) -> Optional[Tuple[str, str]]:
    """Resolve a mounted Round 4 game_id to (YYYY-MM-DD, game_id) for as_of_game cutoff."""
    if not (gid := _s(as_of_game)):
        return None
    sub_f = normalize_competition_scope(None, subsystem) if _s(subsystem) else "ALL"
    conn, _ = _open_cbanet_conn(dataset, cbanet_snapshot_dir=cbanet_snapshot_dir)
    if conn is None:
        return None
    try:
        hit, _ = find_cbanet_match_row(conn, _table_names(conn), gid, sub_f)
        if hit and YMD_RE.match(gd := hit["game_date"]):
            try:
                date.fromisoformat(gd)
                return (gd, gid)
            except ValueError:
                return None
        return None
    finally:
        conn.close()


def _extract_cutoff(dataset: Any, *, as_of: Any = None, as_of_game: Any = None, cbanet_snapshot_dir: Optional[Path | str] = None) -> Optional[Dict[str, Any]]:
    return extract_cbanet_cutoff(
        dataset, as_of=as_of, as_of_game=as_of_game,
        resolve_fallback=lambda gid: resolve_cbanet_as_of_game(dataset, gid, cbanet_snapshot_dir=cbanet_snapshot_dir),
    )


def query_cbanet_stats_and_games(dataset: Any, arguments: Mapping[str, Any], *, tier: str = "public", cbanet_snapshot_dir: Optional[Path | str] = None) -> Dict[str, Any]:
    """Query Round 4 non-CBA subsystems (WCBA/NBL/SDZQ/YOUTH_U_SERIES/3X3/ALL) with 4-tier all-age parity."""
    mode, scope = _s(arguments.get("mode") or "matches"), normalize_competition_scope(arguments.get("competition_scope"), arguments.get("subsystem"))
    cut = _extract_cutoff(dataset, as_of=arguments.get("as_of"), as_of_game=arguments.get("as_of_game"), cbanet_snapshot_dir=cbanet_snapshot_dir)
    season_q, club_q = _s(arguments.get("season")), _s(arguments.get("club") or arguments.get("team"))
    name_q, puid_q = _s(arguments.get("name")), _s(arguments.get("person_uid"))
    if puid_q and not name_q and isinstance(p_rec := (getattr(dataset, "by_person_uid", None) or {}).get(puid_q), Mapping) and p_rec.get("canonical_name"):
        name_q = _s(p_rec["canonical_name"])
    status_q, scope_q, phase_q = _s(arguments.get("status")).upper(), _s(arguments.get("scope")).lower(), _s(arguments.get("match_type"))
    single_date = _s(arguments.get("date") or arguments.get("active_on_date"))[:10]
    d_from, d_to = _s(arguments.get("date_from"))[:10], _s(arguments.get("date_to"))[:10]
    if mode == "daily_slate":
        eff_from = max(d_from, single_date) if (d_from and single_date) else (single_date or d_from)
        eff_to = min(d_to, single_date) if (d_to and single_date) else (single_date or d_to)
        slate_date = single_date or (d_from if d_from and d_from == d_to else "")
    else:
        eff_from, eff_to, slate_date = d_from, d_to, ""
    sort_by, min_games, limit = _s(arguments.get("sort_by")), arguments.get("min_games"), arguments.get("limit")
    eff_limit = int(limit) if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else None
    rows, excluded = [], False
    conn, _ctx = _open_cbanet_conn(dataset, cbanet_snapshot_dir=cbanet_snapshot_dir)
    if conn is None:
        unm: Dict[str, Any] = {
            "status": "UNMOUNTED", "mode": mode, "competition_scope": scope, "subsystem": scope, "cbanet_archive_mounted": False,
            "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "all_age_parity": True, "count": 0, "total_count": 0, "rows": [], "records": [], mode: [], "effective_tier": tier,
        }
        return {**unm, **_slate_meta(slate_date, eff_from, eff_to, [])} if mode == "daily_slate" else unm
    try:
        tables = _table_names(conn)
        if mode in ("matches", "daily_slate") and "cbanet_matches" in tables and not (eff_from and eff_to and eff_from > eff_to):
            cols, game_bound = table_cols(conn, "cbanet_matches"), lookup_cbanet_game_bound(conn, tables, cut)
            for raw in conn.execute("SELECT * FROM cbanet_matches").fetchall():
                it = _norm_match_row(raw, cols)
                if (scope != "ALL" and it["subsystem"] != scope) or not _season_match(season_q, it["season_year"]) or not _team_match(club_q, it["home_team_name"], it["away_team_name"], it["home_team_id"], it["away_team_id"]):
                    continue
                if (phase_q and _norm_key(phase_q) not in _norm_key(it["phase"])) or (status_q and it["status"] != status_q) or (scope_q == "completed" and it["status"] != "FINAL") or (scope_q == "upcoming" and it["status"] not in UPCOMING_STATUSES):
                    continue
                gdate = it["game_date"]
                if (eff_from and (not gdate or gdate < eff_from)) or (eff_to and (not gdate or gdate > eff_to)):
                    continue
                if cut is not None and not match_within_cutoff(it, cut, game_bound, row_ts_dict(raw, cols, MATCH_TS_KEYS)):
                    excluded = True; continue
                rows.append(it)
            if mode == "daily_slate" and not eff_from and not eff_to and rows and (slate_date := max((r["game_date"] for r in rows if r["game_date"]), default="")):
                eff_from, eff_to, rows = slate_date, slate_date, [r for r in rows if r["game_date"] == slate_date]
            rows.sort(key=lambda r: (r["game_date"], r["game_time"] or "", r["game_id"]), reverse=not (scope_q == "upcoming" or status_q in UPCOMING_STATUSES))
        elif mode == "standings" and "cbanet_standings" in tables:
            cols = table_cols(conn, "cbanet_standings")
            for raw in conn.execute("SELECT * FROM cbanet_standings").fetchall():
                sub, sea, tname = _norm_sub(pick_col(raw, cols, "subsystem", default="")), _col_s(raw, cols, "season_year", "season_id", "season"), _col_s(raw, cols, "team_name", "club")
                if (scope != "ALL" and sub != scope) or not _season_match(season_q, sea) or not _team_match(club_q, tname):
                    continue
                meta = _json_dict(pick_col(raw, cols, "standings_json", "rankings"))
                if cut is not None and not agg_within_cutoff(sea, cut, row_ts_dict(raw, cols), meta):
                    excluded = True; continue
                rows.append({
                    "subsystem": sub, "competition_scope": sub, "competition_id": _col_s(raw, cols, "competition_id", "submatch_entity_id", "match_name"),
                    "season_year": sea, "season": sea, "team_name": tname, "rank": _safe_int(pick_col(raw, cols, "rank")),
                    "wins": _safe_int(pick_col(raw, cols, "wins", default=0), 0), "losses": _safe_int(pick_col(raw, cols, "losses", default=0), 0),
                    "points": _safe_float(pick_col(raw, cols, "points", "win_pct", default=0.0)), "standings_meta": meta,
                    "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "visibility": "public",
                })
            rows.sort(key=lambda r: (r["rank"] is None, r["rank"] if r["rank"] is not None else 999999, -(r["wins"] or 0), r["team_name"]))
        elif mode in ("season_stats", "team_leaders") and "cbanet_player_season_stats" in tables:
            cols = table_cols(conn, "cbanet_player_season_stats")
            for raw in conn.execute("SELECT * FROM cbanet_player_season_stats").fetchall():
                it = _norm_stat_row(raw, cols)
                if (scope != "ALL" and it["subsystem"] != scope) or not _season_match(season_q, it["season_year"]) or not _team_match(club_q, it["team_name"]):
                    continue
                if (name_q and _norm_key(name_q) not in _norm_key(it["player_name"])) or (puid_q and not name_q and puid_q != it["player_entity_id"]):
                    continue
                if isinstance(min_games, int) and not isinstance(min_games, bool) and it["games"] < min_games:
                    continue
                if cut is not None and not agg_within_cutoff(it["season_year"], cut, row_ts_dict(raw, cols), it["stats"]):
                    excluded = True; continue
                rows.append(it)
            sf = {"points": "ppg", "rebounds": "rpg", "assists": "apg", "steals": "spg", "blocks": "bpg"}.get(sort_by, sort_by)
            rows.sort(key=(lambda r: (-float(r[sf]), r["player_name"], r["season_year"])) if sf in ("ppg", "rpg", "apg", "spg", "bpg") else (lambda r: (r["season_year"], float(r["ppg"]), r["player_name"])), reverse=sf not in ("ppg", "rpg", "apg", "spg", "bpg"))
    finally:
        conn.close()
    total_count, rows = len(rows), (rows[:eff_limit] if eff_limit is not None else rows)
    out: Dict[str, Any] = {
        "status": "FOUND" if rows else "NOT_FOUND", "mode": mode, "competition_scope": scope, "subsystem": scope,
        "cbanet_archive_mounted": True, "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "all_age_parity": True,
        "count": len(rows), "total_count": total_count, "rows": rows, "records": rows, "effective_tier": tier,
    }
    if cut is not None:
        out["effective_as_of"] = cut["effective_as_of"]
        if not rows and (mode in ("season_stats", "standings", "team_leaders") or excluded):
            out["historical_data_gap"], out["historical_data_gap_reason"] = True, gap_reason(mode, cut)
    if mode in ("matches", "standings", "season_stats"):
        out[mode] = rows
    elif mode == "daily_slate":
        out.update(_slate_meta(slate_date, eff_from, eff_to, rows))
    elif mode == "team_leaders":
        out["season_stats"], out["leaders"] = rows, rows
    return out


def _query_trajectories(
    conn: sqlite3.Connection, *, puid: str, norm_name: str, tables: Optional[Set[str]] = None,
    cut: Optional[Dict[str, Any]] = None, gap_flag: Optional[List[bool]] = None,
) -> List[Dict[str, Any]]:
    tbls = _table_names(conn) if tables is None else tables
    if "cbanet_cross_person_trajectories" not in tbls:
        return []
    curated_links: Dict[str, Tuple[str, str, List[str]]] = {}
    if "curated_cbanet_person_links" in tbls:
        l_cols = table_cols(conn, "curated_cbanet_person_links")
        for lr in conn.execute("SELECT * FROM curated_cbanet_person_links").fetchall():
            if _safe_bool(pick_col(lr, l_cols, "is_revoked", "revoked", default=0)):
                continue
            ck, luid, lst = _col_s(lr, l_cols, "candidate_key"), _col_s(lr, l_cols, "person_uid", "target_person_uid"), _col_s(lr, l_cols, "link_status", "status").upper()
            if ck and luid:
                beids = _json_str_list(pick_col(lr, l_cols, "observed_entity_ids", "observed_entity_ids_json")) if lst in _HUMAN_BRIDGE_STATUSES else []
                if lst in _HUMAN_BRIDGE_STATUSES and (e1 := _col_s(lr, l_cols, "player_entity_id", "entity_id")):
                    beids.append(e1)
                curated_links[ck] = (luid, lst, beids)
    t_cols = table_cols(conn, "cbanet_cross_person_trajectories")
    uid_hits, name_hits = [], []
    for row in conn.execute("SELECT * FROM cbanet_cross_person_trajectories").fetchall():
        ck, r_name = _col_s(row, t_cols, "candidate_key"), _col_s(row, t_cols, "normalized_name", "player_name")
        r_uid, r_lst, bridged_eids = _col_s(row, t_cols, "person_uid", "linked_person_uid"), _col_s(row, t_cols, "link_status").upper(), []
        if ck in curated_links:
            r_uid, r_lst, bridged_eids = curated_links[ck]
        by_uid, by_name = bool(puid and (r_uid == puid or ck == puid)), bool(norm_name and _norm_key(r_name) == norm_name)
        if not (by_uid or by_name):
            continue
        norm_subs = [ns for s in _json_str_list(pick_col(row, t_cols, "subsystems", "subsystems_json")) if (ns := _norm_sub(s))]
        norm_trajs: List[Dict[str, Any]] = []
        for sc in _json_dict_list(pick_col(row, t_cols, "trajectories", "trajectories_json")):
            seg = {**sc, "subsystem": _norm_sub(sc["subsystem"])} if "subsystem" in sc else dict(sc)
            if not seg.get("competition_name") and seg.get("competition_label"): seg["competition_name"] = seg["competition_label"]
            if not seg.get("season") and seg.get("season_year"): seg["season"] = seg["season_year"]
            if seg.get("games_played") is None and seg.get("games") is not None: seg["games_played"] = seg["games"]
            norm_trajs.append(seg)
        if not norm_subs and norm_trajs:
            norm_subs = list(dict.fromkeys(ns for sc in norm_trajs if (ns := _norm_sub(sc.get("subsystem")))))
        if cut is not None:
            rts = row_ts_dict(row, t_cols)
            if norm_trajs:
                kept = [sc for sc in norm_trajs if seg_within_cutoff(sc, cut, rts)]
                if len(kept) < len(norm_trajs) and gap_flag is not None:
                    gap_flag[0] = True
                if not kept:
                    continue
                norm_trajs, norm_subs = kept, list(dict.fromkeys(ns for sc in kept if (ns := _norm_sub(sc.get("subsystem")))))
            elif not agg_within_cutoff(_col_s(row, t_cols, "season_year", "season"), cut, rts):
                if gap_flag is not None:
                    gap_flag[0] = True
                continue
        reasons = _json_str_list(pick_col(row, t_cols, "disambiguation_reasons", "disambiguation_reasons_json"))
        eids = list(dict.fromkeys([*_json_str_list(pick_col(row, t_cols, "observed_entity_ids", "observed_entity_ids_json")), *bridged_eids]))
        needs_disamb = bool(_safe_bool(pick_col(row, t_cols, "needs_human_disambiguation", default=0)) and not (r_uid and r_lst in _HUMAN_BRIDGE_STATUSES))
        entry: Dict[str, Any] = {
            "candidate_key": ck, "normalized_name": r_name, "subsystems": norm_subs,
            "subsystem_count": len(set(norm_subs)) if cut is not None else max(_safe_int(pick_col(row, t_cols, "subsystem_count", default=len(set(norm_subs))), len(set(norm_subs))) or 0, len(set(norm_subs))),
            "competition_count": len(norm_trajs) if cut is not None else (_safe_int(pick_col(row, t_cols, "competition_count", default=len(norm_trajs)), len(norm_trajs)) or 0),
            "observed_entity_ids": eids, "needs_human_disambiguation": needs_disamb, "disambiguation_required": needs_disamb,
            "disambiguation_reasons": reasons, "linked_person_uid": r_uid or None,
            "aggregated_totals_allowed": not needs_disamb, "trajectories": norm_trajs,
            "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "visibility": "public",
        }
        if not needs_disamb and norm_trajs:
            entry["subsystem"] = " / ".join(norm_subs)
            for ak in ("competition_name", "team_name", "season"):
                entry[ak] = " → ".join(dict.fromkeys(_s(sc.get(ak)) for sc in norm_trajs if _s(sc.get(ak))))
        if bdate := _col_s(row, t_cols, "birth_date"):
            entry["birth_date"] = bdate
        (uid_hits if by_uid else name_hits).append(entry)
    return uid_hits if uid_hits else name_hits


def lookup_person_cross_trajectories(
    dataset: Any, *, person_uid: Optional[str] = None, name: Optional[str] = None,
    cbanet_snapshot_dir: Optional[Path | str] = None, as_of: Any = None,
) -> List[Dict[str, Any]]:
    """Lookup cross-competition progression trajectories with homonym isolation & all-age parity."""
    puid, norm_name = str(person_uid or "").strip(), _norm_key(name)
    if not puid and not norm_name:
        return []
    cut = _extract_cutoff(dataset, as_of=as_of, cbanet_snapshot_dir=cbanet_snapshot_dir)
    conn, _ctx = _open_cbanet_conn(dataset, cbanet_snapshot_dir=cbanet_snapshot_dir)
    if conn is None:
        return []
    try:
        return _query_trajectories(conn, puid=puid, norm_name=norm_name, cut=cut)
    finally:
        conn.close()


def build_cbanet_game_dossier(
    dataset: Any, game_id: str, *, effective_recipient_tier: str = "public",
    cbanet_snapshot_dir: Optional[Path | str] = None, as_of: Any = None, as_of_game: Any = None,
) -> Optional[Dict[str, Any]]:
    """Read-only Round 4 fallback game dossier when game_id is not in CBA hot matches."""
    if not (gid := str(game_id or "").strip()):
        return None
    cut = _extract_cutoff(dataset, as_of=as_of, as_of_game=as_of_game, cbanet_snapshot_dir=cbanet_snapshot_dir)
    hit, hit_ts, game_bound = None, None, None
    conn, _ctx = _open_cbanet_conn(dataset, cbanet_snapshot_dir=cbanet_snapshot_dir)
    if conn is None:
        return None
    try:
        tables = _table_names(conn)
        hit, hit_ts = find_cbanet_match_row(conn, tables, gid)
        if hit is not None:
            game_bound = lookup_cbanet_game_bound(conn, tables, cut)
    finally:
        conn.close()
    if hit is None:
        return None
    from .. import __version__
    if cut is not None and not match_within_cutoff(hit, cut, game_bound, hit_ts):
        return not_found_game_dossier(__version__, gid, effective_recipient_tier, cut)
    return {
        "tool": "get_game_dossier", "version": __version__, "found": True, "recipient_tier": effective_recipient_tier,
        "game_id": gid, "competition_scope": hit["subsystem"], "subsystem": hit["subsystem"],
        "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "all_age_parity": True,
        "match_header": {
            "game_id": hit["game_id"], "season": hit["season_year"], "phase": hit["phase"], "match_date": hit["game_date"],
            "status": hit["status"], "home_team_name": hit["home_team_name"], "home_score": hit["home_score"],
            "away_team_name": hit["away_team_name"], "away_score": hit["away_score"],
            "boxscore_quality": hit["boxscore_quality"], "competition_name": hit["competition_name"],
        },
        "fan_pulse_summary": get_game_fan_pulse_summary(dataset, gid, as_of=as_of), "linked_content": [], "atomic_fact_units": [],
    }


def build_cbanet_person_dossier(
    dataset: Any, *, name: Optional[str] = None, person_uid: Optional[str] = None,
    recipient_tier: str = "public", cbanet_snapshot_dir: Optional[Path | str] = None, as_of: Any = None,
) -> Optional[Dict[str, Any]]:
    """Read-only Round 4 fallback person dossier for pure non-CBA athletes (4-tier All-Age Parity)."""
    raw_name, raw_uid = _s(name), _s(person_uid)
    nkey = _norm_key(raw_name)
    if not nkey and not raw_uid:
        return None
    cut = _extract_cutoff(dataset, as_of=as_of, cbanet_snapshot_dir=cbanet_snapshot_dir)
    trajs, stats_rows, gap_flag = [], [], [False]
    conn, _ctx = _open_cbanet_conn(dataset, cbanet_snapshot_dir=cbanet_snapshot_dir)
    if conn is None:
        return None
    try:
        tables = _table_names(conn)
        trajs = _query_trajectories(conn, puid=raw_uid, norm_name="" if raw_uid else nkey, tables=tables, cut=cut, gap_flag=gap_flag)
        traj_eids = {e for t in trajs for e in (t.get("observed_entity_ids") or ()) if e}
        traj_nkeys = {_norm_key(t.get("normalized_name")) for t in trajs if t.get("normalized_name")}
        if "cbanet_player_season_stats" in tables:
            cols = table_cols(conn, "cbanet_player_season_stats")
            for raw in conn.execute("SELECT * FROM cbanet_player_season_stats").fetchall():
                it = _norm_stat_row(raw, cols)
                eid, pk = it["player_entity_id"], _norm_key(it["player_name"])
                if (eid == raw_uid or eid in traj_eids) if raw_uid else ((nkey and pk == nkey) or (eid in traj_eids) or (pk and pk in traj_nkeys)):
                    if cut is not None and not agg_within_cutoff(it["season_year"], cut, row_ts_dict(raw, cols), it["stats"]):
                        gap_flag[0] = True; continue
                    stats_rows.append(it)
        if not trajs and stats_rows and stats_rows[0].get("player_name"):
            fb_trajs = _query_trajectories(conn, puid="", norm_name=_norm_key(stats_rows[0]["player_name"]), tables=tables, cut=cut, gap_flag=gap_flag)
            trajs = [t for t in fb_trajs if raw_uid in (t.get("observed_entity_ids") or ())] if raw_uid else fb_trajs
    finally:
        conn.close()
    if not trajs and not stats_rows:
        return not_found_person_dossier(raw_name or raw_uid, recipient_tier, cut) if (cut is not None and gap_flag[0]) else None
    stats_rows.sort(key=lambda r: (r["season_year"], float(r["ppg"]), r["player_name"]), reverse=True)
    disamb_req = any(bool(t.get("disambiguation_required")) for t in trajs)
    for t in trajs:
        c_eids = set(t.get("observed_entity_ids") or ())
        c_stats = [r for r in stats_rows if r.get("player_entity_id") in c_eids] if c_eids else []
        if c_bdate := (t.get("birth_date") or next((r["birth_date"] for r in c_stats if r.get("birth_date")), None)):
            t["birth_date"] = c_bdate
        if disamb_req:
            t["season_stats"] = c_stats
    canon_name = _s(next((s for s in [*(t.get("normalized_name") for t in trajs), *(r.get("player_name") for r in stats_rows), raw_name, raw_uid] if _s(s)), raw_name or raw_uid))
    bdate_vals = list(dict.fromkeys(b for b in [*(t.get("birth_date") for t in trajs), *(r.get("birth_date") for r in stats_rows)] if isinstance(b, str) and b.strip()))
    stat_eids = {r["player_entity_id"] for r in stats_rows if r.get("player_entity_id")}
    if raw_uid:
        birth_date = trajs[0].get("birth_date") if len(trajs) == 1 else (None if len(trajs) > 1 else (bdate_vals[0] if len(bdate_vals) == 1 else None))
    elif disamb_req or len(trajs) > 1 or (not trajs and len(stat_eids) > 1):
        birth_date = None
    else:
        birth_date = (trajs[0].get("birth_date") if trajs else None) or (bdate_vals[0] if len(bdate_vals) == 1 else None)
    subsystems = list(dict.fromkeys([*(s for t in trajs for s in (t.get("subsystems") or ()) if s), *(r["subsystem"] for r in stats_rows if r.get("subsystem"))]))
    cand_keys = list(dict.fromkeys(t["candidate_key"] for t in trajs if t.get("candidate_key")))
    out: Dict[str, Any] = {
        "status": "OK", "not_found": False, "source": "cbanet_non_cba_archive", "recipient_tier": recipient_tier,
        "effective_tier": recipient_tier, "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "all_age_parity": True,
        "person": {"canonical_name": canon_name, "birth_date": birth_date, "subsystems": subsystems, "candidate_keys": cand_keys},
        "cross_competition_trajectories": trajs, "cbanet_season_stats": stats_rows,
        "disambiguation_required": disamb_req, "aggregated_totals_allowed": not disamb_req,
        "recent_fan_pulse": get_person_recent_fan_pulse(dataset, person_uid=raw_uid or None, name=canon_name, as_of=as_of),
    }
    if cut is not None:
        out["effective_as_of"] = cut["effective_as_of"]
    return out


def _force_fan_pulse_item(raw: Mapping[str, Any]) -> Dict[str, Any]:
    item = copy.deepcopy(dict(raw))
    item["epistemic_status"], item["evidence_grade"], item["visibility"] = FAN_PULSE_EPISTEMIC_STATUS, FAN_PULSE_EVIDENCE_GRADE, "public_safe"
    item.setdefault("schema", "cba-kb.fan-pulse.v1")
    for dst, srcs in (("pulse_id", ("record_id",)), ("subject_name", ("player_name", "entity_name")), ("observed_at", ("captured_at", "published_at")), ("club", ("team_name",))):
        if not item.get(dst) and (v := next((item.get(s) for s in srcs if item.get(s)), None)) is not None:
            item[dst] = str(v)
    if item.get("fan_rating") is None and (v := next((item[s] for s in ("rating_avg", "score") if item.get(s) is not None), None)) is not None:
        item["fan_rating"] = v
    return item


def _load_fan_pulse_source(dataset: Any) -> Tuple[List[Dict[str, Any]], Optional[Mapping[str, Any]]]:
    mat = getattr(dataset, "materialized_analytics", None)
    for cand in (getattr(dataset, "_live_fan_pulse_index_cache", None), mat.get("fan_pulse_index") if isinstance(mat, Mapping) else None, getattr(dataset, "fan_pulse_rows", None)):
        if isinstance(cand, Mapping):
            raw_rows = cand.get("rows")
            return ([_force_fan_pulse_item(r) for r in raw_rows if isinstance(r, Mapping)] if isinstance(raw_rows, list) else []), cand
        if isinstance(cand, list):
            return [_force_fan_pulse_item(r) for r in cand if isinstance(r, Mapping)], None
    seen_roots: Set[Path] = set()
    for attr in ("_snapshot_dir", "_publication_rights_root", "_shard_dir"):
        if val := getattr(dataset, attr, None):
            p = Path(val)
            for root in (p, p.parent, p.parent / "staging"):
                if root not in seen_roots and not seen_roots.add(root) and (loaded := load_fan_pulse_rows(root)):
                    return [_force_fan_pulse_item(r) for r in loaded if isinstance(r, Mapping)], None
    return [], None


def _sort_fp(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    items.sort(key=lambda r: (str(r.get("observed_at") or ""), str(r.get("pulse_id") or "")), reverse=True)
    return items


def get_game_fan_pulse_summary(dataset: Any, game_id: Any, *, as_of: Any = None) -> List[Dict[str, Any]]:
    """Return COMMUNITY_SENTIMENT / Grade D fan_pulse items for game_id ([] when absent)."""
    if not (gid := _s(game_id)):
        return []
    cut = _extract_cutoff(dataset, as_of=as_of)
    rows, idx_map = _load_fan_pulse_source(dataset)
    if isinstance(idx_map, Mapping) and isinstance(idx_map.get("by_game_id"), Mapping):
        hits = [_force_fan_pulse_item(r) for r in (idx_map["by_game_id"].get(gid) or ()) if isinstance(r, Mapping)]
    else:
        hits = [r for r in rows if _s(r.get("game_id")) == gid]
    return _sort_fp([h for h in hits if fp_within_cutoff(h, cut)])


def get_person_recent_fan_pulse(dataset: Any, *, person_uid: Optional[str] = None, name: Optional[str] = None, as_of: Any = None) -> List[Dict[str, Any]]:
    """Return COMMUNITY_SENTIMENT / Grade D fan_pulse items for a person ([] when absent)."""
    puid, nkey = _s(person_uid), _norm_key(name)
    if not puid and not nkey:
        return []
    cut = _extract_cutoff(dataset, as_of=as_of)
    rows, idx_map = _load_fan_pulse_source(dataset)
    collected: List[Dict[str, Any]] = []
    by_u = idx_map.get("by_person_uid") if isinstance(idx_map, Mapping) else None
    by_n = idx_map.get("by_subject_name") if isinstance(idx_map, Mapping) else None
    if isinstance(by_u, Mapping) or isinstance(by_n, Mapping):
        if puid and isinstance(by_u, Mapping):
            collected.extend(_force_fan_pulse_item(r) for r in (by_u.get(puid) or ()) if isinstance(r, Mapping))
        if nkey and isinstance(by_n, Mapping):
            collected.extend(_force_fan_pulse_item(r) for k, b in by_n.items() if _norm_key(k) == nkey for r in (b or ()) if isinstance(r, Mapping))
    else:
        collected = [r for r in rows if (puid and _s(r.get("person_uid")) == puid) or (nkey and _norm_key(r.get("subject_name") or r.get("player_name")) == nkey)]
    dedup, seen = [], set()
    for item in collected:
        if not fp_within_cutoff(item, cut):
            continue
        dk = str(item.get("pulse_id") or item.get("record_id") or json.dumps(item, sort_keys=True, ensure_ascii=False))
        if dk not in seen and not seen.add(dk):
            dedup.append(item)
    return _sort_fp(dedup)


def _get_fan_pulse_count(dataset: Any) -> int:
    rows, idx_map = _load_fan_pulse_source(dataset)
    if isinstance(idx_map, Mapping):
        for k in ("count", "total_count"):
            if idx_map.get(k) is not None:
                return _safe_int(idx_map.get(k), len(rows)) or 0
    if rows:
        return len(rows)
    cp = getattr(dataset, "operational_checkpoint", None)
    return (_safe_int(cp.get("fan_pulse_count"), 0) or 0) if isinstance(cp, Mapping) and cp.get("fan_pulse_count") is not None else 0


def get_cbanet_healthz_fields(dataset: Any) -> Dict[str, Any]:
    """Return Round 4 mount readiness fields for GET /healthz."""
    ctx = get_cbanet_archive_context(dataset)
    m = bool(ctx.get("cbanet_archive_mounted"))
    return {"cbanet_archive_mounted": m, "cbanet_manifest_sha256": ctx.get("cbanet_manifest_sha256") if m else None, "cbanet_subsystem_match_counts": dict(ctx.get("cbanet_subsystem_match_counts") or {}) if m else {}}


def enrich_kb_status_with_cbanet_and_pulse(payload: Dict[str, Any], dataset: Any) -> Dict[str, Any]:
    """Attach Round 4 multi-competition mount & fan_pulse telemetry to kb_status payload."""
    ctx = get_cbanet_archive_context(dataset)
    payload.update(get_cbanet_healthz_fields(dataset))
    payload["cbanet_cross_person_trajectory_count"] = int(ctx.get("cbanet_cross_person_trajectory_count") or 0) if ctx.get("cbanet_archive_mounted") else 0
    payload["fan_pulse_count"] = _get_fan_pulse_count(dataset)
    return payload
