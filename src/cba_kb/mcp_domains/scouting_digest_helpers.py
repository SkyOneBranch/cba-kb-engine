"""Scouting digest, player trajectory, and shared efficiency helpers (ENG-299-E1 / ENG-299-E2).

100% Python stdlib. Enforces:
- Strict identity isolation: non-empty person_uid matches ONLY exact uid (never merges a known
  different person_uid by player_name); empty-uid unlinked rows go ONLY to
  ``candidate_unlinked_games`` / ``candidate_trajectories``.
- Strict per-competition isolation: ``per_competition_summaries`` keyed by ``competition_code``;
  top-level ``position_percentiles`` uses ONLY ``primary_competition``'s own ``window_summary``.
- Strict ``date_to`` peer cutoff: every peer game at every fallback level satisfies
  ``not date_to or (bool(gd) and gd <= date_to)``; returns honest ``UNKNOWN`` when < 2 peers.
- Dynamic attribute lookup on ``multi_competition_and_pulse`` so ``monkeypatch`` /
  ``unittest.mock.patch.object`` continues working transparently.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..game_stats import build_team_org_resolver, resolve_team_org_id
from . import multi_competition_and_pulse as _mcp_mod
from .tier_guardrails import _sanitize_value_for_tier, record_visible_to_tier, stat_visible_to_tier

__all__ = [
    "compute_player_trajectory",
    "compute_scouting_watchlist_digest",
]

_CONFIRMED_LINK_TOKENS = frozenset({
    "CONFIRMED", "LINK_APPROVED_HUMAN", "AUTO_HIGH_CONFIDENCE", "EXACT_UID_MATCH", "VERIFIED", "APPROVED",
})


def _s(v: Any) -> str:
    return str(v or "").strip()


def _ymd(v: Any) -> str:
    return _s(v)[:10]


def _log_uid(row: Mapping[str, Any]) -> str:
    return _s(row.get("person_uid") or row.get("player_uid"))


def _log_eid(row: Mapping[str, Any]) -> str:
    return _s(row.get("player_entity_id") or row.get("fiba_player_id") or row.get("player_id"))


def _log_org_id(row: Mapping[str, Any], org_res: Mapping[str, str]) -> str:
    return (
        _s(row.get("organization_id"))
        or resolve_team_org_id(None, row.get("team_id"), row.get("team_name"), resolver=org_res)
        or _s(row.get("team_id"))
    )


def _num(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pick_num(row: Mapping[str, Any], *keys: str) -> Optional[float]:
    for src in (row, row.get("metrics"), row.get("stats")):
        if isinstance(src, Mapping):
            for k in keys:
                if k in src and src[k] is not None and (v := _num(src[k])) is not None:
                    return v
    return None


def _parse_minutes(row: Mapping[str, Any]) -> Optional[float]:
    srcs = [s for s in (row, row.get("metrics"), row.get("stats")) if isinstance(s, Mapping)]
    for src in srcs:
        for k in ("minutes", "minutes_played", "playing_time_minutes", "mins", "min"):
            raw = src.get(k)
            if raw is None or isinstance(raw, bool):
                continue
            if isinstance(raw, (int, float)):
                return float(raw)
            s = str(raw).strip()
            if ":" in s:
                parts = s.split(":")
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    return round(int(parts[0]) + int(parts[1]) / 60.0, 2)
            if s and (v := _num(s)) is not None:
                return v
    sec = _pick_num(row, "seconds_played")
    return round(sec / 60.0, 2) if sec is not None else None


def _compute_efficiency(logs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    games = len(logs)
    pts_vals = [_pick_num(r, "points", "pts") for r in logs]
    reb_vals = [_pick_num(r, "rebounds", "reb") for r in logs]
    ast_vals = [_pick_num(r, "assists", "ast") for r in logs]
    fgm_vals = [_pick_num(r, "field_goals_made", "fgm") for r in logs]
    fga_vals = [_pick_num(r, "field_goals_attempted", "fga") for r in logs]
    fg3m_vals = [_pick_num(r, "three_point_made", "fg3m", "tpm") for r in logs]
    fta_vals = [_pick_num(r, "free_throws_attempted", "fta") for r in logs]
    pts = sum(v or 0.0 for v in pts_vals)
    reb = sum(v or 0.0 for v in reb_vals)
    ast = sum(v or 0.0 for v in ast_vals)
    has_pts = games > 0 and all(v is not None for v in pts_vals)
    has_fga = games > 0 and all(v is not None for v in fga_vals) and sum(v or 0.0 for v in fga_vals) > 0
    has_fgm = games > 0 and all(v is not None for v in fgm_vals)
    has_fg3m = games > 0 and all(v is not None for v in fg3m_vals)
    has_fta = games > 0 and all(v is not None for v in fta_vals)
    fga_tot = sum(v or 0.0 for v in fga_vals) if has_fga else 0.0
    fgm_tot = sum(v or 0.0 for v in fgm_vals) if has_fgm else 0.0
    fg3m_tot = sum(v or 0.0 for v in fg3m_vals) if has_fg3m else 0.0
    fg3m_known = sum(v for v in fg3m_vals if v is not None)
    fta_tot = sum(v or 0.0 for v in fta_vals) if has_fta else 0.0
    efg_pct = (
        round((fgm_tot + 0.5 * fg3m_tot) / fga_tot, 4)
        if (has_fga and has_fgm and has_fg3m and fga_tot > 0)
        else None
    )
    ts_den = 2.0 * (fga_tot + 0.44 * fta_tot)
    ts_pct = round(pts / ts_den, 4) if (has_pts and has_fga and has_fta and ts_den > 0) else None
    min_vals = [_parse_minutes(r) for r in logs]
    known_mins = [v for v in min_vals if v is not None]
    min_tot = round(sum(known_mins), 2) if known_mins else None
    min_pg = round(sum(known_mins) / len(known_mins), 2) if known_mins else None
    q4_vals = [v for r in logs if (v := _pick_num(r, "q4_points")) is not None]
    return {
        "games": games, "points_total": int(round(pts)),
        "points_per_game": round(pts / games, 2) if games else 0.0,
        "minutes_total": min_tot, "minutes_per_game": min_pg,
        "rebounds_total": int(round(reb)), "assists_total": int(round(ast)),
        "three_point_made_total": int(round(fg3m_known)), "efg_pct": efg_pct, "ts_pct": ts_pct,
        "q4_points_total": int(round(sum(q4_vals))) if q4_vals else 0,
    }


def _resolve_org_id(dataset: Any, query: Optional[str]) -> Optional[str]:
    q = _s(query)
    if not q:
        return None
    q_up = q.upper()
    for o in getattr(dataset, "organizations", ()) or ():
        if not isinstance(o, Mapping):
            continue
        oid = _s(o.get("organization_id"))
        if oid.upper() == q_up:
            return oid
        names = [_s(o.get("canonical_name")), _s(o.get("short_name"))] + [_s(a) for a in (o.get("aliases") or ())]
        if any(n and (n == q or q in n) for n in names):
            return oid
    return None


def _resolve_person_uid(dataset: Any, arguments: Mapping[str, Any]) -> str:
    uid = _s(arguments.get("person_uid"))
    if uid:
        return uid
    nm = _s(arguments.get("name") or arguments.get("player_name"))
    if not nm:
        return ""
    for p in getattr(dataset, "persons", ()) or ():
        if not isinstance(p, Mapping):
            continue
        if _s(p.get("canonical_name")) == nm or nm in {_s(a) for a in (p.get("aliases") or ())}:
            return _s(p.get("person_uid"))
    return ""


def _is_confirmed_trajectory(tr: Mapping[str, Any]) -> bool:
    conf = _s(tr.get("link_confidence")).upper()
    st = _s(tr.get("link_status")).upper()
    if conf:
        return conf in _CONFIRMED_LINK_TOKENS
    if st:
        return st in _CONFIRMED_LINK_TOKENS
    return False


def _norm_pos(raw: Any) -> str:
    s = _s(raw).upper()
    if not s:
        return ""
    if any(t in s for t in ("PG", "SG", "GUARD", "后卫")) or s == "G":
        return "G"
    if any(t in s for t in ("SF", "PF", "FORWARD", "前锋")) or s == "F":
        return "F"
    if any(t in s for t in ("CENTER", "中锋")) or s == "C":
        return "C"
    return s


def _pct_rank(vals: Sequence[float], target: Optional[float]) -> Optional[float]:
    if target is None or len(vals) < 2:
        return None
    return round(100.0 * sum(1 for v in vals if v <= target) / len(vals), 1)


def _comp_code(row: Mapping[str, Any], default: str = "CBA") -> str:
    return _s(row.get("competition_code") or row.get("competition")) or default


def _compute_efficiency_delta(
    win_eff: Mapping[str, Any],
    base_eff: Optional[Mapping[str, Any]],
) -> Dict[str, Optional[float]]:
    return {
        "ppg_delta": (
            round(win_eff["points_per_game"] - base_eff["points_per_game"], 2)
            if (base_eff and base_eff["games"] > 0 and win_eff["games"] > 0)
            else None
        ),
        "minutes_delta": (
            round(win_eff["minutes_per_game"] - base_eff["minutes_per_game"], 2)
            if (base_eff and win_eff["minutes_per_game"] is not None and base_eff["minutes_per_game"] is not None)
            else None
        ),
        "efg_delta": (
            round(win_eff["efg_pct"] - base_eff["efg_pct"], 4)
            if (base_eff and win_eff["efg_pct"] is not None and base_eff["efg_pct"] is not None)
            else None
        ),
        "ts_delta": (
            round(win_eff["ts_pct"] - base_eff["ts_pct"], 4)
            if (base_eff and win_eff["ts_pct"] is not None and base_eff["ts_pct"] is not None)
            else None
        ),
    }


def _collect_person_trajectories(
    dataset: Any,
    fiba_ctx: Mapping[str, Any],
    *,
    uid: str,
    cname: str,
    as_of: Any = None,
    tier: str = "public",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], Set[str]]:
    """Collect and strictly segregate confirmed vs candidate trajectories (excluding foreign person_uids)."""
    cross_raw = list(_mcp_mod.lookup_person_cross_trajectories(dataset, person_uid=uid or None, name=cname or None, as_of=as_of))
    fiba_raw = list(_mcp_mod.lookup_person_fiba_trajectories(dataset, person_uid=uid or None, name=cname or None, as_of=as_of))

    # Also read trajectories directly from fiba_ctx so monkeypatching
    # multi_competition_and_pulse.get_fiba_archive_context alone works 100%.
    seen_fiba_keys: Set[Tuple[str, ...]] = set()
    fiba_merged: List[Dict[str, Any]] = []

    def _fiba_traj_key(tr: Mapping[str, Any]) -> Tuple[str, ...]:
        tid = _s(tr.get("trajectory_id"))
        if tid:
            return ("TID", tid)
        return (
            _s(tr.get("person_uid")),
            _log_eid(tr),
            _s(tr.get("player_name")),
            _comp_code(tr, ""),
            _s(tr.get("age_group")),
            _s(tr.get("format")),
            _s(tr.get("game_id")),
        )

    for src_tr in fiba_raw + list(fiba_ctx.get("trajectories") or ()):
        if not isinstance(src_tr, Mapping) or not record_visible_to_tier(src_tr, tier):
            continue
        tu = _s(src_tr.get("person_uid") or src_tr.get("linked_person_uid"))
        tn = _s(src_tr.get("player_name") or src_tr.get("normalized_name"))
        if uid and tu and tu != uid:
            continue
        if not ((uid and tu == uid) or (not tu and cname and tn == cname)):
            continue
        k = _fiba_traj_key(src_tr)
        if k not in seen_fiba_keys:
            seen_fiba_keys.add(k)
            fiba_merged.append(dict(src_tr))

    cross_filtered: List[Dict[str, Any]] = []
    for tr in cross_raw:
        if not isinstance(tr, Mapping):
            continue
        tu = _s(tr.get("person_uid") or tr.get("linked_person_uid"))
        if uid and tu and tu != uid:
            continue
        cross_filtered.append(dict(tr))

    confirmed: List[Dict[str, Any]] = []
    candidate: List[Dict[str, Any]] = []
    confirmed_eids: Set[str] = set()
    for tr in cross_filtered + fiba_merged:
        tu = _s(tr.get("person_uid") or tr.get("linked_person_uid"))
        if uid and tu == uid and _is_confirmed_trajectory(tr):
            confirmed.append(tr)
            if eid := _log_eid(tr):
                confirmed_eids.add(eid)
            for oeid in tr.get("observed_entity_ids") or ():
                if _s(oeid):
                    confirmed_eids.add(_s(oeid))
        else:
            candidate.append(tr)
    return confirmed, candidate, fiba_merged, cross_filtered, confirmed_eids


def compute_player_trajectory(
    dataset: Any,
    arguments: Mapping[str, Any],
    *,
    tier: str = "public",
) -> Dict[str, Any]:
    """Unified player trajectory across CBA, Round 4 non-CBA, and FIBA (15-tool lock compliant)."""
    uid = _resolve_person_uid(dataset, arguments)
    cname = _s(arguments.get("name") or arguments.get("player_name"))
    if uid and not cname:
        for p in getattr(dataset, "persons", ()) or ():
            if isinstance(p, Mapping) and _s(p.get("person_uid")) == uid:
                cname = _s(p.get("canonical_name"))
                break
    fiba_ctx = _mcp_mod.get_fiba_archive_context(dataset)
    confirmed, candidate, fiba_tr, cross_tr, _ = _collect_person_trajectories(
        dataset, fiba_ctx, uid=uid, cname=cname, as_of=arguments.get("as_of"), tier=tier,
    )
    all_tr = list(cross_tr) + list(fiba_tr)
    return _sanitize_value_for_tier({
        "status": "FOUND" if all_tr else "NOT_FOUND",
        "mode": _s(arguments.get("mode") or "player_trajectory"),
        "person_uid": uid or None,
        "canonical_name": cname or uid or None,
        "all_age_parity": True,
        "confirmed_trajectories": confirmed,
        "candidate_trajectories": candidate,
        "fiba_national_trajectories": fiba_tr,
        "cross_competition_trajectories": cross_tr,
        "effective_tier": tier,
    }, tier)


def _format_window_game(g: Mapping[str, Any], comp: str) -> Dict[str, Any]:
    return {
        "game_id": _s(g.get("game_id")),
        "game_date": _ymd(g.get("game_date")),
        "competition_code": comp,
        "points": _pick_num(g, "points", "pts"),
        "rebounds": _pick_num(g, "rebounds", "reb"),
        "assists": _pick_num(g, "assists", "ast"),
    }


def _compute_peer_percentiles(
    *,
    uid: str,
    cname: str,
    pos: str,
    comp: str,
    win_eff: Mapping[str, Any],
    vis_cba: Sequence[Mapping[str, Any]],
    vis_fiba: Sequence[Mapping[str, Any]],
    person_by_uid: Mapping[str, Mapping[str, Any]],
    date_from: str,
    date_to: str,
) -> Dict[str, Any]:
    empty = {"points_per_game": None, "minutes_per_game": None, "efg_pct": None, "ts_pct": None}
    cutoff_out = date_to or None
    if not pos:
        return {
            "status": "UNKNOWN", "competition": comp or None, "position": None,
            "peer_count": 0, "cutoff_date": cutoff_out, "reason": "POSITION_UNKNOWN",
            "percentiles": empty,
        }

    pool = (
        vis_cba
        if comp == "CBA"
        else [r for r in vis_fiba if _comp_code(r, "FIBA") == comp]
    )

    def _within_cutoff(gd: str) -> bool:
        return (not date_to) or (bool(gd) and gd <= date_to)

    def _in_win(gd: str) -> bool:
        if date_from and (not gd or gd < date_from):
            return False
        if date_to and (not gd or gd > date_to):
            return False
        return True

    scopes: Tuple[Tuple[str, bool], ...] = (("WINDOW", True), ("TO_CUTOFF", False)) if date_from else (("WINDOW", True),)
    last_peer_count = 0
    for scope_label, window_only in scopes:
        by_peer: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
        for r in pool:
            gd = _ymd(r.get("game_date"))
            if not _within_cutoff(gd):
                continue
            if window_only and (date_from or date_to) and not _in_win(gd):
                continue
            r_uid = _log_uid(r)
            r_name = _s(r.get("player_name"))
            # Exclude unlinked same-name candidate rows so target is never double-counted as own peer.
            if not r_uid and cname and r_name == cname:
                continue
            r_eid = _log_eid(r)
            pk = r_uid or (f"EID:{r_eid}" if r_eid else (f"NAME:{r_name}" if r_name else ""))
            if not pk:
                continue
            rpos = _norm_pos(r.get("position") or (person_by_uid.get(r_uid) or {}).get("position"))
            if rpos == pos:
                by_peer[pk].append(r)
        last_peer_count = len(by_peer)
        if last_peer_count >= 2:
            if win_eff["games"] <= 0:
                return {
                    "status": "UNKNOWN", "competition": comp, "position": pos,
                    "peer_count": last_peer_count, "cutoff_date": cutoff_out,
                    "reason": "NO_CONFIRMED_GAMES_IN_WINDOW", "percentiles": empty,
                }
            effs = [_compute_efficiency(rows) for rows in by_peer.values()]
            return {
                "status": "FOUND", "competition": comp, "position": pos,
                "peer_count": last_peer_count, "cutoff_date": cutoff_out,
                "peer_window_scope": scope_label,
                "percentiles": {
                    "points_per_game": _pct_rank([e["points_per_game"] for e in effs if e["games"] > 0], win_eff["points_per_game"]),
                    "minutes_per_game": _pct_rank([e["minutes_per_game"] for e in effs if e["minutes_per_game"] is not None], win_eff["minutes_per_game"]),
                    "efg_pct": _pct_rank([e["efg_pct"] for e in effs if e["efg_pct"] is not None], win_eff["efg_pct"]),
                    "ts_pct": _pct_rank([e["ts_pct"] for e in effs if e["ts_pct"] is not None], win_eff["ts_pct"]),
                },
            }

    return {
        "status": "UNKNOWN", "competition": comp or None, "position": pos,
        "peer_count": last_peer_count, "cutoff_date": cutoff_out,
        "reason": "INSUFFICIENT_SAME_COMPETITION_POSITION_PEERS", "percentiles": empty,
    }


def compute_scouting_watchlist_digest(
    dataset: Any, arguments: Mapping[str, Any], *, tier: str = "public",
) -> Dict[str, Any]:
    """Generate cross-competition weekly scouting digest with strict identity, competition & date_to isolation."""
    uids = [_s(u) for u in (arguments.get("person_uids") or ()) if _s(u)]
    if not uids and _s(arguments.get("person_uid")):
        uids = [_s(arguments.get("person_uid"))]
    date_from, date_to = _ymd(arguments.get("date_from")), _ymd(arguments.get("date_to"))
    club_oid = _resolve_org_id(dataset, arguments.get("club") or arguments.get("organization_id"))
    org_res = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    person_by_uid = {
        _s(p.get("person_uid")): p
        for p in (getattr(dataset, "persons", ()) or ())
        if isinstance(p, Mapping) and _s(p.get("person_uid"))
    }
    fiba_ctx = _mcp_mod.get_fiba_archive_context(dataset) or {}
    fiba_match_meta = {
        _s(m.get("game_id")): (_ymd(m.get("game_date")), _comp_code(m, "FIBA"))
        for m in (fiba_ctx.get("matches") or ())
        if isinstance(m, Mapping) and _s(m.get("game_id"))
    }
    vis_cba = [
        g for g in (getattr(dataset, "game_logs", ()) or ())
        if isinstance(g, Mapping)
        and stat_visible_to_tier(g, tier)
        and (not club_oid or _log_org_id(g, org_res) == club_oid)
    ]
    vis_fiba: List[Dict[str, Any]] = []
    for fb in (fiba_ctx.get("player_boxscores") or ()):
        if not isinstance(fb, Mapping) or not record_visible_to_tier(fb, tier):
            continue
        gd, mcomp = fiba_match_meta.get(_s(fb.get("game_id")), ("", "FIBA"))
        row = dict(fb)
        if gd and not _ymd(row.get("game_date")):
            row["game_date"] = gd
        if not _s(row.get("competition_code") or row.get("competition")):
            row["competition_code"] = mcomp or "FIBA"
        vis_fiba.append(row)

    def _within_cutoff(gd: str) -> bool:
        return (not date_to) or (bool(gd) and gd <= date_to)

    def _in_win(gd: str) -> bool:
        if date_from and (not gd or gd < date_from):
            return False
        if date_to and (not gd or gd > date_to):
            return False
        return True

    players_out: List[Dict[str, Any]] = []
    for uid in uids:
        p = person_by_uid.get(uid, {})
        cname = _s(p.get("canonical_name")) or uid
        confirmed_tr, candidate_tr, _fiba_tr, _cross_tr, confirmed_eids = _collect_person_trajectories(
            dataset, fiba_ctx, uid=uid, cname=cname, tier=tier,
        )
        for extra_k in ("fiba_player_entity_ids", "confirmed_fiba_entity_ids"):
            for eid in p.get(extra_k) or ():
                if _s(eid):
                    confirmed_eids.add(_s(eid))

        all_cba = [g for g in vis_cba if _log_uid(g) == uid]
        all_fiba_confirmed: List[Dict[str, Any]] = []
        candidate_unlinked_all: List[Dict[str, Any]] = []
        for fb in vis_fiba:
            fb_uid = _log_uid(fb)
            if fb_uid:
                if fb_uid == uid:
                    all_fiba_confirmed.append(fb)
                # Known different person_uid != uid is strictly excluded everywhere!
                continue
            fb_eid = _log_eid(fb)
            if fb_eid and fb_eid in confirmed_eids:
                all_fiba_confirmed.append(fb)
            elif cname and _s(fb.get("player_name")) == cname:
                candidate_unlinked_all.append(fb)

        cba_win = [g for g in all_cba if _in_win(_ymd(g.get("game_date")))]
        fiba_win = [fb for fb in all_fiba_confirmed if _in_win(_ymd(fb.get("game_date")))]
        candidate_unlinked_win = [fb for fb in candidate_unlinked_all if _in_win(_ymd(fb.get("game_date")))]
        candidate_unlinked_games = [
            {
                "game_id": _s(fb.get("game_id")),
                "game_date": _ymd(fb.get("game_date")),
                "competition_code": _comp_code(fb, "FIBA"),
                "player_name": _s(fb.get("player_name")),
                "player_entity_id": _log_eid(fb) or None,
                "person_uid": None,
                "points": _pick_num(fb, "points", "pts"),
                "rebounds": _pick_num(fb, "rebounds", "reb"),
                "assists": _pick_num(fb, "assists", "ast"),
                "link_status": "UNLINKED_CANDIDATE",
                "included_in_confirmed_stats": False,
            }
            for fb in candidate_unlinked_win
        ]

        # Ensure unlinked same-name games are also surfaced in candidate_trajectories if not already represented.
        existing_cand_eids = {_log_eid(t) for t in candidate_tr if _log_eid(t)}
        existing_cand_gids = {_s(t.get("game_id")) for t in candidate_tr if _s(t.get("game_id"))}
        for fb in candidate_unlinked_win:
            fb_eid, fb_gid = _log_eid(fb), _s(fb.get("game_id"))
            if (fb_eid and fb_eid in existing_cand_eids) or (fb_gid and fb_gid in existing_cand_gids):
                continue
            candidate_tr.append({
                "person_uid": "",
                "player_entity_id": fb_eid or None,
                "player_name": _s(fb.get("player_name")),
                "competition_code": _comp_code(fb, "FIBA"),
                "game_id": fb_gid,
                "game_date": _ymd(fb.get("game_date")),
                "link_status": "UNLINKED_CANDIDATE",
                "link_confidence": "CANDIDATE",
                "visibility": "public_safe",
            })

        all_window_logs = list(cba_win) + list(fiba_win)
        all_vis = list(all_cba) + list(all_fiba_confirmed)
        base_logs = (
            [g for g in all_vis if _ymd(g.get("game_date")) and _ymd(g.get("game_date")) < date_from]
            if date_from
            else [g for g in all_vis if _within_cutoff(_ymd(g.get("game_date")))]
        )
        win_eff = _compute_efficiency(all_window_logs)
        base_eff = _compute_efficiency(base_logs) if base_logs else None
        ev_gids = sorted({_s(g.get("game_id")) for g in all_window_logs if _s(g.get("game_id"))})
        pos = _norm_pos(p.get("position")) or next(
            (_norm_pos(r.get("position")) for r in all_window_logs + all_vis + confirmed_tr if _norm_pos(r.get("position"))),
            "",
        )

        # Per-competition strict isolation
        win_by_comp: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
        all_by_comp: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
        for g in all_cba:
            all_by_comp[_comp_code(g, "CBA")].append(g)
        for fb in all_fiba_confirmed:
            all_by_comp[_comp_code(fb, "FIBA")].append(fb)
        for g in cba_win:
            win_by_comp[_comp_code(g, "CBA")].append(g)
        for fb in fiba_win:
            win_by_comp[_comp_code(fb, "FIBA")].append(fb)

        per_comp_summaries: Dict[str, Dict[str, Any]] = {}
        for cc in sorted(win_by_comp):
            c_win = win_by_comp[cc]
            c_all = all_by_comp.get(cc, [])
            c_base = (
                [g for g in c_all if _ymd(g.get("game_date")) and _ymd(g.get("game_date")) < date_from]
                if date_from
                else [g for g in c_all if _within_cutoff(_ymd(g.get("game_date")))]
            )
            c_win_eff = _compute_efficiency(c_win)
            c_base_eff = _compute_efficiency(c_base) if c_base else None
            c_pct = _compute_peer_percentiles(
                uid=uid, cname=cname, pos=pos, comp=cc, win_eff=c_win_eff,
                vis_cba=vis_cba, vis_fiba=vis_fiba, person_by_uid=person_by_uid,
                date_from=date_from, date_to=date_to,
            )
            per_comp_summaries[cc] = {
                "competition_code": cc,
                "games_in_window": len(c_win),
                "evidence_game_ids": sorted({_s(g.get("game_id")) for g in c_win if _s(g.get("game_id"))}),
                "window_summary": c_win_eff,
                "efficiency_delta": _compute_efficiency_delta(c_win_eff, c_base_eff),
                "window_games": [_format_window_game(g, cc) for g in c_win[:10]],
                "position_percentiles": c_pct,
            }

        primary_comp = (
            _comp_code(fiba_win[0], "FIBA")
            if fiba_win
            else ("CBA" if cba_win else (_comp_code(all_fiba_confirmed[0], "FIBA") if all_fiba_confirmed else "CBA"))
        )
        if primary_comp in per_comp_summaries:
            top_position_percentiles = per_comp_summaries[primary_comp]["position_percentiles"]
        else:
            top_position_percentiles = _compute_peer_percentiles(
                uid=uid, cname=cname, pos=pos, comp=primary_comp, win_eff=_compute_efficiency([]),
                vis_cba=vis_cba, vis_fiba=vis_fiba, person_by_uid=person_by_uid,
                date_from=date_from, date_to=date_to,
            )

        window_games_out = [
            _format_window_game(g, _comp_code(g, "CBA")) for g in cba_win
        ] + [
            _format_window_game(fb, _comp_code(fb, "FIBA")) for fb in fiba_win
        ]
        players_out.append({
            "person_uid": uid,
            "canonical_name": cname,
            "position": pos or None,
            "primary_competition": primary_comp,
            "games_in_window": len(all_window_logs),
            "cba_games_in_window": len(cba_win),
            "fiba_games_in_window": len(fiba_win),
            "evidence_game_ids": ev_gids,
            "window_summary": win_eff,
            "efficiency_delta": _compute_efficiency_delta(win_eff, base_eff),
            "window_games": window_games_out[:10],
            "position_percentiles": top_position_percentiles,
            "per_competition_summaries": per_comp_summaries,
            "candidate_unlinked_games": candidate_unlinked_games,
            "confirmed_trajectories": confirmed_tr,
            "candidate_trajectories": candidate_tr,
        })

    return _sanitize_value_for_tier({
        "status": "FOUND" if players_out else "NOT_FOUND",
        "mode": "scouting_watchlist_digest",
        "date_from": date_from or None,
        "date_to": date_to or None,
        "all_age_parity": True,
        "players": players_out,
        "effective_tier": tier,
    }, tier)
