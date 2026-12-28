"""Pure historical cutoff, season-year & row-normalization helpers for Round 4 cbanet reads.

100% Python stdlib. Enforces canonical UTC instant + China/CBA (UTC+8) calendar semantics
and fail-closed filtering for Round 4 matches, season aggregates, trajectories, and fan_pulse.
"""
from __future__ import annotations

import copy
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple

from ..known_time import HistoricalCutoff, known_instant, parse_as_of
from ..refresh_stages.cbanet_multi_mount import (
    CANONICAL_CBANET_SUBSYSTEMS,
    RIGHTS_PUBLIC_FACTUAL_STATS,
    normalize_cbanet_subsystem,
    pick_col,
    table_cols,
)

__all__ = [
    "AGG_TS_KEYS",
    "MATCH_ID_COLS",
    "MATCH_TS_KEYS",
    "UPCOMING_STATUSES",
    "YMD_RE",
    "agg_within_cutoff",
    "col_s",
    "extract_cbanet_cutoff",
    "find_cbanet_match_row",
    "fp_within_cutoff",
    "gap_reason",
    "json_dict",
    "json_dict_list",
    "json_str_list",
    "lookup_cbanet_game_bound",
    "match_within_cutoff",
    "norm_counts",
    "norm_key",
    "norm_match_row",
    "norm_stat_row",
    "norm_sub",
    "not_found_game_dossier",
    "not_found_person_dossier",
    "parse_season_end_year",
    "row_ts_dict",
    "s_strip",
    "safe_bool",
    "safe_float",
    "safe_int",
    "season_match",
    "seg_within_cutoff",
    "slate_meta",
    "table_names",
    "team_match",
    "ts_within_cutoff",
]

_CST = timezone(timedelta(hours=8))
_SEASON_RANGE_RE = re.compile(r"(\d{4})\s*[-–/]\s*(\d{2,4})")
_YEAR_RE = re.compile(r"(?<!\d)((?:19|20|21)\d{2})(?!\d)")
YMD_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?")
AGG_TS_KEYS: Tuple[str, ...] = ("observed_at", "updated_at", "as_of", "as_of_date")
MATCH_TS_KEYS: Tuple[str, ...] = ("observed_at", "known_time", "published_at", "updated_at")
MATCH_ID_COLS: Tuple[str, ...] = ("game_id", "raw_provider_id", "entity_id")
UPCOMING_STATUSES = frozenset({"SCHEDULED", "UPCOMING", "PREGAME", "NOT_STARTED"})
_BQ_MAP: Dict[str, str] = {
    "CONSERVED": "CONSERVED",
    "CONSERVED_3WAY": "CONSERVED",
    "SCHEDULED": "SCHEDULED",
    "NO_BOXSCORE_OR_FORFEIT": "NO_BOXSCORE_OR_FORFEIT",
    "MISSING_BOXSCORE_UPSTREAM": "NO_BOXSCORE_OR_FORFEIT",
    "HISTORICAL_BOX_DIFF": "HISTORICAL_BOX_DIFF",
    "HISTORICAL_SCORE_DISCREPANCY": "HISTORICAL_BOX_DIFF",
}


def s_strip(v: Any) -> str:
    return str(v or "").strip()


def norm_key(raw: Any) -> str:
    return "".join(str(raw or "").strip().split()).casefold()


def norm_sub(raw: Any) -> str:
    s = s_strip(raw)
    return (normalize_cbanet_subsystem(s) or s.upper()) if s else ""


def col_s(row: sqlite3.Row, cols: Set[str], *names: str, default: str = "") -> str:
    return s_strip(pick_col(row, cols, *names, default=default))


def safe_int(val: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        return int(round(float(val))) if (not isinstance(val, bool) and val not in (None, "")) else default
    except (TypeError, ValueError):
        return default


def safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val) if (not isinstance(val, bool) and val not in (None, "")) else default
    except (TypeError, ValueError):
        return default


def safe_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return int(val) != 0
    return s_strip(val).lower() in ("1", "true", "yes", "y")


def norm_counts(raw: Any) -> Dict[str, int]:
    out = {k: 0 for k in CANONICAL_CBANET_SUBSYSTEMS}
    for k, v in (raw.items() if isinstance(raw, Mapping) else ()):
        if (canon := norm_sub(k)) in out:
            out[canon] += safe_int(v, 0) or 0
    return out


def _parse_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return copy.deepcopy(raw)
    if raw is None or isinstance(raw, (int, float, bool)):
        return copy.deepcopy(default)
    try:
        s = str(raw).strip()
        return json.loads(s) if s else copy.deepcopy(default)
    except ValueError:
        return copy.deepcopy(default)


def json_str_list(raw: Any) -> List[str]:
    v = _parse_json(raw, [])
    return [s for x in v if isinstance(x, (str, int, float)) and not isinstance(x, bool) and (s := str(x).strip())] if isinstance(v, list) else []


