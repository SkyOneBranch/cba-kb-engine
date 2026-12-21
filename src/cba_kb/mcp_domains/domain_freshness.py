"""8-domain domain_freshness normalization & per-game quarantine helpers (REQ-291 ENG-291-E3 / E4).

100% Python stdlib, public-safe sanitization, v3.5 backward-compatible synthesis.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

REQUIRED_DOMAINS_V3_6: Tuple[str, ...] = (
    "match_results",
    "game_logs",
    "domestic_registration",
    "foreign_registration",
    "official_announcements",
    "content_envelopes",
    "career_stats",
    "injury_availability_events",
)

ALLOWED_FRESHNESS_STATUSES: frozenset[str] = frozenset({
    "HEALTHY",
    "DEGRADED_STALE",
    "FAILED",
    "PENDING_BACKFILL",
})

DEGRADED_FRESHNESS_STATUSES: frozenset[str] = frozenset({
    "DEGRADED_STALE",
    "FAILED",
})

ALLOWED_SOURCE_PROVIDERS: frozenset[str] = frozenset({
    "cbaleague_official",
    "sina_cba_db",
    "tier_ab_media",
    "mixed_verified",
})

_DEFAULT_DOMAIN_PROVIDERS: Dict[str, str] = {
    "match_results": "cbaleague_official",
    "game_logs": "cbaleague_official",
    "domestic_registration": "cbaleague_official",
    "foreign_registration": "cbaleague_official",
    "official_announcements": "cbaleague_official",
    "content_envelopes": "tier_ab_media",
    "career_stats": "sina_cba_db",
    "injury_availability_events": "mixed_verified",
}


def _clean_opt_str(val: Any, max_len: int = 128) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s[:max_len] if s else None


def normalize_domain_freshness(
    raw_source_health: Optional[Mapping[str, Any]],
    *,
    default_observed_until: Optional[str] = None,
    default_batch_id: Optional[str] = None,
    global_is_degraded: bool = False,
    sanitize_fn: Optional[Callable[[Any], Optional[str]]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], bool]:
    """Normalize 8-domain domain_freshness dict and compute has_partial_domain_degradation.

    Backward-compatible with v3.5 snapshots lacking `domain_freshness` in `source_health.json`.
    """
    raw_df = (
        raw_source_health.get("domain_freshness")
        if isinstance(raw_source_health, Mapping) and isinstance(raw_source_health.get("domain_freshness"), Mapping)
        else {}
    )
    fallback_obs = _clean_opt_str(default_observed_until, 32)
    if not fallback_obs and isinstance(raw_source_health, Mapping):
        fallback_obs = _clean_opt_str(
            raw_source_health.get("observed_until") or raw_source_health.get("last_success_at"),
            32,
        )
    fallback_batch = _clean_opt_str(default_batch_id, 64)
    if not fallback_batch and isinstance(raw_source_health, Mapping):
        fallback_batch = _clean_opt_str(raw_source_health.get("batch_id"), 64)

    out: Dict[str, Dict[str, Any]] = {}
    has_partial_degradation = False
    for dom in REQUIRED_DOMAINS_V3_6:
        raw_entry = raw_df.get(dom)
        if isinstance(raw_entry, Mapping):
            st = str(raw_entry.get("status") or "").strip().upper()
            if st not in ALLOWED_FRESHNESS_STATUSES:
                st = "DEGRADED_STALE" if global_is_degraded else "HEALTHY"
            obs = _clean_opt_str(raw_entry.get("observed_until"), 32) or fallback_obs
            bid = _clean_opt_str(raw_entry.get("last_succeeded_batch_id"), 64) or fallback_batch
            prov = str(raw_entry.get("source_provider") or "").strip()
            if prov not in ALLOWED_SOURCE_PROVIDERS:
                prov = _DEFAULT_DOMAIN_PROVIDERS[dom]
            raw_reason = raw_entry.get("degraded_reason")
            if sanitize_fn is not None:
                reason = sanitize_fn(raw_reason)
            else:
                reason = _clean_opt_str(raw_reason, 120)
            entry: Dict[str, Any] = {
                "status": st,
                "observed_until": obs,
                "last_succeeded_batch_id": bid,
                "source_provider": prov,
                "degraded_reason": reason,
            }
        else:
            st = "DEGRADED_STALE" if (global_is_degraded and not raw_df) else "HEALTHY"
            entry = {
                "status": st,
                "observed_until": fallback_obs,
                "last_succeeded_batch_id": fallback_batch,
                "source_provider": _DEFAULT_DOMAIN_PROVIDERS[dom],
                "degraded_reason": "UPSTREAM_HEALTH_DEGRADED" if st == "DEGRADED_STALE" else None,
            }
        if entry["status"] in DEGRADED_FRESHNESS_STATUSES:
            has_partial_degradation = True
        out[dom] = entry
    return out, has_partial_degradation


def _normalize_quarantined_game_record(
    raw: Mapping[str, Any],
    *,
    match_fallback: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    gid = str(raw.get("game_id") or (match_fallback or {}).get("game_id") or "").strip()
    if not gid:
        return None
    gdate = str(raw.get("game_date") or (match_fallback or {}).get("game_date") or "").strip()[:10]
    h_oid = str(raw.get("home_org_id") or (match_fallback or {}).get("home_org_id") or "").strip()
    a_oid = str(raw.get("away_org_id") or (match_fallback or {}).get("away_org_id") or "").strip()
    reason = str(raw.get("quarantine_reason") or "UNANCHORED_PLAYER_IN_BOXSCORE").strip()
    prov = str(raw.get("source_provider") or (match_fallback or {}).get("source_provider") or "cbaleague_official").strip()
    if prov not in ALLOWED_SOURCE_PROVIDERS:
        prov = "cbaleague_official"
    rec: Dict[str, Any] = {
        "game_id": gid,
        "game_date": gdate or None,
        "home_org_id": h_oid or None,
        "away_org_id": a_oid or None,
        "quarantine_reason": reason,
        "source_provider": prov,
    }
    season = str(raw.get("season") or (match_fallback or {}).get("season") or "").strip()
    if season:
        rec["season"] = season
    for tk in ("home_team", "away_team"):
        tv = str(raw.get(tk) or (match_fallback or {}).get(tk) or "").strip()
        if tv:
            rec[tk] = tv
    return rec


def _is_unanchored_game_log_row(row: Mapping[str, Any]) -> bool:
    if row.get("unanchored") is True or row.get("is_unanchored") is True:
        return True
    if str(row.get("identity_track") or "").strip().upper() == "UNDECIDED":
        return True
    uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
    if not uid:
        return True
    return False


def apply_per_game_quarantine(
    match_results: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    sidecar_quarantined: Sequence[Mapping[str, Any]] = (),
    extra_unanchored_logs: Sequence[Mapping[str, Any]] = (),
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Quarantine entire games listed in sidecar or containing unanchored player boxscore rows.

    Returns `(active_match_results, active_game_logs, quarantined_games)`.
    Never splits a game's player rows vs team score.
    """
    match_by_gid: Dict[str, Mapping[str, Any]] = {}
    for mr in match_results or ():
        if isinstance(mr, Mapping):
            gid = str(mr.get("game_id") or "").strip()
            if gid and gid not in match_by_gid:
                match_by_gid[gid] = mr

    quarantined_by_gid: Dict[str, Dict[str, Any]] = {}
    for q_raw in sidecar_quarantined or ():
        if not isinstance(q_raw, Mapping):
            continue
        gid = str(q_raw.get("game_id") or "").strip()
        rec = _normalize_quarantined_game_record(q_raw, match_fallback=match_by_gid.get(gid))
        if rec is not None:
            quarantined_by_gid[rec["game_id"]] = rec

    # Detect matches flagged directly for unanchored player isolation
    for mr in match_results or ():
        if not isinstance(mr, Mapping):
            continue
        gid = str(mr.get("game_id") or "").strip()
        if not gid or gid in quarantined_by_gid:
            continue
        if mr.get("has_unanchored_players") is True or mr.get("quarantined") is True:
            rec = _normalize_quarantined_game_record(
                {
                    "game_id": gid,
                    "quarantine_reason": str(mr.get("quarantine_reason") or "UNANCHORED_PLAYER_IN_BOXSCORE"),
                },
                match_fallback=mr,
            )
            if rec is not None:
                quarantined_by_gid[gid] = rec

    # Detect games whose boxscore contains any unanchored player row
    for gl in (*(game_logs or ()), *(extra_unanchored_logs or ())):
        if not isinstance(gl, Mapping):
            continue
        gid = str(gl.get("game_id") or "").strip()
        if not gid or gid in quarantined_by_gid:
            continue
        if _is_unanchored_game_log_row(gl):
            mr_fb = match_by_gid.get(gid)
            rec = _normalize_quarantined_game_record(
                {
                    "game_id": gid,
                    "game_date": gl.get("game_date"),
                    "season": gl.get("season"),
                    "home_org_id": (mr_fb or {}).get("home_org_id") or gl.get("organization_id") or gl.get("team_id"),
                    "away_org_id": (mr_fb or {}).get("away_org_id") or gl.get("opponent"),
                    "quarantine_reason": "UNANCHORED_PLAYER_IN_BOXSCORE",
                    "source_provider": gl.get("source_provider") or (mr_fb or {}).get("source_provider") or "cbaleague_official",
                },
                match_fallback=mr_fb,
            )
            if rec is not None:
                quarantined_by_gid[gid] = rec

    q_gids: Set[str] = set(quarantined_by_gid.keys())
    active_matches = [
        dict(mr)
        for mr in (match_results or ())
        if isinstance(mr, Mapping) and str(mr.get("game_id") or "").strip() not in q_gids
    ]
    active_logs = [
        dict(gl)
        for gl in (game_logs or ())
        if isinstance(gl, Mapping) and str(gl.get("game_id") or "").strip() not in q_gids
    ]
    quarantined_list = [quarantined_by_gid[k] for k in sorted(quarantined_by_gid.keys())]
    return active_matches, active_logs, quarantined_list


