"""Dossier & fan-pulse helpers for multi_competition_and_pulse (ENG-298-E1 refactor)."""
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
def _mcap() -> Any:
    from . import multi_competition_and_pulse as _m
    return _m

def _extract_cutoff(*args: Any, **kwargs: Any) -> Any: return _mcap()._extract_cutoff(*args, **kwargs)
def _open_cbanet_conn(*args: Any, **kwargs: Any) -> Any: return _mcap()._open_cbanet_conn(*args, **kwargs)
def _query_trajectories(*args: Any, **kwargs: Any) -> Any: return _mcap()._query_trajectories(*args, **kwargs)
def get_cbanet_archive_context(*args: Any, **kwargs: Any) -> Any: return _mcap().get_cbanet_archive_context(*args, **kwargs)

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


def get_fiba_archive_context(dataset: Any, *, fiba_snapshot_dir: Optional[Path | str] = None) -> Dict[str, Any]:
    """Return FIBA 4th-mount projection from materialized_analytics, cache, or live probe."""
    if fiba_snapshot_dir is None:
        mat = getattr(dataset, "materialized_analytics", None)
        if isinstance(mat, Mapping) and isinstance(mat.get("fiba_national_archive"), Mapping):
            return dict(mat["fiba_national_archive"])
        cached = getattr(dataset, "_live_fiba_national_cache", None)
        if isinstance(cached, Mapping):
            return dict(cached)
    from ..refresh_stages.fiba_national_mount import build_fiba_national_projection
    proj = build_fiba_national_projection(
        instance_dir=getattr(dataset, "_snapshot_dir", None),
        fiba_snapshot_dir=fiba_snapshot_dir or getattr(dataset, "_fiba_snapshot_dir", None),
        shard_dir=getattr(dataset, "_shard_dir", None),
    )
    if fiba_snapshot_dir is None:
        try:
            setattr(dataset, "_live_fiba_national_cache", proj)
        except Exception:
            pass
    return proj


def _fiba_season_matches(row: Mapping[str, Any], season_f: str) -> bool:
    sf = _s(season_f)
    if not sf:
        return True
    r_sea = _s(row.get("season"))
    r_yr = _s(row.get("season_year"))
    r_gd = _s(row.get("game_date"))
    if r_sea and r_sea == sf:
        return True
    if r_yr and r_yr == sf:
        return True
    if "-" in sf and len(sf) == 9 and sf[:4].isdigit() and sf[5:].isdigit():
        span_years = {sf[:4], sf[5:]}
        if r_yr and r_yr[:4] in span_years:
            return True
        if not r_sea and not r_yr and len(r_gd) >= 4 and r_gd[:4] in span_years:
            return True
    if len(sf) == 4 and sf.isdigit():
        if r_sea and sf in r_sea.split("-"):
            return True
        if not r_sea and not r_yr and len(r_gd) >= 4 and r_gd[:4] == sf:
            return True
    return False


def query_fiba_stats_and_games(
    dataset: Any,
    arguments: Mapping[str, Any],
    *,
    tier: str = "public",
) -> Dict[str, Any]:
    """Query FIBA National & Youth (U16-U19/Senior/5v5/3x3) with 100% all-age parity."""
    ctx = get_fiba_archive_context(dataset)
    mode = _s(arguments.get("mode") or "matches")
    raw_scope = _s(arguments.get("competition_scope") or arguments.get("subsystem") or "FIBA").upper().replace("-", "_")
    age_filter = _s(arguments.get("age_group")).upper()
    fmt_filter = _s(arguments.get("format")).upper()
    if not age_filter and raw_scope.startswith("FIBA_") and raw_scope not in ("FIBA_3X3", "FIBA_5V5"):
        age_filter = raw_scope[len("FIBA_"):]
    if not fmt_filter and raw_scope in ("FIBA_3X3", "FIBA_5V5"):
        fmt_filter = raw_scope[len("FIBA_"):]
    if not bool(ctx.get("mounted") or ctx.get("fiba_archive_mounted")):
        return {
            "status": "UNMOUNTED",
            "mode": mode,
            "competition_scope": raw_scope or "FIBA",
            "fiba_archive_mounted": False,
            "all_age_parity": True,
            "rows": [],
            "matches": [],
            "count": 0,
            "effective_tier": tier,
        }
    season_f = _s(arguments.get("season"))
    date_from = _s(arguments.get("date_from"))
    date_to = _s(arguments.get("date_to"))
    as_of = _s(arguments.get("as_of"))
    player_f = _s(arguments.get("player_name") or arguments.get("name"))
    uid_f = _s(arguments.get("person_uid"))

    if mode in ("game_logs", "boxscores", "season_stats"):
        src_rows = list(ctx.get("player_boxscores") or ())
    else:
        src_rows = list(ctx.get("matches") or ())

    out_rows: List[Dict[str, Any]] = []
    for r in src_rows:
        if not isinstance(r, Mapping):
            continue
        if age_filter and str(r.get("age_group") or "").strip().upper() != age_filter:
            continue
        if fmt_filter and str(r.get("format") or "").strip().upper() != fmt_filter:
            continue
        if season_f and not _fiba_season_matches(r, season_f):
            continue
        gd = str(r.get("game_date") or "").strip()
        if date_from and gd and gd < date_from:
            continue
        if date_to and gd and gd > date_to:
            continue
        if as_of and gd and gd > as_of[:10]:
            continue
        if uid_f and str(r.get("person_uid") or "").strip() != uid_f:
            continue
        if player_f and player_f not in str(r.get("player_name") or ""):
            continue
        out_rows.append(dict(r))

    return {
        "status": "FOUND" if out_rows else "NOT_FOUND",
        "mode": mode,
        "competition_scope": raw_scope or "FIBA",
        "fiba_archive_mounted": True,
        "all_age_parity": True,
        "rows": out_rows,
        "matches": out_rows if mode == "matches" else [],
        "count": len(out_rows),
        "fiba_age_group_match_counts": dict(ctx.get("fiba_age_group_match_counts") or {}),
        "fiba_format_match_counts": dict(ctx.get("fiba_format_match_counts") or {}),
        "effective_tier": tier,
    }


