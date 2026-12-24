"""Deterministic FINAL game stats_revision_sha256 & STAT_CORRECTION lookup (REQ-294 ENG-294-E3).

100% Python stdlib. Computes a canonical 64-char SHA-256 over finalized match
scores, quarter scores, and player boxscore lines (returning None for SCHEDULED
games: Unknown != 0) and looks up cross-generation official stat corrections.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "compute_game_stats_revision_sha256",
    "lookup_game_stat_correction",
]

_BOX_CORE_FIELDS = (
    ("points", ("points",)),
    ("rebounds", ("rebounds",)),
    ("assists", ("assists",)),
    ("steals", ("steals",)),
    ("blocks", ("blocks",)),
    ("turnovers", ("turnovers",)),
    ("fgm", ("field_goals_made", "fgm")),
    ("fga", ("field_goals_attempted", "fga")),
    ("fg3m", ("three_point_made", "fg3m", "three_pointers_made")),
    ("fg3a", ("three_point_attempted", "fg3a", "three_pointers_attempted")),
    ("ftm", ("free_throws_made", "ftm")),
    ("fta", ("free_throws_attempted", "fta")),
)


def _int_or_none(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(round(val))
    try:
        s = str(val).strip()
        return int(s) if s else None
    except (TypeError, ValueError):
        return None


def _box_metric(row: Mapping[str, Any], aliases: Tuple[str, ...]) -> Optional[int]:
    metrics = row.get("metrics")
    if isinstance(metrics, Mapping):
        for k in aliases:
            if k in metrics and metrics.get(k) is not None:
                v = _int_or_none(metrics.get(k))
                if v is not None:
                    return v
    for k in aliases:
        if k in row and row.get(k) is not None:
            v = _int_or_none(row.get(k))
            if v is not None:
                return v
    return None


def compute_game_stats_revision_sha256(
    match: Mapping[str, Any],
    game_logs: Sequence[Mapping[str, Any]],
    *,
    team_lookup: Any = None,
) -> Optional[str]:
    """Compute canonical 64-char SHA-256 over FINAL match + player boxscore stats (None if not FINAL)."""
    if not isinstance(match, Mapping):
        return None
    if str(match.get("status") or "").strip().upper() != "FINAL":
        return None
    gid = str(match.get("game_id") or "").strip()
    if not gid:
        return None

    from ..game_stats import normalize_quarter_scores

    norm_qs, _ = normalize_quarter_scores(
        match.get("quarter_scores"),
        home_score=match.get("home_score"),
        away_score=match.get("away_score"),
    )
    qs_payload = (
        {"home": list(norm_qs.get("home") or ()), "away": list(norm_qs.get("away") or ())}
        if isinstance(norm_qs, Mapping)
        else None
    )

    players: List[Dict[str, Any]] = []
    for gl in game_logs or ():
        if not isinstance(gl, Mapping):
            continue
        if str(gl.get("game_id") or "").strip() != gid:
            continue
        puid = str(gl.get("person_uid") or gl.get("player_uid") or "").strip()
        oid = str(gl.get("organization_id") or gl.get("team_id") or "").strip().upper()
        pname = str(gl.get("player_name") or "").strip()
        row_d: Dict[str, Any] = {
            "person_uid": puid,
            "team_org_id": oid,
            "player_name": pname,
        }
        for out_k, aliases in _BOX_CORE_FIELDS:
            row_d[out_k] = _box_metric(gl, aliases)
        players.append(row_d)

    players.sort(key=lambda r: (r["person_uid"], r["team_org_id"], r["player_name"]))
    payload = {
        "game_id": gid,
        "home_score": _int_or_none(match.get("home_score")),
        "away_score": _int_or_none(match.get("away_score")),
        "quarter_scores": qs_payload,
        "players": players,
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def lookup_game_stat_correction(
    dataset: Any,
    match: Mapping[str, Any],
    *,
    stats_revision_sha256: Optional[str],
) -> Tuple[bool, Optional[str]]:
    """Return (is_stat_correction, prior_stats_revision_sha256) from dataset.changes_ledger."""
    if not stats_revision_sha256 or not isinstance(match, Mapping):
        return False, None
    gid = str(match.get("game_id") or "").strip()
    if not gid:
        return False, None
    ledger = getattr(dataset, "changes_ledger", None)
    if not isinstance(ledger, Mapping):
        return False, None

    by_gid = ledger.get("stat_corrections_by_game_id")
    if isinstance(by_gid, Mapping):
        entry = by_gid.get(gid)
        if isinstance(entry, Mapping):
            cur_sha = str(entry.get("stats_revision_sha256") or "").strip()
            prior_sha = str(entry.get("prior_stats_revision_sha256") or "").strip() or None
            if (not cur_sha or cur_sha == stats_revision_sha256) and prior_sha != stats_revision_sha256:
                return True, prior_sha

    for bucket in ("historical_backfills_and_corrections", "newly_occurred_changes"):
        for ch in ledger.get(bucket) or ():
            if not isinstance(ch, Mapping):
                continue
            if str(ch.get("game_id") or "").strip() != gid:
                continue
            if str(ch.get("change_kind") or "").strip() == "STAT_CORRECTION" or ch.get("is_stat_correction") is True:
                cur_sha = str(ch.get("stats_revision_sha256") or "").strip()
                prior_sha = str(ch.get("prior_stats_revision_sha256") or "").strip() or None
                if (not cur_sha or cur_sha == stats_revision_sha256) and prior_sha != stats_revision_sha256:
                    return True, prior_sha
    return False, None