def filter_quarantined_games_for_slate(
    quarantined_games: Sequence[Mapping[str, Any]],
    *,
    eff_from: str = "",
    eff_to: str = "",
    season_q: str = "",
    club_q: str = "",
    club_matcher: Optional[Callable[[Any, str], bool]] = None,
) -> List[Dict[str, Any]]:
    """Filter read-only quarantined_games diagnostics for a daily_slate view."""
    out: List[Dict[str, Any]] = []
    for q in quarantined_games or ():
        if not isinstance(q, Mapping):
            continue
        gdate = str(q.get("game_date") or "").strip()[:10]
        if eff_from and gdate and gdate < eff_from:
            continue
        if eff_to and gdate and gdate > eff_to:
            continue
        q_sea = str(q.get("season") or "").strip()
        if season_q and q_sea and q_sea != season_q:
            continue
        if club_q and club_matcher is not None:
            h_m = club_matcher(q.get("home_org_id") or q.get("home_team"), club_q)
            a_m = club_matcher(q.get("away_org_id") or q.get("away_team"), club_q)
            if not (h_m or a_m):
                continue
        out.append(dict(q))
    return out


def extract_health_and_quarantined_from_files(
    files: Mapping[str, bytes],
    *,
    jsonl_parser: Callable[[bytes], List[Dict[str, Any]]],
) -> Tuple[Optional[Dict[str, Any]], Optional[List[Dict[str, Any]]]]:
    """Extract optional source_health.json and quarantined_games.jsonl/.json from a file map."""
    import json

    sh = json.loads(files["source_health.json"].decode("utf-8")) if "source_health.json" in files else None
    if "quarantined_games.jsonl" in files:
        qg = jsonl_parser(files["quarantined_games.jsonl"])
    elif "quarantined_games.json" in files:
        qg = json.loads(files["quarantined_games.json"].decode("utf-8"))
    else:
        qg = None
    return sh, qg