def lookup_person_fiba_trajectories(
    dataset: Any,
    *,
    person_uid: Optional[str] = None,
    name: Optional[str] = None,
    as_of: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return FIBA national/youth trajectories for a person by UID or name."""
    ctx = get_fiba_archive_context(dataset)
    if not bool(ctx.get("mounted") or ctx.get("fiba_archive_mounted")):
        return []
    uid_q = _s(person_uid)
    nm_q = _s(name)
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for tr in ctx.get("trajectories") or ():
        if not isinstance(tr, Mapping):
            continue
        tu = _s(tr.get("person_uid"))
        tn = _s(tr.get("player_name"))
        if (uid_q and tu == uid_q) or (nm_q and tn == nm_q):
            k = (tu, tn, _s(tr.get("competition_code")), _s(tr.get("age_group")), _s(tr.get("format")))
            if k not in seen:
                seen.add(k)
                out.append(dict(tr))
    if not out:
        for bx in ctx.get("player_boxscores") or ():
            if not isinstance(bx, Mapping):
                continue
            bu = _s(bx.get("person_uid"))
            bn = _s(bx.get("player_name"))
            if (uid_q and bu == uid_q) or (nm_q and bn == nm_q):
                k = (bu, bn, _s(bx.get("game_id")))
                if k not in seen:
                    seen.add(k)
                    out.append(dict(bx))
    return out


def search_fiba_person_candidates(dataset: Any, query: str) -> List[Dict[str, Any]]:
    """Search FIBA mounted archive for person candidates (including pure U16-U19/national players)."""
    q = _s(query).lower()
    if not q:
        return []
    ctx = get_fiba_archive_context(dataset)
    if not bool(ctx.get("mounted") or ctx.get("fiba_archive_mounted")):
        return []
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for key, rec in (ctx.get("players_by_uid") or {}).items():
        if not isinstance(rec, Mapping):
            continue
        uid = _s(rec.get("person_uid") or key)
        cname = _s(rec.get("canonical_name"))
        eid = _s(rec.get("player_entity_id"))
        if q in cname.lower() or q == uid.lower() or (eid and q == eid.lower()):
            if uid not in seen:
                seen.add(uid)
                out.append({
                    "entity_id": uid,
                    "person_uid": uid,
                    "entity_kind": "person",
                    "canonical_name": cname or uid,
                    "name": cname or uid,
                    "club": _s(rec.get("team_name")),
                    "source_archive": "FIBA_NATIONAL",
                    "age_groups": list(rec.get("age_groups") or ()),
                    "formats": list(rec.get("formats") or ()),
                    "all_age_parity": True,
                })
    return out


def build_fiba_person_dossier(
    dataset: Any,
    *,
    name: Optional[str] = None,
    person_uid: Optional[str] = None,
    recipient_tier: str = "public",
    as_of: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Synthesize a person dossier for FIBA-only players (e.g., U16-U19 national team)."""
    ctx = get_fiba_archive_context(dataset)
    if not bool(ctx.get("mounted") or ctx.get("fiba_archive_mounted")):
        return None
    uid_q = _s(person_uid)
    nm_q = _s(name)
    rec: Optional[Mapping[str, Any]] = None
    if uid_q and uid_q in (ctx.get("players_by_uid") or {}):
        rec = ctx["players_by_uid"][uid_q]
    elif nm_q and nm_q in (ctx.get("players_by_name") or {}):
        cands = ctx["players_by_name"][nm_q]
        if cands:
            rec = cands[0]
    if rec is None:
        return None
    eff_uid = _s(rec.get("person_uid")) or uid_q
    eff_name = _s(rec.get("canonical_name")) or nm_q
    trajs = lookup_person_fiba_trajectories(dataset, person_uid=eff_uid, name=eff_name, as_of=as_of)
    boxscores = [
        dict(b) for b in (ctx.get("player_boxscores") or ())
        if isinstance(b, Mapping) and (_s(b.get("person_uid")) == eff_uid or _s(b.get("player_name")) == eff_name)
    ]
    return {
        "status": "FOUND",
        "found": True,
        "not_found": False,
        "person_uid": eff_uid,
        "canonical_name": eff_name,
        "effective_tier": recipient_tier,
        "all_age_parity": True,
        "source_archive": "FIBA_NATIONAL",
        "summary": {
            "person_uid": eff_uid,
            "canonical_name": eff_name,
            "primary_role": "PLAYER",
            "team_name": _s(rec.get("team_name")),
            "age_groups": list(rec.get("age_groups") or ()),
            "formats": list(rec.get("formats") or ()),
        },
        "fiba_national_trajectories": trajs,
        "cross_competition_trajectories": trajs,
        "recent_games": boxscores,
    }