def json_dict_list(raw: Any) -> List[Dict[str, Any]]:
    v = _parse_json(raw, [])
    return [copy.deepcopy(dict(x)) for x in v if isinstance(x, Mapping)] if isinstance(v, list) else []


def json_dict(raw: Any) -> Dict[str, Any]:
    v = _parse_json(raw, {})
    return copy.deepcopy(dict(v)) if isinstance(v, Mapping) else {}


def table_names(conn: sqlite3.Connection) -> Set[str]:
    return {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def team_match(fq: str, *cands: Any) -> bool:
    nq = norm_key(fq)
    return not nq or any((nc := norm_key(c)) and (nq in nc or nc in nq) for c in cands)


def season_match(fq: str, *cands: Any) -> bool:
    sq = s_strip(fq)
    return not sq or any((sc := s_strip(c)) and (sc == sq or sq in sc) for c in cands)


def norm_match_row(row: sqlite3.Row, cols: Set[str]) -> Dict[str, Any]:
    sub = norm_sub(pick_col(row, cols, "subsystem", default=""))
    sea = col_s(row, cols, "season_year", "season_name", "season")
    h_nm = col_s(row, cols, "home_team_name", "home_name", "home_team")
    a_nm = col_s(row, cols, "away_team_name", "away_name", "away_team")
    st = (col_s(row, cols, "game_status", "match_state", "status", default="FINAL") or "FINAL").upper()
    raw_bq = (col_s(row, cols, "boxscore_quality", default="CONSERVED") or "CONSERVED").upper()
    return {
        "subsystem": sub, "competition_scope": sub, "game_id": col_s(row, cols, "game_id", "raw_provider_id", "entity_id"),
        "competition_id": col_s(row, cols, "competition_id"), "competition_name": col_s(row, cols, "competition_name", "match_name"),
        "season_year": sea, "season": sea, "phase": col_s(row, cols, "phase", "match_phase", "match_stage_name", "division_name", "group_name"),
        "game_date": col_s(row, cols, "game_date", "date")[:10], "game_time": col_s(row, cols, "game_time") or None,
        "home_team_name": h_nm, "away_team_name": a_nm, "home_team": h_nm, "away_team": a_nm,
        "home_team_id": col_s(row, cols, "home_team_id") or None, "away_team_id": col_s(row, cols, "away_team_id") or None,
        "home_score": safe_int(pick_col(row, cols, "home_score")), "away_score": safe_int(pick_col(row, cols, "away_score")),
        "status": st, "game_status": st, "boxscore_quality": _BQ_MAP.get(raw_bq, raw_bq or "CONSERVED"),
        "match_gender": pick_col(row, cols, "match_gender"), "match_area": pick_col(row, cols, "match_area"),
        "is_national_final": safe_bool(pick_col(row, cols, "is_national_final", default=0)),
        "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "visibility": "public",
    }


def norm_stat_row(raw: sqlite3.Row, cols: Set[str]) -> Dict[str, Any]:
    sub = norm_sub(pick_col(raw, cols, "subsystem", default=""))
    sea = col_s(raw, cols, "season_year", "season_id", "season")
    return {
        "subsystem": sub, "competition_scope": sub, "season_year": sea, "season": sea,
        "player_entity_id": col_s(raw, cols, "player_entity_id", "player_id"), "player_name": col_s(raw, cols, "player_name"),
        "team_name": col_s(raw, cols, "team_name", "team_id"), "competition_name": col_s(raw, cols, "competition_name", "phase_id"),
        "games": safe_int(pick_col(raw, cols, "games", "gp", default=0), 0) or 0,
        "ppg": safe_float(pick_col(raw, cols, "ppg", "points", default=0.0)), "rpg": safe_float(pick_col(raw, cols, "rpg", "rebounds", default=0.0)),
        "apg": safe_float(pick_col(raw, cols, "apg", "assists", default=0.0)), "spg": safe_float(pick_col(raw, cols, "spg", default=0.0)),
        "bpg": safe_float(pick_col(raw, cols, "bpg", default=0.0)), "birth_date": col_s(raw, cols, "birth_date") or None,
        "stats": json_dict(pick_col(raw, cols, "stats_json", "stats")), "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "visibility": "public",
    }


def slate_meta(slate_date: str, eff_from: str, eff_to: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "games": rows, "matches": rows, "slate_date": slate_date or None, "date": slate_date or None,
        "active_on_date": slate_date or None, "date_from": eff_from or None, "date_to": eff_to or None,
        "completed_count": sum(1 for r in rows if r["status"] == "FINAL"),
        "upcoming_count": sum(1 for r in rows if r["status"] in UPCOMING_STATUSES),
    }


def row_ts_dict(row: sqlite3.Row, cols: Set[str], keys: Tuple[str, ...] = AGG_TS_KEYS) -> Dict[str, Any]:
    return {k: row[k] for k in keys if k in cols and row[k] is not None}


def find_cbanet_match_row(
    conn: sqlite3.Connection, tables: Set[str], gid: str, sub_filter: str = "ALL",
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if "cbanet_matches" not in tables or not gid:
        return None, None
    cols = table_cols(conn, "cbanet_matches")
    for col in MATCH_ID_COLS:
        if col in cols and (row := conn.execute(f"SELECT * FROM cbanet_matches WHERE {col} = ? LIMIT 1", (gid,)).fetchone()) is not None:
            it = norm_match_row(row, cols)
            if sub_filter in ("ALL", "CBA") or it["subsystem"] == sub_filter:
                return it, row_ts_dict(row, cols, MATCH_TS_KEYS)
    return None, None


def lookup_cbanet_game_bound(
    conn: sqlite3.Connection, tables: Set[str], cut: Optional[Dict[str, Any]],
) -> Optional[Tuple[str, str, str]]:
    if not cut or not cut.get("as_of_game"):
        return None
    hit, _ = find_cbanet_match_row(conn, tables, cut["as_of_game"][1])
    return (hit["game_date"], hit["game_time"] or "", hit["game_id"]) if (hit and YMD_RE.match(hit["game_date"])) else None


def parse_season_end_year(raw: Any) -> Optional[int]:
    """Parse season end year (e.g. '2026' -> 2026, '2025-2026' -> 2026, '2025-26' -> 2026)."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if 1900 <= raw <= 2200 else None
    s = s_strip(raw)
    if not s:
        return None
    m = _SEASON_RANGE_RE.search(s)
    if m:
        y1, y2s = int(m.group(1)), m.group(2)
        y2 = int(y2s) if len(y2s) == 4 else ((y1 // 100) * 100 + int(y2s))
        if len(y2s) == 2 and y2 < y1:
            y2 += 100
        return y2 if 1900 <= y2 <= 2200 else None
    m2 = _YEAR_RE.search(s)
    return int(m2.group(1)) if m2 else None


def _is_date_only_cutoff(cutoff: HistoricalCutoff) -> bool:
    inst = cutoff.instant
    return (
        cutoff.inclusive is False
        and inst.hour == 0
        and inst.minute == 0
        and inst.second == 0
        and inst.microsecond == 0
    )


def extract_cbanet_cutoff(
    dataset: Any,
    *,
    as_of: Any = None,
    as_of_game: Any = None,
    resolve_fallback: Optional[Callable[[str], Optional[Tuple[str, str]]]] = None,
) -> Optional[Dict[str, Any]]:
    """Extract unified canonical historical cutoff context from dataset view + explicit args."""
    ds_cut = getattr(dataset, "_cutoff", None)
    ds_game = getattr(dataset, "_as_of_game_cutoff", None)
    cutoffs: List[HistoricalCutoff] = [ds_cut] if isinstance(ds_cut, HistoricalCutoff) else []
    if as_of is not None:
        if not isinstance(as_of, str) or not as_of.strip():
            raise ValueError(f"INVALID_AS_OF: {as_of!r}")
        cutoffs.append(parse_as_of(as_of))
    eff_game: Optional[Tuple[str, str]] = (
        ds_game if (isinstance(ds_game, tuple) and len(ds_game) == 2) else None
    )
    if as_of_game is not None and eff_game is None:
        if not isinstance(as_of_game, str) or not as_of_game.strip():
            raise ValueError(f"INVALID_AS_OF_GAME: {as_of_game!r}")
        gid = as_of_game.strip()
        if hasattr(dataset, "_resolve_as_of_game"):
            eff_game = dataset._resolve_as_of_game(gid)
        elif resolve_fallback is not None:
            eff_game = resolve_fallback(gid)
        if eff_game is None:
            raise ValueError(f"AS_OF_GAME_NOT_FOUND: {gid}")
        cutoffs.append(parse_as_of(eff_game[0]))
    if not cutoffs:
        return None
    eff = min(cutoffs, key=lambda c: (c.instant, 0 if not c.inclusive else 1))
    date_only = _is_date_only_cutoff(eff)
    ymd = (
        (eff.instant - timedelta(days=1)).date().isoformat()
        if date_only
        else eff.instant.astimezone(_CST).date().isoformat()
    )
    if eff_game is not None and ymd < eff_game[0]:
        eff_game = None
    return {
        "cutoff": eff,
        "instant": eff.instant,
        "inclusive": eff.inclusive,
        "date_only": date_only,
        "ymd": ymd,
        "year": int(ymd[:4]),
        "effective_as_of": eff.label,
        "as_of_game": eff_game,
    }


def ts_within_cutoff(raw: Any, cut: Dict[str, Any]) -> Optional[bool]:
    s = s_strip(raw)
    if not s:
        return None
    if known_instant(s) is not None:
        return cut["cutoff"].includes(s)
    return (s <= cut["ymd"]) if YMD_RE.match(s) else None


def agg_within_cutoff(season_val: Any, cut: Dict[str, Any], *ts_sources: Any) -> bool:
    """Fail-closed cutoff check for season-aggregate rows: explicit ts <= cut OR end_year < cut.year."""
    for src in ts_sources:
        if isinstance(src, Mapping):
            if any(ts_within_cutoff(src.get(k), cut) is True for k in AGG_TS_KEYS):
                return True
        elif src is not None and ts_within_cutoff(src, cut) is True:
            return True
    end_yr = parse_season_end_year(season_val)
    return bool(end_yr is not None and end_yr < cut["year"])


def match_within_cutoff(
    it: Mapping[str, Any],
    cut: Dict[str, Any],
    game_bound: Optional[Tuple[str, str, str]] = None,
    raw_ts: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Fail-closed cutoff check for Round 4 match rows using canonical instant + CST + game_bound."""
    if raw_ts and any(ts_within_cutoff(raw_ts.get(k), cut) is False for k in MATCH_TS_KEYS):
        return False
    gd = s_strip(it.get("game_date"))[:10]
    if not YMD_RE.match(gd):
        return False
    if cut["date_only"]:
        if gd > cut["ymd"]:
            return False
    else:
        gt = s_strip(it.get("game_time"))
        if gt and (tm := _TIME_RE.match(gt)):
            try:
                dt = datetime(
                    int(gd[:4]), int(gd[5:7]), int(gd[8:10]),
                    int(tm.group(1)), int(tm.group(2)), int(tm.group(3) or 0),
                    tzinfo=_CST,
                ).astimezone(timezone.utc)
            except ValueError:
                return False
            if dt > cut["instant"] or (not cut["inclusive"] and dt == cut["instant"]):
                return False
        elif gd > cut["ymd"]:
            return False
    if game_bound is not None and (gd, s_strip(it.get("game_time")), s_strip(it.get("game_id"))) > game_bound:
        return False
    return True


def seg_within_cutoff(seg: Mapping[str, Any], cut: Dict[str, Any], row_ts: Mapping[str, Any]) -> bool:
    gd = s_strip(seg.get("game_date") or seg.get("date"))[:10]
    if gd:
        return match_within_cutoff(
            {"game_date": gd, "game_time": seg.get("game_time"), "game_id": seg.get("game_id")}, cut,
        )
    return agg_within_cutoff(seg.get("season_year") or seg.get("season") or seg.get("year"), cut, seg, row_ts)


def fp_within_cutoff(item: Mapping[str, Any], cut: Optional[Dict[str, Any]]) -> bool:
    """Fail-closed cutoff check for fan_pulse items by observed_at / published_at."""
    if cut is None:
        return True
    for k in ("observed_at", "published_at"):
        res = ts_within_cutoff(item.get(k), cut)
        if res is not None:
            return res
    return False


def gap_reason(domain: str, cut: Dict[str, Any]) -> str:
    return f"Round 4 {domain} aggregate records lack proof of availability at effective_as_of={cut['effective_as_of']}"


def not_found_game_dossier(version: str, gid: str, tier: str, cut: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "tool": "get_game_dossier", "version": version, "status": "NOT_FOUND", "found": False,
        "recipient_tier": tier, "game_id": gid, "effective_as_of": cut["effective_as_of"],
        "historical_data_gap": True, "historical_data_gap_reason": f"Round 4 game {gid} is after effective_as_of={cut['effective_as_of']}",
        "match_header": None, "team_names": {"home": None, "away": None}, "quarter_scores": None, "quarter_inflections": [],
        "team_totals": None, "top_players": {"home": [], "away": []}, "boxscore": {"home": [], "away": []},
        "standings_context": {"home": None, "away": None}, "atomic_fact_units": [], "news_value_score": 0,
        "news_value_signals": [], "angle_candidates": [], "linked_content": [], "fan_pulse_summary": [], "authoritative_claims_index": {},
    }


def not_found_person_dossier(queried: str, tier: str, cut: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "status": "NOT_FOUND", "not_found": True, "source": "cbanet_non_cba_archive",
        "recipient_tier": tier, "effective_tier": tier, "effective_as_of": cut["effective_as_of"],
        "historical_data_gap": True, "historical_data_gap_reason": gap_reason("person_dossier", cut),
        "resolution": {"status": "NOT_FOUND", "matches": []},
        "resolution_meta": {"mode": "NOT_FOUND_REJECTED", "queried_name": queried, "resolved_person_uid": None, "resolved_name": None, "candidates": []},
    }
