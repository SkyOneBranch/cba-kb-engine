"""Stage 4 (REQ-270 E3/E4/E5) 21-club honest slots, privacy filters & deterministic comparisons."""
from __future__ import annotations

import copy
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _valid_sourced_sha(raw_sha: Any, verified_shas: Optional[Set[str] | frozenset[str]]) -> bool:
    sha = str(raw_sha or "").strip().lower()
    if not _HEX64_RE.fullmatch(sha):
        return False
    if verified_shas is not None:
        return sha in {str(s).strip().lower() for s in verified_shas}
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
        and str(x.get("quote_span") or "").strip()
    ]
    hhc_items = [
        copy.deepcopy(dict(x))
        for x in (entry.get("historical_head_coaches") or ())
        if isinstance(x, Mapping)
        and _valid_sourced_sha(x.get("raw_sha256"), verified_shas)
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
        if bool(r.get("related_is_minor")) or bool(r.get("is_minor")):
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
        if bool(e_copy.get("is_minor")) or puid.upper().startswith("PERS-GRASS-") or puid in minor_uids or (pname and pname in minor_names):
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


def enrich_standing_context(sr: Mapping[str, Any]) -> Dict[str, Any]:
    """Build inline structured standings_context.{home, away} with brief & streak_label."""
    wins = sr.get("wins")
    losses = sr.get("losses")
    rank = sr.get("rank")
    streak = sr.get("streak_label")
    brief: Optional[str] = None
    if isinstance(wins, int) and isinstance(losses, int):
        brief = f"{wins}胜{losses}负" + (f"（第{rank}名）" if isinstance(rank, int) else "")
    return {
        "organization_id": sr.get("organization_id"),
        "wins": wins,
        "losses": losses,
        "rank": rank,
        "streak_label": streak,
        "brief": brief,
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
