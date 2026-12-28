"""Multi-competition Round 4 SQLite queries, cross-stage trajectories & fan_pulse isolation (REQ-296 E2/E3).

100% Python stdlib. Enforces read-only immutable SQLite access via ``cbanet_multi_mount``,
4-tier All-Age Sports Data Parity (``YOUTH_U_SERIES`` & ``SDZQ`` as ``PUBLIC_FACTUAL_STATS``),
Homonym Isolation (``needs_human_disambiguation`` -> split trajectories, no aggregation),
and Fan Pulse Epistemic Isolation (forced ``COMMUNITY_SENTIMENT`` / Grade ``D``).
"""
from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from ..refresh_stages.cbanet_multi_mount import (
    CANONICAL_CBANET_SUBSYSTEMS, FAN_PULSE_EPISTEMIC_STATUS, FAN_PULSE_EVIDENCE_GRADE,
    RIGHTS_PUBLIC_FACTUAL_STATS, load_fan_pulse_rows, normalize_cbanet_subsystem,
    open_cbanet_sqlite_ro, pick_col, probe_approved_cbanet_mount, table_cols,
)

__all__ = [
    "CANONICAL_CBANET_SUBSYSTEMS", "build_cbanet_game_dossier", "build_cbanet_person_dossier",
    "enrich_kb_status_with_cbanet_and_pulse", "get_cbanet_archive_context",
    "get_cbanet_healthz_fields", "get_game_fan_pulse_summary",
    "get_person_recent_fan_pulse", "lookup_person_cross_trajectories",
    "normalize_competition_scope", "query_cbanet_stats_and_games",
]

_BQ_MAP: Dict[str, str] = {
    "CONSERVED": "CONSERVED", "CONSERVED_3WAY": "CONSERVED", "SCHEDULED": "SCHEDULED",
    "NO_BOXSCORE_OR_FORFEIT": "NO_BOXSCORE_OR_FORFEIT", "MISSING_BOXSCORE_UPSTREAM": "NO_BOXSCORE_OR_FORFEIT",
    "HISTORICAL_BOX_DIFF": "HISTORICAL_BOX_DIFF", "HISTORICAL_SCORE_DISCREPANCY": "HISTORICAL_BOX_DIFF",
}
_HUMAN_BRIDGE_STATUSES = frozenset({"LINK_APPROVED_HUMAN", "APPROVED_HUMAN"})
_UPCOMING_STATUSES = frozenset({"SCHEDULED", "UPCOMING", "PREGAME", "NOT_STARTED"})
_norm_key = lambda raw: "".join(str(raw or "").strip().split()).casefold()  # noqa: E731


def normalize_competition_scope(competition_scope: Any = None, subsystem: Any = None) -> str:
    """Normalize competition_scope/subsystem aliases to canonical token (default 'CBA')."""
    rs, rb = str(competition_scope or "").strip(), str(subsystem or "").strip()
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


def _norm_sub(raw: Any) -> str:
    return (normalize_cbanet_subsystem(s) or s.upper()) if (s := str(raw or "").strip()) else ""


def _norm_counts(raw: Any) -> Dict[str, int]:
    out = {k: 0 for k in CANONICAL_CBANET_SUBSYSTEMS}
    if isinstance(raw, Mapping):
        for k, v in raw.items():
            if (canon := _norm_sub(k)) in out:
                out[canon] += _safe_int(v, 0) or 0
    return out


def _parse_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return copy.deepcopy(raw)
    try:
        return json.loads(s) if (s := str(raw or "").strip()) else copy.deepcopy(default)
    except ValueError:
        return copy.deepcopy(default)


def _safe_int(val: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        return int(round(float(val))) if (not isinstance(val, bool) and val not in (None, "")) else default
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val) if (not isinstance(val, bool) and val not in (None, "")) else default
    except (TypeError, ValueError):
        return default


def _safe_bool(val: Any) -> bool:
    return val if isinstance(val, bool) else ((int(val) != 0) if isinstance(val, (int, float)) else str(val or "").strip().lower() in ("1", "true", "yes", "y"))