def _read_sibling_source_health_bytes(source_root: Any) -> Optional[bytes]:
    if source_root is None:
        return None
    from pathlib import Path
    import json

    sr = Path(source_root)
    cands = [sr, sr.parent]
    if sr.parent.name == "snapshots":
        cands.append(sr.parent.parent)
    try:
        sr_res = sr.resolve()
        cands.extend([sr_res, sr_res.parent])
        if sr_res.parent.name == "snapshots":
            cands.append(sr_res.parent.parent)
    except OSError:
        pass
    seen = set()
    for cand in cands:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        p = cand / "source_health.json"
        try:
            if p.is_file() and not p.is_symlink() and p.stat().st_size <= 262144:
                raw = p.read_bytes()
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, Mapping):
                    return raw
        except (OSError, ValueError):
            continue
    return None


def stage_per_game_quarantine_and_health(
    staging: Any,
    files: Mapping[str, bytes],
    match_results_list: List[Dict[str, Any]],
    norm_games: List[Dict[str, Any]],
    *,
    load_table_rows: Callable[..., List[Dict[str, Any]]],
    parse_rows: Callable[[bytes], List[Dict[str, Any]]],
    atomic_write: Callable[[Any, bytes], Any],
    to_jsonl: Callable[[Sequence[Mapping[str, Any]]], bytes],
    source_root: Any = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Run per-game quarantine over sidecar + unanchored raw game logs and stage health/quarantine files."""
    raw_sidecar = load_table_rows(staging, ("quarantined_games.jsonl", "quarantined_games.json"), ())
    if not raw_sidecar:
        for qk in ("quarantined_games.jsonl", "quarantined_games.json"):
            if qk in files:
                raw_sidecar.extend(parse_rows(files[qk]))
    resolved_game_players = {
        (str(g.get("game_id") or "").strip(), str(g.get("player_name") or "").strip())
        for g in norm_games
        if isinstance(g, Mapping) and str(g.get("person_uid") or "").strip()
    }
    raw_unanchored_glogs: List[Dict[str, Any]] = []
    for gk, gb in files.items():
        if gk in ("game_logs.jsonl", "game_logs.json") or (gk.startswith("game_logs/") and gk.endswith((".jsonl", ".json"))):
            for rg in parse_rows(gb):
                if not isinstance(rg, Mapping):
                    continue
                explicit_unanch = (
                    rg.get("unanchored") is True
                    or rg.get("is_unanchored") is True
                    or str(rg.get("identity_track") or "").strip().upper() == "UNDECIDED"
                )
                rg_uid = str(rg.get("person_uid") or rg.get("player_uid") or "").strip()
                rg_gid = str(rg.get("game_id") or "").strip()
                rg_name = str(rg.get("player_name") or "").strip()
                if explicit_unanch or (not rg_uid and rg_gid and (rg_gid, rg_name) not in resolved_game_players):
                    raw_unanchored_glogs.append(dict(rg))
    active_matches, active_games, quarantined_list = apply_per_game_quarantine(
        match_results_list, norm_games, raw_sidecar, extra_unanchored_logs=raw_unanchored_glogs
    )
    if quarantined_list or (staging / "quarantined_games.jsonl").is_file():
        atomic_write(staging / "quarantined_games.jsonl", to_jsonl(quarantined_list))
    if not (staging / "source_health.json").is_file():
        sh_raw = files.get("source_health.json") or _read_sibling_source_health_bytes(source_root)
        if sh_raw is not None:
            atomic_write(staging / "source_health.json", sh_raw)
    return active_matches, active_games, quarantined_list


def resolve_dataset_domain_freshness(
    dataset: Any,
    *,
    upstream_health: Optional[Mapping[str, Any]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], bool, Dict[str, Any]]:
    """Compute tri-surface consistent 8-domain domain_freshness and has_partial_domain_degradation."""
    import os
    from .upstream_health import _parse_safe_semver, _sanitize_upstream_error_token, probe_upstream_collector_health

    uh = dict(upstream_health) if isinstance(upstream_health, Mapping) else dict(
        probe_upstream_collector_health(shard_dir=getattr(dataset, "_shard_dir", None))
    )
    ds_sh = getattr(dataset, "source_health", None)
    obs_until = getattr(dataset, "observed_until", None)
    env_override = bool(os.environ.get("CBA_KB_APPROVED_RUNTIME_DIR", "").strip())
    if env_override and isinstance(uh.get("domain_freshness"), Mapping):
        df, has_part = normalize_domain_freshness(
            {"domain_freshness": uh["domain_freshness"]},
            default_observed_until=obs_until,
            global_is_degraded=bool(uh.get("is_degraded") is True),
            sanitize_fn=_sanitize_upstream_error_token,
        )
    elif isinstance(ds_sh, Mapping) and ds_sh:
        df, has_part = normalize_domain_freshness(
            ds_sh,
            default_observed_until=obs_until,
            global_is_degraded=bool(ds_sh.get("is_degraded") is True or uh.get("is_degraded") is True),
            sanitize_fn=_sanitize_upstream_error_token,
        )
    elif isinstance(uh.get("domain_freshness"), Mapping):
        df, has_part = normalize_domain_freshness(
            {"domain_freshness": uh["domain_freshness"]},
            default_observed_until=obs_until,
            global_is_degraded=bool(uh.get("is_degraded") is True),
            sanitize_fn=_sanitize_upstream_error_token,
        )
    else:
        df, has_part = normalize_domain_freshness(
            None,
            default_observed_until=obs_until,
            global_is_degraded=bool(uh.get("is_degraded") is True),
            sanitize_fn=_sanitize_upstream_error_token,
        )
    if isinstance(ds_sh, Mapping):
        if uh.get("collector_version") is None:
            ds_ver = _parse_safe_semver(ds_sh.get("collector_version"))
            if ds_ver is not None:
                uh["collector_version"] = ds_ver
        if uh.get("last_status") in (None, "UNKNOWN") and ds_sh.get("last_status"):
            uh["last_status"] = str(ds_sh.get("last_status")).strip().upper()
            if isinstance(ds_sh.get("consecutive_failures"), int) and not isinstance(ds_sh.get("consecutive_failures"), bool):
                uh["consecutive_failures"] = ds_sh["consecutive_failures"]
            if ds_sh.get("is_degraded") is True:
                uh["is_degraded"] = True
    uh["domain_freshness"] = df
    uh["has_partial_domain_degradation"] = has_part
    if has_part:
        uh["is_degraded"] = True
    return df, has_part, uh
