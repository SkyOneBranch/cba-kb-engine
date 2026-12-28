"""Stage 4 (REQ-270 E3/E4/E5) 21-club honest slots, privacy filters & deterministic comparisons."""
from __future__ import annotations

import copy
from bisect import bisect_left, bisect_right
from datetime import datetime, timezone
import math
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _valid_sourced_url(raw_url: Any) -> bool:
    from ..refresh_inputs import _url_host

    u = str(raw_url or "").strip()
    if not u:
        return False
    return _url_host(u) is not None


def _valid_sourced_sha(raw_sha: Any, verified_shas: Optional[Set[str] | frozenset[str]]) -> bool:
    sha = str(raw_sha or "").strip()
    if not _HEX64_RE.fullmatch(sha):
        return False
    if verified_shas is not None:
        return sha in {str(s).strip() for s in verified_shas}
    return True


def build_club_honest_slots(
    org_id: str,
    club_honor_entry: Optional[Mapping[str, Any]],
    *,
    verified_shas: Optional[Set[str] | frozenset[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Build 21-club honest slots for retired_jerseys and historical_head_coaches."""
    entry = club_honor_entry if isinstance(club_honor_entry, Mapping) else {}
    rj_items = [
        copy.deepcopy(dict(x))
        for x in (entry.get("retired_jerseys") or ())
        if isinstance(x, Mapping)
        and _valid_sourced_sha(x.get("raw_sha256"), verified_shas)
        and _valid_sourced_url(x.get("source_url"))
        and str(x.get("quote_span") or "").strip()
    ]
    hhc_items = [
        copy.deepcopy(dict(x))
        for x in (entry.get("historical_head_coaches") or ())
        if isinstance(x, Mapping)
        and _valid_sourced_sha(x.get("raw_sha256"), verified_shas)
        and _valid_sourced_url(x.get("source_url"))
        and str(x.get("quote_span") or "").strip()
    ]

    retired_jerseys = (
        {"coverage_status": "SOURCED", "notice_zh": None, "items": rj_items}
        if rj_items
        else {
            "coverage_status": "UNCOLLECTED_PENDING_SOURCE_ACQUISITION",
            "notice_zh": "暂未收录官方出处",
            "items": [],
        }
    )
    historical_head_coaches = (
        {"coverage_status": "SOURCED", "notice_zh": None, "items": hhc_items}
        if hhc_items
        else {
            "coverage_status": "UNCOLLECTED_PENDING_SOURCE_ACQUISITION",
            "notice_zh": "暂未收录官方出处",
            "items": [],
        }
    )
    return {
        "retired_jerseys": retired_jerseys,
        "historical_head_coaches": historical_head_coaches,
    }


def filter_public_relationships(
    relationships: Sequence[Mapping[str, Any]],
    *,
    person_uid: str,
    minor_uids: set[str] | frozenset[str] = frozenset(),
    minor_names: set[str] | frozenset[str] = frozenset(),
) -> List[Dict[str, Any]]:
    """Return sourced relationships excluding any involving minors."""
    out: List[Dict[str, Any]] = []
    for r in relationships or ():
        if not isinstance(r, Mapping):
            continue
        if str(r.get("person_uid") or "").strip() != person_uid:
            continue
        rel_uid = str(r.get("related_person_uid") or "").strip()
        if rel_uid and (rel_uid in minor_uids or rel_uid.upper().startswith("PERS-GRASS-")):
            continue
        rel_name = str(r.get("related_person_name") or "").strip()
        if rel_name and rel_name in minor_names:
            continue
        out.append(copy.deepcopy(dict(r)))
    return out


def redact_minor_roster_entries(
    entries: List[Dict[str, Any]],
    *,
    minor_uids: set[str] | frozenset[str] = frozenset(),
    minor_names: set[str] | frozenset[str] = frozenset(),
) -> List[Dict[str, Any]]:
    """Strip exact birth_date variants (recursively) from minor/grassroots roster ledger entries."""
    birthdate_keys = ("birth_date", "birthDate", "dob", "date_of_birth", "dateOfBirth", "birthday")

    def _strip_nested_birthdates(obj: Any) -> str:
        first_found = ""
        if isinstance(obj, dict):
            for bdk in birthdate_keys:
                if bdk in obj:
                    val = str(obj.pop(bdk, "") or "").strip()
                    if val and not first_found:
                        first_found = val
            for v in list(obj.values()):
                nested = _strip_nested_birthdates(v)
                if nested and not first_found:
                    first_found = nested
        elif isinstance(obj, list):
            for item in obj:
                nested = _strip_nested_birthdates(item)
                if nested and not first_found:
                    first_found = nested
        return first_found

    cleaned: List[Dict[str, Any]] = []
    for entry in entries:
        e_copy = copy.deepcopy(entry)
        puid = str(e_copy.get("person_uid") or "").strip()
        pname = str(e_copy.get("player_name") or e_copy.get("canonical_name") or "").strip()
        if puid.upper().startswith("PERS-GRASS-") or puid in minor_uids or (pname and pname in minor_names):
            first_bd = _strip_nested_birthdates(e_copy)
            if first_bd and len(first_bd) >= 4 and first_bd[:4].isdigit() and "birth_year" not in e_copy:
                e_copy["birth_year"] = int(first_bd[:4])
        cleaned.append(e_copy)
    return cleaned


def compute_recent5_vs_season_delta(
    game_logs: Sequence[Mapping[str, Any]],
) -> Dict[str, Optional[float]]:
    """Compute deterministic recent-5 vs full-season average deltas (None if <=5 valid observations per metric)."""
    rows = [g for g in (game_logs or ()) if isinstance(g, Mapping)]
    if len(rows) <= 5:
        return {"pts_delta": None, "min_delta": None, "fg_pct_delta": None}

    sorted_rows = sorted(
        rows,
        key=lambda g: str(g.get("game_date") or g.get("date") or ""),
        reverse=True,
    )
    recent5 = sorted_rows[:5]

    def _extract(items: Sequence[Mapping[str, Any]]) -> tuple[List[float], List[float], List[tuple[float, float]]]:
        pts_vals: List[float] = []
        min_vals: List[float] = []
        fg_pairs: List[tuple[float, float]] = []
        for it in items:
            m = it.get("metrics") if isinstance(it.get("metrics"), Mapping) else it
            p = next((v for k in ("points", "pts") for v in (m.get(k), it.get(k)) if v is not None), None)
            if p is None:
                fgm_v = m.get("field_goals_made")
                tpm_v = m.get("three_point_made")
                ftm_v = m.get("free_throws_made")
                if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (fgm_v, tpm_v, ftm_v)):
                    p = 2.0 * float(fgm_v) + float(tpm_v) + float(ftm_v)
            if isinstance(p, (int, float)) and not isinstance(p, bool):
                pts_vals.append(float(p))
            mp = next((v for k in ("minutes_played", "minutes", "min") for v in (m.get(k), it.get(k)) if v is not None), None)
            if isinstance(mp, (int, float)) and not isinstance(mp, bool):
                min_vals.append(float(mp))
            fgm = m.get("field_goals_made")
            fga = m.get("field_goals_attempted")
            if (
                isinstance(fgm, (int, float))
                and not isinstance(fgm, bool)
                and isinstance(fga, (int, float))
                and not isinstance(fga, bool)
                and float(fga) > 0
            ):
                fg_pairs.append((float(fgm), float(fga)))
        return pts_vals, min_vals, fg_pairs

    s_pts, s_min, s_fg = _extract(sorted_rows)
    r_pts, r_min, r_fg = _extract(recent5)

    pts_delta: Optional[float] = None
    if len(s_pts) > 5 and r_pts:
        pts_delta = round((sum(r_pts) / len(r_pts)) - (sum(s_pts) / len(s_pts)), 3)

    min_delta: Optional[float] = None
    if len(s_min) > 5 and r_min:
        min_delta = round((sum(r_min) / len(r_min)) - (sum(s_min) / len(s_min)), 3)

    fg_pct_delta: Optional[float] = None
    if len(s_fg) > 5 and r_fg:
        s_fgm = sum(x[0] for x in s_fg)
        s_fga = sum(x[1] for x in s_fg)
        r_fgm = sum(x[0] for x in r_fg)
        r_fga = sum(x[1] for x in r_fg)
        if s_fga > 0 and r_fga > 0:
            fg_pct_delta = round((r_fgm / r_fga) - (s_fgm / s_fga), 4)

    return {
        "pts_delta": pts_delta,
        "min_delta": min_delta,
        "fg_pct_delta": fg_pct_delta,
    }


def _safe_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) and val.is_integer() else None
    if isinstance(val, str) and val.strip():
        try:
            s = val.strip()
            if "." in s or "e" in s.lower():
                return None
            return int(s)
        except ValueError:
            return None
    return None


def enrich_standing_context(sr: Mapping[str, Any]) -> Dict[str, Any]:
    """Build inline structured standings_context.{home, away} with multi-schema support (0 != None)."""
    reg = sr.get("regular_season") if isinstance(sr.get("regular_season"), Mapping) else {}
    wins = next(
        (v for v in (_safe_int(sr.get("wins")), _safe_int(sr.get("reg_wins")), _safe_int(reg.get("wins"))) if v is not None),
        None,
    )
    losses = next(
        (v for v in (_safe_int(sr.get("losses")), _safe_int(sr.get("reg_losses")), _safe_int(reg.get("losses"))) if v is not None),
        None,
    )
    rank = next(
        (v for v in (_safe_int(sr.get("rank")), _safe_int(sr.get("reg_rank")), _safe_int(reg.get("rank"))) if v is not None),
        None,
    )
    streak = sr.get("streak_label") if sr.get("streak_label") is not None else reg.get("streak_label")
    brief: Optional[str] = None
    if wins is not None and losses is not None:
        brief = f"{wins}胜{losses}负" + (f"（第{rank}名）" if rank is not None else "")
    return {
        "organization_id": sr.get("organization_id"),
        "season": sr.get("season"),
        "wins": wins,
        "losses": losses,
        "rank": rank,
        "streak_label": streak,
        "brief": brief,
    }


def _parse_match_dt(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if len(s) <= 10:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def derive_causal_standing_from_matches(
    all_matches: Sequence[Mapping[str, Any]],
    *,
    org_id: str,
    season: str,
    target_game_date: str,
    target_game_id: str,
    team_lookup: Mapping[str, str],
    target_competition: str = "",
    target_phase: str = "",
    target_timestamp: str = "",
) -> Optional[Dict[str, Any]]:
    """Derive causal wins/losses/streak from <= target_game_date FINAL matches (same competition/phase)."""
    if not org_id or not target_game_date:
        return None
    from ..game_stats import resolve_team_org_id

    t_comp_l = target_competition.strip().lower()
    t_phase_l = target_phase.strip().lower()
    t_dt = _parse_match_dt(target_timestamp)

    relevant: List[tuple[float, int, str, bool]] = []
    for m in all_matches or ():
        if not isinstance(m, Mapping):
            continue
        if season and str(m.get("season") or "").strip() != season:
            continue
        if str(m.get("status") or "").strip().upper() != "FINAL":
            continue
        if t_comp_l:
            m_comp = str(m.get("competition") or m.get("competition_type") or "").strip().lower()
            if m_comp != t_comp_l:
                continue
        if t_phase_l:
            m_phase = str(m.get("phase") or m.get("match_type") or "").strip().lower()
            if m_phase != t_phase_l:
                continue
        m_date = str(m.get("game_date") or "").strip()[:10]
        if not m_date:
            continue
        m_gid = str(m.get("game_id") or "").strip()
        m_ts_raw = str(m.get("tipoff_at") or m.get("scheduled_at") or m.get("start_time") or m.get("game_date") or "").strip()
        m_dt = _parse_match_dt(m_ts_raw)
        if m_gid != target_game_id:
            if t_dt is not None and m_dt is not None:
                if m_dt > t_dt:
                    continue
            else:
                if m_date > target_game_date:
                    continue
                if m_date == target_game_date:
                    continue
        if m_dt is not None:
            sort_ts = m_dt.timestamp()
        else:
            try:
                sort_ts = datetime.fromisoformat(f"{m_date}T00:00:00+00:00").timestamp()
            except ValueError:
                sort_ts = 0.0
        h_oid = resolve_team_org_id(
            m.get("home_org_id"), m.get("home_team"), m.get("home_team_name"), resolver=team_lookup
        ) or str(m.get("home_org_id") or "").strip()
        a_oid = resolve_team_org_id(
            m.get("away_org_id"), m.get("away_team"), m.get("away_team_name"), resolver=team_lookup
        ) or str(m.get("away_org_id") or "").strip()
        hs = _safe_int(m.get("home_score"))
        as_ = _safe_int(m.get("away_score"))
        if hs is None or as_ is None or hs == as_:
            continue
        is_target = 1 if m_gid == target_game_id else 0
        if h_oid == org_id:
            relevant.append((sort_ts, is_target, m_gid, hs > as_))
        elif a_oid == org_id:
            relevant.append((sort_ts, is_target, m_gid, as_ > hs))

    if not relevant:
        return None
    relevant.sort(key=lambda x: (x[0], x[1], x[2]))
    wins = sum(1 for _, _, _, w in relevant if w)
    losses = len(relevant) - wins
    last_win = relevant[-1][3]
    streak_n = 0
    for _, _, _, w in reversed(relevant):
        if w == last_win:
            streak_n += 1
        else:
            break
    streak_label = f"{streak_n}{'连胜' if last_win else '连败'}"
    return {
        "organization_id": org_id,
        "season": season or None,
        "wins": wins,
        "losses": losses,
        "rank": None,
        "streak_label": streak_label,
        "brief": f"{wins}胜{losses}负",
        "source_mode": "DERIVED_FROM_FINAL_MATCHES",
    }


def build_causal_standings_snapshot(
    all_matches: Sequence[Mapping[str, Any]],
    *,
    team_lookup: Mapping[str, str],
) -> Dict[Tuple[str, str, str, str], Dict[str, Any]]:
    """Pre-index causal team FINAL records by (season, org_id, competition, phase) for O(log G) lookup (R3-P1-06)."""
    from ..game_stats import resolve_team_org_id

    raw_buckets: Dict[Tuple[str, str, str, str], List[Tuple[float, str, str, bool, bool]]] = {}
    for m in all_matches or ():
        if not isinstance(m, Mapping) or str(m.get("status") or "").strip().upper() != "FINAL":
            continue
        m_date = str(m.get("game_date") or "").strip()[:10]
        if not m_date:
            continue
        hs, as_ = _safe_int(m.get("home_score")), _safe_int(m.get("away_score"))
        if hs is None or as_ is None or hs == as_:
            continue
        h_oid = resolve_team_org_id(m.get("home_org_id"), m.get("home_team"), m.get("home_team_name"), resolver=team_lookup) or str(m.get("home_org_id") or "").strip()
        a_oid = resolve_team_org_id(m.get("away_org_id"), m.get("away_team"), m.get("away_team_name"), resolver=team_lookup) or str(m.get("away_org_id") or "").strip()
        if not (h_oid or a_oid):
            continue
        m_sea = str(m.get("season") or "").strip()
        m_comp = str(m.get("competition") or m.get("competition_type") or "").strip().lower()
        m_phase = str(m.get("phase") or m.get("match_type") or "").strip().lower()
        m_gid = str(m.get("game_id") or "").strip()
        m_ts_raw = str(m.get("tipoff_at") or m.get("scheduled_at") or m.get("start_time") or m.get("game_date") or "").strip()
        m_dt = _parse_match_dt(m_ts_raw)
        has_dt = m_dt is not None
        if has_dt:
            sort_ts = m_dt.timestamp()
        else:
            try:
                sort_ts = datetime.fromisoformat(f"{m_date}T00:00:00+00:00").timestamp()
            except ValueError:
                sort_ts = 0.0
        sea_keys = (m_sea, "") if m_sea else ("",)
        comp_keys = (m_comp, "") if m_comp else ("",)
        phase_keys = (m_phase, "") if m_phase else ("",)
        sides = []
        if h_oid:
            sides.append((h_oid, hs > as_))
        if a_oid and a_oid != h_oid:
            sides.append((a_oid, as_ > hs))
        for side_oid, won in sides:
            rec = (sort_ts, m_date, m_gid, has_dt, won)
            for sk in sea_keys:
                for ck in comp_keys:
                    for pk in phase_keys:
                        raw_buckets.setdefault((sk, side_oid, ck, pk), []).append(rec)

    snap: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for bkey, items in raw_buckets.items():
        items.sort(key=lambda x: (x[0], x[2]))
        dates: List[str] = []
        ts_list: List[float] = []
        prefix: List[Tuple[int, int, int, bool]] = [(0, 0, 0, False)]
        by_gid: Dict[str, List[Tuple[float, str, bool, int]]] = {}
        has_any_dt = False
        w, l, st, lw = 0, 0, 0, False
        for idx_i, (s_ts, md, mg, hdt, won) in enumerate(items):
            dates.append(md)
            ts_list.append(s_ts)
            if hdt:
                has_any_dt = True
            if mg:
                by_gid.setdefault(mg, []).append((s_ts, md, won, idx_i))
            if won:
                w += 1
            else:
                l += 1
            st = (st + 1) if ((w + l) > 1 and won == lw) else 1
            lw = won
            prefix.append((w, l, st, lw))
        snap[bkey] = {"items": items, "dates": dates, "ts_list": ts_list, "prefix": prefix, "by_gid": by_gid, "has_any_dt": has_any_dt}
    return snap


def lookup_causal_standing_from_snapshot(
    snap: Mapping[Tuple[str, str, str, str], Mapping[str, Any]],
    *,
    org_id: str,
    season: str,
    target_game_date: str,
    target_game_id: str,
    target_competition: str = "",
    target_phase: str = "",
    target_timestamp: str = "",
) -> Optional[Dict[str, Any]]:
    """O(log G) exact counterpart of derive_causal_standing_from_matches with zero match-list scans."""
    if not org_id or not target_game_date:
        return None
    b = snap.get((season.strip(), org_id, target_competition.strip().lower(), target_phase.strip().lower()))
    if b is None:
        return None
    t_dt = _parse_match_dt(target_timestamp)
    if not b["has_any_dt"] and t_dt is None:
        pos = bisect_left(b["dates"], target_game_date)
        w, l, st, lw = b["prefix"][pos]
        for _, _, t_won, _ in b["by_gid"].get(target_game_id, ()):
            if (w + l) == 0:
                w, l, st, lw = (1, 0, 1, True) if t_won else (0, 1, 1, False)
            else:
                w, l = (w + 1, l) if t_won else (w, l + 1)
                st = (st + 1) if (t_won == lw) else 1
                lw = t_won
    else:
        try:
            day_ts = datetime.fromisoformat(f"{target_game_date}T00:00:00+00:00").timestamp()
        except ValueError:
            day_ts = 0.0
        t_ts = t_dt.timestamp() if t_dt is not None else day_ts
        # Safe prefix strictly < min(day_ts, t_ts) - 86400s (guarantees m_date < target_game_date and m_dt < t_dt)
        safe_cut = min(day_ts, t_ts) - 172800.0
        pos_safe = bisect_left(b["ts_list"], safe_cut)
        w, l, st, lw = b["prefix"][pos_safe]
        upper_cut = max(day_ts, t_ts) + 172800.0
        pos_hi = bisect_right(b["ts_list"], upper_cut)
        tail: List[Tuple[float, int, str, bool]] = []
        seen_idx: Set[int] = set()
        items = b["items"]
        for i in range(pos_safe, pos_hi):
            s_ts, md, mg, hdt, won = items[i]
            if mg != target_game_id:
                if t_dt is not None and hdt:
                    if s_ts > t_ts:
                        continue
                elif md >= target_game_date:
                    continue
            seen_idx.add(i)
            tail.append((s_ts, 1 if mg == target_game_id else 0, mg, won))
        for s_ts, md, t_won, idx_g in b["by_gid"].get(target_game_id, ()):
            if idx_g >= pos_safe and idx_g not in seen_idx:
                tail.append((s_ts, 1, target_game_id, t_won))
        tail.sort(key=lambda x: (x[0], x[1], x[2]))
        for _, _, _, won in tail:
            if (w + l) == 0:
                w, l, st, lw = (1, 0, 1, True) if won else (0, 1, 1, False)
            else:
                w, l = (w + 1, l) if won else (w, l + 1)
                st = (st + 1) if (won == lw) else 1
                lw = won
    if (w + l) == 0:
        return None
    return {
        "organization_id": org_id,
        "season": season or None,
        "wins": w,
        "losses": l,
        "rank": None,
        "streak_label": f"{st}{'连胜' if lw else '连败'}",
        "brief": f"{w}胜{l}负",
        "source_mode": "DERIVED_FROM_FINAL_MATCHES",
    }


def compute_opponent_strength_context(
    home_ctx: Optional[Mapping[str, Any]],
    away_ctx: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Compute deterministic opponent strength context without runtime LLM arithmetic."""
    def _wpct(ctx: Optional[Mapping[str, Any]]) -> Optional[float]:
        if not isinstance(ctx, Mapping):
            return None
        w = ctx.get("wins")
        l = ctx.get("losses")
        if isinstance(w, int) and isinstance(l, int) and (w + l) > 0:
            return round(w / (w + l), 3)
        return None

    h_pct = _wpct(home_ctx)
    a_pct = _wpct(away_ctx)
    label = "常规赛对阵"
    if isinstance(home_ctx, Mapping) and isinstance(away_ctx, Mapping):
        hr = home_ctx.get("rank")
        ar = away_ctx.get("rank")
        if isinstance(hr, int) and isinstance(ar, int):
            if hr <= 12 and ar <= 12:
                label = "季后赛卡位直接对话"
            elif abs(hr - ar) >= 8:
                label = "强弱悬殊对阵"
    return {
        "home_win_pct": h_pct,
        "away_win_pct": a_pct,
        "tier_gap_label": label,
    }


def _is_pregame_consensus_snapshot(item: Mapping[str, Any]) -> bool:
    for k in ("content_kind", "envelope_kind", "source_kind"):
        if str(item.get(k) or "").strip().upper() == "PREGAME_CONSENSUS_SNAPSHOT":
            return True
    return False


def apply_consensus_guardrail(
    item: Mapping[str, Any],
    *,
    tier: str,
) -> Optional[Dict[str, Any]]:
    """Enforce REFERENCE_BENCHMARK, INTERNAL_MODEL_ALLOWED gate, and <=80-char public excerpt."""
    from ..content_envelope import PUBLIC_EXCERPT_MAX_CHARS, truncate_public_excerpt
    from ..mcp_auth import tier_allows_internal

    out = copy.deepcopy(dict(item))
    stage = str(out.get("usage_rights_stage") or "").strip().upper()
    is_public = not tier_allows_internal(tier)
    if stage == "INTERNAL_MODEL_ALLOWED" and is_public:
        return None
    if _is_pregame_consensus_snapshot(out):
        out["epistemic_status"] = "REFERENCE_BENCHMARK"
    if is_public:
        for tk in ("short_excerpt", "snippet"):
            if isinstance(out.get(tk), str) and len(out[tk]) > PUBLIC_EXCERPT_MAX_CHARS:
                out[tk] = truncate_public_excerpt(out[tk])
    return out


def _published_sort_key(raw_ts: Any) -> Tuple[int, float, str]:
    from datetime import datetime, timezone

    text = str(raw_ts or "").strip()
    if not text:
        return (1, float("inf"), "")
    norm = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return (0, dt.timestamp(), text)
    except ValueError:
        return (0, float("inf"), text)


def fold_envelopes_by_origin_source_key(
    items: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Fold duplicate records sharing a non-empty origin_source_key into primary + repost metadata."""
    groups: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    passthrough: List[Tuple[int, Dict[str, Any]]] = []
    for idx, raw in enumerate(items or ()):
        if not isinstance(raw, Mapping):
            continue
        item = copy.deepcopy(dict(raw))
        okey = str(item.get("origin_source_key") or "").strip()
        if not okey:
            passthrough.append((idx, item))
        else:
            groups.setdefault(okey, []).append((idx, item))

    ordered_out: List[Tuple[int, Dict[str, Any]]] = list(passthrough)
    for okey, members in groups.items():
        # Earliest UTC-parsed published_at wins as primary; preserve original index as tie-breaker
        members_sorted = sorted(
            members,
            key=lambda pair: (*_published_sort_key(pair[1].get("published_at")), pair[0]),
        )
        primary_idx, primary = members_sorted[0]
        reposts = [m for _, m in members_sorted[1:]]
        primary["corroborating_repost_count"] = len(reposts)
        if primary.get("independent_witness_count") is None:
            raw_iwc = next((m.get("independent_witness_count") for m in reposts if m.get("independent_witness_count") is not None), 1)
            primary["independent_witness_count"] = int(raw_iwc) if isinstance(raw_iwc, (int, float)) and not isinstance(raw_iwc, bool) else 1
        merged_cap = list(dict.fromkeys(
            str(ch).strip() for _, m in members_sorted for ch in (m.get("capture_channels") or ()) if str(ch or "").strip()
        ))
        if merged_cap:
            primary["capture_channels"] = merged_cap
        primary["repost_sources"] = [
            {
                "envelope_id": r.get("envelope_id") or r.get("source_id"),
                "author_name": r.get("author_name"),
                "source_channel": r.get("source_channel"),
                "source_url": r.get("source_url"),
                "published_at": r.get("published_at"),
                "title": r.get("title"),
            }
            for r in reposts
        ]
        ordered_out.append((primary_idx, primary))

    ordered_out.sort(key=lambda pair: pair[0])
    return [item for _, item in ordered_out]