def _extract_db_path(ctx: Mapping[str, Any]) -> Optional[Path]:
    for k in ("cbanet_db_path", "db_path", "sqlite_path"):
        if raw := str(ctx.get(k) or "").strip():
            return Path(raw)
    return (Path(cdir) / "cbanet_non_cba_index.sqlite3") if (cdir := str(ctx.get("cbanet_dir") or "").strip()) else None


def _probe_for_dataset(dataset: Any, cbanet_snapshot_dir: Optional[Path | str] = None) -> Dict[str, Any]:
    return probe_approved_cbanet_mount(
        instance_dir=getattr(dataset, "_snapshot_dir", None),
        cbanet_snapshot_dir=cbanet_snapshot_dir or getattr(dataset, "_cbanet_snapshot_dir", None),
        shard_dir=getattr(dataset, "_shard_dir", None),
    )


def _build_ctx_from_map(src: Mapping[str, Any], *, fallback_db: Any = None) -> Dict[str, Any]:
    mounted = bool(src.get("mounted") or src.get("cbanet_archive_mounted"))
    counts = _norm_counts(src.get("cbanet_subsystem_match_counts") or src.get("subsystem_match_counts") or src.get("subsystem_counts"))
    return {
        **src, "mounted": mounted, "cbanet_archive_mounted": mounted,
        "cbanet_manifest_sha256": (src.get("cbanet_manifest_sha256") or src.get("manifest_sha256")) if mounted else None,
        "cbanet_subsystem_match_counts": counts if mounted else {},
        "cbanet_cross_person_trajectory_count": int(src.get("cbanet_cross_person_trajectory_count") or src.get("cross_person_trajectory_count") or 0) if mounted else 0,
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


def _team_match(fq: str, *cands: Any) -> bool:
    return not (nq := _norm_key(fq)) or any((nc := _norm_key(c)) and (nq in nc or nc in nq) for c in cands)


def _season_match(fq: str, *cands: Any) -> bool:
    return not (sq := str(fq or "").strip()) or any((sc := str(c or "").strip()) and (sc == sq or sq in sc) for c in cands)


def _norm_match_row(row: sqlite3.Row, cols: Set[str]) -> Dict[str, Any]:
    sub = _norm_sub(pick_col(row, cols, "subsystem", default=""))
    h_nm = str(pick_col(row, cols, "home_team_name", "home_name", "home_team", default="") or "").strip()
    a_nm = str(pick_col(row, cols, "away_team_name", "away_name", "away_team", default="") or "").strip()
    sea = str(pick_col(row, cols, "season_year", "season_name", "season", default="") or "").strip()
    st = str(pick_col(row, cols, "game_status", "match_state", "status", default="FINAL") or "FINAL").strip().upper()
    raw_bq = str(pick_col(row, cols, "boxscore_quality", default="CONSERVED") or "CONSERVED").strip().upper()
    return {
        "subsystem": sub, "competition_scope": sub,
        "game_id": str(pick_col(row, cols, "game_id", "raw_provider_id", "entity_id", default="") or "").strip(),
        "competition_id": str(pick_col(row, cols, "competition_id", default="") or "").strip(),
        "competition_name": str(pick_col(row, cols, "competition_name", "match_name", default="") or "").strip(),
        "season_year": sea, "season": sea,
        "phase": str(pick_col(row, cols, "phase", "match_phase", "match_stage_name", "division_name", "group_name", default="") or "").strip(),
        "game_date": str(pick_col(row, cols, "game_date", "date", default="") or "").strip()[:10],
        "game_time": str(pick_col(row, cols, "game_time", default="") or "").strip() or None,
        "home_team_name": h_nm, "away_team_name": a_nm, "home_team": h_nm, "away_team": a_nm,
        "home_team_id": str(pick_col(row, cols, "home_team_id", default="") or "").strip() or None,
        "away_team_id": str(pick_col(row, cols, "away_team_id", default="") or "").strip() or None,
        "home_score": _safe_int(pick_col(row, cols, "home_score")), "away_score": _safe_int(pick_col(row, cols, "away_score")),
        "status": st, "game_status": st, "boxscore_quality": _BQ_MAP.get(raw_bq, raw_bq or "CONSERVED"),
        "match_gender": pick_col(row, cols, "match_gender"), "match_area": pick_col(row, cols, "match_area"),
        "is_national_final": _safe_bool(pick_col(row, cols, "is_national_final", default=0)),
        "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "visibility": "public",
    }


def _norm_stat_row(raw: sqlite3.Row, cols: Set[str]) -> Dict[str, Any]:
    sub, sea = _norm_sub(pick_col(raw, cols, "subsystem", default="")), str(pick_col(raw, cols, "season_year", "season_id", "season", default="") or "").strip()
    bdate_raw = pick_col(raw, cols, "birth_date")
    return {
        "subsystem": sub, "competition_scope": sub, "season_year": sea, "season": sea,
        "player_entity_id": str(pick_col(raw, cols, "player_entity_id", "player_id", default="") or "").strip(),
        "player_name": str(pick_col(raw, cols, "player_name", default="") or "").strip(),
        "team_name": str(pick_col(raw, cols, "team_name", "team_id", default="") or "").strip(),
        "competition_name": str(pick_col(raw, cols, "competition_name", "phase_id", default="") or "").strip(),
        "games": _safe_int(pick_col(raw, cols, "games", "gp", default=0), 0) or 0,
        "ppg": _safe_float(pick_col(raw, cols, "ppg", "points", default=0.0)), "rpg": _safe_float(pick_col(raw, cols, "rpg", "rebounds", default=0.0)),
        "apg": _safe_float(pick_col(raw, cols, "apg", "assists", default=0.0)), "spg": _safe_float(pick_col(raw, cols, "spg", default=0.0)),
        "bpg": _safe_float(pick_col(raw, cols, "bpg", default=0.0)),
        "birth_date": str(bdate_raw).strip() if bdate_raw is not None and str(bdate_raw).strip() else None,
        "stats": _parse_json(pick_col(raw, cols, "stats_json", "stats"), {}),
        "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "visibility": "public",
    }


def query_cbanet_stats_and_games(
    dataset: Any, arguments: Mapping[str, Any], *, tier: str = "public", cbanet_snapshot_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Query Round 4 non-CBA subsystems (WCBA/NBL/SDZQ/YOUTH_U_SERIES/3X3/ALL) with 4-tier all-age parity."""
    mode = str(arguments.get("mode") or "matches").strip()
    scope = normalize_competition_scope(arguments.get("competition_scope"), arguments.get("subsystem"))
    conn, _ctx = _open_cbanet_conn(dataset, cbanet_snapshot_dir=cbanet_snapshot_dir)
    if conn is None:
        return {
            "status": "UNMOUNTED", "mode": mode, "competition_scope": scope, "subsystem": scope,
            "cbanet_archive_mounted": False, "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS,
            "all_age_parity": True, "count": 0, "total_count": 0, "rows": [], "records": [], mode: [], "effective_tier": tier,
        }
    season_q = str(arguments.get("season") or "").strip()
    club_q = str(arguments.get("club") or arguments.get("team") or "").strip()
    name_q, puid_q = str(arguments.get("name") or "").strip(), str(arguments.get("person_uid") or "").strip()
    if puid_q and not name_q:
        p_rec = (getattr(dataset, "by_person_uid", None) or {}).get(puid_q)
        if isinstance(p_rec, Mapping) and p_rec.get("canonical_name"):
            name_q = str(p_rec["canonical_name"]).strip()
    status_q, scope_q = str(arguments.get("status") or "").strip().upper(), str(arguments.get("scope") or "").strip().lower()
    phase_q = str(arguments.get("match_type") or "").strip()
    date_from, date_to = str(arguments.get("date_from") or "").strip()[:10], str(arguments.get("date_to") or "").strip()[:10]
    sort_by, min_games, limit = str(arguments.get("sort_by") or "").strip(), arguments.get("min_games"), arguments.get("limit")
    eff_limit = int(limit) if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else None

    rows: List[Dict[str, Any]] = []
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if mode == "matches" and "cbanet_matches" in tables:
            cols = table_cols(conn, "cbanet_matches")
            for raw in conn.execute("SELECT * FROM cbanet_matches").fetchall():
                it = _norm_match_row(raw, cols)
                if (scope != "ALL" and it["subsystem"] != scope) or not _season_match(season_q, it["season_year"]):
                    continue
                if not _team_match(club_q, it["home_team_name"], it["away_team_name"], it["home_team_id"], it["away_team_id"]):
                    continue
                if (phase_q and _norm_key(phase_q) not in _norm_key(it["phase"])) or (status_q and it["status"] != status_q):
                    continue
                if (scope_q == "completed" and it["status"] != "FINAL") or (scope_q == "upcoming" and it["status"] not in _UPCOMING_STATUSES):
                    continue
                if (date_from and it["game_date"] and it["game_date"] < date_from) or (date_to and it["game_date"] and it["game_date"] > date_to):
                    continue
                rows.append(it)
            rows.sort(key=lambda r: (r["game_date"], r["game_id"]), reverse=not (scope_q == "upcoming" or status_q in _UPCOMING_STATUSES))
        elif mode == "standings" and "cbanet_standings" in tables:
            cols = table_cols(conn, "cbanet_standings")
            for raw in conn.execute("SELECT * FROM cbanet_standings").fetchall():
                sub = _norm_sub(pick_col(raw, cols, "subsystem", default=""))
                sea = str(pick_col(raw, cols, "season_year", "season_id", "season", default="") or "").strip()
                tname = str(pick_col(raw, cols, "team_name", "club", default="") or "").strip()
                if (scope != "ALL" and sub != scope) or not _season_match(season_q, sea) or not _team_match(club_q, tname):
                    continue
                rows.append({
                    "subsystem": sub, "competition_scope": sub,
                    "competition_id": str(pick_col(raw, cols, "competition_id", "submatch_entity_id", "match_name", default="") or "").strip(),
                    "season_year": sea, "season": sea, "team_name": tname,
                    "rank": _safe_int(pick_col(raw, cols, "rank")),
                    "wins": _safe_int(pick_col(raw, cols, "wins", default=0), 0),
                    "losses": _safe_int(pick_col(raw, cols, "losses", default=0), 0),
                    "points": _safe_float(pick_col(raw, cols, "points", "win_pct", default=0.0)),
                    "standings_meta": _parse_json(pick_col(raw, cols, "standings_json", "rankings"), {}),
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
                rows.append(it)
            sf = {"points": "ppg", "rebounds": "rpg", "assists": "apg", "steals": "spg", "blocks": "bpg"}.get(sort_by, sort_by)
            rows.sort(key=(lambda r: (-float(r[sf]), r["player_name"], r["season_year"])) if sf in ("ppg", "rpg", "apg", "spg", "bpg") else (lambda r: (r["season_year"], float(r["ppg"]), r["player_name"])), reverse=sf not in ("ppg", "rpg", "apg", "spg", "bpg"))
    finally:
        conn.close()

    total_count = len(rows)
    if eff_limit is not None:
        rows = rows[:eff_limit]
    out: Dict[str, Any] = {
        "status": "FOUND" if rows else "NOT_FOUND", "mode": mode, "competition_scope": scope, "subsystem": scope,
        "cbanet_archive_mounted": True, "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "all_age_parity": True,
        "count": len(rows), "total_count": total_count, "rows": rows, "records": rows, "effective_tier": tier,
    }
    if mode in ("matches", "standings", "season_stats"):
        out[mode] = rows
    elif mode == "team_leaders":
        out["season_stats"], out["leaders"] = rows, rows
    return out


def lookup_person_cross_trajectories(
    dataset: Any, *, person_uid: Optional[str] = None, name: Optional[str] = None, cbanet_snapshot_dir: Optional[Path | str] = None,
) -> List[Dict[str, Any]]:
    """Lookup cross-competition progression trajectories with homonym isolation & all-age parity."""
    puid, norm_name = str(person_uid or "").strip(), _norm_key(name)
    if not puid and not norm_name:
        return []
    conn, _ctx = _open_cbanet_conn(dataset, cbanet_snapshot_dir=cbanet_snapshot_dir)
    if conn is None:
        return []
    out: List[Dict[str, Any]] = []
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "cbanet_cross_person_trajectories" not in tables:
            return []
        curated_links: Dict[str, Tuple[str, str]] = {}
        if "curated_cbanet_person_links" in tables:
            l_cols = table_cols(conn, "curated_cbanet_person_links")
            for lr in conn.execute("SELECT * FROM curated_cbanet_person_links").fetchall():
                if _safe_bool(pick_col(lr, l_cols, "is_revoked", "revoked", default=0)):
                    continue
                ck = str(pick_col(lr, l_cols, "candidate_key", default="") or "").strip()
                luid = str(pick_col(lr, l_cols, "person_uid", "target_person_uid", default="") or "").strip()
                lst = str(pick_col(lr, l_cols, "link_status", "status", default="") or "").strip().upper()
                if ck and luid:
                    curated_links[ck] = (luid, lst)
        t_cols = table_cols(conn, "cbanet_cross_person_trajectories")
        for row in conn.execute("SELECT * FROM cbanet_cross_person_trajectories").fetchall():
            ck = str(pick_col(row, t_cols, "candidate_key", default="") or "").strip()
            r_name = str(pick_col(row, t_cols, "normalized_name", "player_name", default="") or "").strip()
            r_uid = str(pick_col(row, t_cols, "person_uid", default="") or "").strip()
            r_lst = str(pick_col(row, t_cols, "link_status", default="") or "").strip().upper()
            if ck in curated_links:
                r_uid, r_lst = curated_links[ck]
            if not ((puid and (r_uid == puid or ck == puid)) or (norm_name and _norm_key(r_name) == norm_name)):
                continue
            norm_subs = [_norm_sub(s) for s in (_parse_json(pick_col(row, t_cols, "subsystems"), []) or ()) if str(s or "").strip()]
            norm_trajs: List[Dict[str, Any]] = []
            for seg in (_parse_json(pick_col(row, t_cols, "trajectories"), []) or ()):
                if isinstance(seg, Mapping):
                    sc = copy.deepcopy(dict(seg))
                    if "subsystem" in sc:
                        sc["subsystem"] = _norm_sub(sc["subsystem"])
                    norm_trajs.append(sc)
            reasons = [str(x).strip() for x in (_parse_json(pick_col(row, t_cols, "disambiguation_reasons"), []) or ()) if str(x or "").strip()]
            eids = [str(x).strip() for x in (_parse_json(pick_col(row, t_cols, "observed_entity_ids"), []) or ()) if str(x or "").strip()]
            needs_disamb = bool(_safe_bool(pick_col(row, t_cols, "needs_human_disambiguation", default=0)) and not (r_uid and r_lst in _HUMAN_BRIDGE_STATUSES))
            bdate_raw = pick_col(row, t_cols, "birth_date")
            entry: Dict[str, Any] = {
                "candidate_key": ck, "normalized_name": r_name, "subsystems": norm_subs,
                "subsystem_count": _safe_int(pick_col(row, t_cols, "subsystem_count", default=len(set(norm_subs))), len(set(norm_subs))) or 0,
                "competition_count": _safe_int(pick_col(row, t_cols, "competition_count", default=len(norm_trajs)), len(norm_trajs)) or 0,
                "observed_entity_ids": eids, "needs_human_disambiguation": needs_disamb, "disambiguation_required": needs_disamb,
                "disambiguation_reasons": reasons, "linked_person_uid": r_uid or None,
                "aggregated_totals_allowed": not needs_disamb, "trajectories": norm_trajs,
                "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "visibility": "public",
            }
            if bdate_raw is not None and str(bdate_raw).strip():
                entry["birth_date"] = str(bdate_raw).strip()
            out.append(entry)
    finally:
        conn.close()
    return out


def build_cbanet_game_dossier(
    dataset: Any, game_id: str, *, effective_recipient_tier: str = "public", cbanet_snapshot_dir: Optional[Path | str] = None,
) -> Optional[Dict[str, Any]]:
    """Read-only Round 4 fallback game dossier when game_id is not in CBA hot matches."""
    if not (gid := str(game_id or "").strip()):
        return None
    conn, _ctx = _open_cbanet_conn(dataset, cbanet_snapshot_dir=cbanet_snapshot_dir)
    if conn is None:
        return None
    hit: Optional[Dict[str, Any]] = None
    try:
        if "cbanet_matches" in {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
            cols = table_cols(conn, "cbanet_matches")
            if id_col := next((c for c in ("game_id", "raw_provider_id", "entity_id") if c in cols), None):
                if (row := conn.execute(f"SELECT * FROM cbanet_matches WHERE {id_col} = ? LIMIT 1", (gid,)).fetchone()) is not None:
                    hit = _norm_match_row(row, cols)
    finally:
        conn.close()
    if hit is None:
        return None
    from .. import __version__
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
        "fan_pulse_summary": get_game_fan_pulse_summary(dataset, gid), "linked_content": [], "atomic_fact_units": [],
    }


def build_cbanet_person_dossier(
    dataset: Any, *, name: Optional[str] = None, person_uid: Optional[str] = None,
    recipient_tier: str = "public", cbanet_snapshot_dir: Optional[Path | str] = None,
) -> Optional[Dict[str, Any]]:
    """Read-only Round 4 fallback person dossier for pure non-CBA athletes (4-tier All-Age Parity)."""
    raw_name, raw_uid = str(name or "").strip(), str(person_uid or "").strip()
    nkey = _norm_key(raw_name)
    if not nkey and not raw_uid:
        return None
    conn, _ctx = _open_cbanet_conn(dataset, cbanet_snapshot_dir=cbanet_snapshot_dir)
    if conn is None:
        return None
    trajs = lookup_person_cross_trajectories(dataset, person_uid=raw_uid or None, name=raw_name or None, cbanet_snapshot_dir=cbanet_snapshot_dir)
    traj_eids = {e for t in trajs for e in (t.get("observed_entity_ids") or ()) if e}
    traj_nkeys = {_norm_key(t.get("normalized_name")) for t in trajs if t.get("normalized_name")}
    stats_rows: List[Dict[str, Any]] = []
    try:
        if "cbanet_player_season_stats" in {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
            cols = table_cols(conn, "cbanet_player_season_stats")
            for raw in conn.execute("SELECT * FROM cbanet_player_season_stats").fetchall():
                it = _norm_stat_row(raw, cols)
                pk = _norm_key(it["player_name"])
                if (nkey and pk == nkey) or (raw_uid and it["player_entity_id"] == raw_uid) or (it["player_entity_id"] in traj_eids) or (pk and pk in traj_nkeys):
                    stats_rows.append(it)
    finally:
        conn.close()
    if not trajs and stats_rows and stats_rows[0].get("player_name"):
        trajs = lookup_person_cross_trajectories(dataset, name=stats_rows[0]["player_name"], cbanet_snapshot_dir=cbanet_snapshot_dir)
    if not trajs and not stats_rows:
        return None
    stats_rows.sort(key=lambda r: (r["season_year"], float(r["ppg"]), r["player_name"]), reverse=True)
    canon_name = str(next((s for s in [*(t.get("normalized_name") for t in trajs), *(r.get("player_name") for r in stats_rows), raw_name, raw_uid] if str(s or "").strip()), raw_name or raw_uid)).strip()
    birth_date = next((r["birth_date"] for r in stats_rows if r.get("birth_date")), None) or next((t.get("birth_date") for t in trajs if t.get("birth_date")), None)
    subsystems = list(dict.fromkeys([*(s for t in trajs for s in (t.get("subsystems") or ()) if s), *(r["subsystem"] for r in stats_rows if r.get("subsystem"))]))
    cand_keys = list(dict.fromkeys(t["candidate_key"] for t in trajs if t.get("candidate_key")))
    disamb_req = any(bool(t.get("disambiguation_required")) for t in trajs)
    return {
        "status": "OK", "not_found": False, "source": "cbanet_non_cba_archive", "recipient_tier": recipient_tier,
        "effective_tier": recipient_tier, "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "all_age_parity": True,
        "person": {"canonical_name": canon_name, "birth_date": birth_date, "subsystems": subsystems, "candidate_keys": cand_keys},
        "cross_competition_trajectories": trajs, "cbanet_season_stats": stats_rows,
        "disambiguation_required": disamb_req, "aggregated_totals_allowed": not disamb_req,
        "recent_fan_pulse": get_person_recent_fan_pulse(dataset, person_uid=raw_uid or None, name=canon_name),
    }


def _force_fan_pulse_item(raw: Mapping[str, Any]) -> Dict[str, Any]:
    item = copy.deepcopy(dict(raw))
    item["epistemic_status"], item["evidence_grade"] = FAN_PULSE_EPISTEMIC_STATUS, FAN_PULSE_EVIDENCE_GRADE
    item.setdefault("schema", "cba-kb.fan-pulse.v1")
    for dst, src in (("pulse_id", "record_id"), ("subject_name", "player_name"), ("observed_at", "published_at")):
        if not item.get(dst) and item.get(src):
            item[dst] = str(item[src])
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
                if root not in seen_roots:
                    seen_roots.add(root)
                    if loaded := load_fan_pulse_rows(root):
                        return [_force_fan_pulse_item(r) for r in loaded if isinstance(r, Mapping)], None
    return [], None


def _sort_fp(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    items.sort(key=lambda r: (str(r.get("observed_at") or ""), str(r.get("pulse_id") or "")), reverse=True)
    return items


def get_game_fan_pulse_summary(dataset: Any, game_id: Any) -> List[Dict[str, Any]]:
    """Return COMMUNITY_SENTIMENT / Grade D fan_pulse items for game_id ([] when absent)."""
    gid = str(game_id or "").strip()
    if not gid:
        return []
    rows, idx_map = _load_fan_pulse_source(dataset)
    if isinstance(idx_map, Mapping) and isinstance(idx_map.get("by_game_id"), Mapping):
        return _sort_fp([_force_fan_pulse_item(r) for r in (idx_map["by_game_id"].get(gid) or ()) if isinstance(r, Mapping)])
    return _sort_fp([r for r in rows if str(r.get("game_id") or "").strip() == gid])


def get_person_recent_fan_pulse(dataset: Any, *, person_uid: Optional[str] = None, name: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return COMMUNITY_SENTIMENT / Grade D fan_pulse items for a person ([] when absent)."""
    puid, nkey = str(person_uid or "").strip(), _norm_key(name)
    if not puid and not nkey:
        return []
    rows, idx_map = _load_fan_pulse_source(dataset)
    collected: List[Dict[str, Any]] = []
    if isinstance(idx_map, Mapping) and (isinstance(idx_map.get("by_person_uid"), Mapping) or isinstance(idx_map.get("by_subject_name"), Mapping)):
        if puid and isinstance(idx_map.get("by_person_uid"), Mapping):
            collected.extend(_force_fan_pulse_item(r) for r in (idx_map["by_person_uid"].get(puid) or ()) if isinstance(r, Mapping))
        if nkey and isinstance(idx_map.get("by_subject_name"), Mapping):
            for k, bucket in idx_map["by_subject_name"].items():
                if _norm_key(k) == nkey:
                    collected.extend(_force_fan_pulse_item(r) for r in (bucket or ()) if isinstance(r, Mapping))
    else:
        collected = [r for r in rows if (puid and str(r.get("person_uid") or "").strip() == puid) or (nkey and _norm_key(r.get("subject_name") or r.get("player_name")) == nkey)]
    dedup, seen = [], set()
    for item in collected:
        dk = str(item.get("pulse_id") or item.get("record_id") or json.dumps(item, sort_keys=True, ensure_ascii=False))
        if dk not in seen:
            seen.add(dk)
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
