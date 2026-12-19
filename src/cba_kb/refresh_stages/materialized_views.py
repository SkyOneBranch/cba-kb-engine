"""Generational materialized analytics precomputation (REQ-290 E2).

Precomputes strictly public-safe hot views during `refresh-instance-shards`:
- `team_profile`
- `player_form` (club-level)
- `team_leaders`
- `daily_slate`

100% Python stdlib, deterministic, INV-17 public-safe sanitized, fingerprinted for dirty_cache reuse.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import date as _date, timedelta as _timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..common import atomic, canonical_json_bytes
from ..mcp_auth import AuthContext
from ..mcp_domains.dataset import KnowledgeDataset
from ..mcp_domains.thick_query_views import compute_daily_slate, compute_team_leaders
from ..mcp_domains.tier_guardrails import _sanitize_value_for_tier, standings_visible_to_tier

MATERIALIZED_VIEWS_FILENAME = "materialized_analytics_v1.json"
MATERIALIZED_VIEWS_SCHEMA = "cba-kb.materialized-analytics.v1"

_FINGERPRINT_INPUT_FILES = (
    "match_results.jsonl",
    "game_logs.jsonl",
    "season_stats.jsonl",
    "career_stats.jsonl",
    "club_season_standings.jsonl",
    "injury_availability_events.jsonl",
    "foreign_rows.jsonl",
    "master_rows.jsonl",
    "roster_change_events.jsonl",
    "roster_ledger.jsonl",
    "registration_time_slices.jsonl",
    "role_tenures.jsonl",
    "official_events.jsonl",
    "club_contexts.jsonl",
    "organization_profiles.json",
    "person_registry.json",
    "operational_checkpoint.json",
)


def compute_materialized_views_fingerprint(staging_dir: Path) -> str:
    """Compute deterministic SHA-256 fingerprint over materialized-view input files in staging_dir."""
    h = hashlib.sha256()
    h.update(b"materialized_analytics_v1\n")
    for fname in _FINGERPRINT_INPUT_FILES:
        p = staging_dir / fname
        if p.is_file():
            h.update(fname.encode("utf-8"))
            h.update(b":")
            h.update(hashlib.sha256(p.read_bytes()).hexdigest().encode("ascii"))
            h.update(b"\n")
        else:
            h.update(fname.encode("utf-8"))
            h.update(b":MISSING\n")
    return h.hexdigest()


def build_materialized_analytics(
    staging_dir: Path,
    *,
    previous_mat_path: Optional[Path] = None,
    previous_fingerprint: Optional[str] = None,
    max_slate_dates: int = 30,
) -> Tuple[Dict[str, Any], bool]:
    """Build or reuse `materialized_analytics_v1.json` in `staging_dir`.

    Returns `(summary_dict, reused_bool)`.
    """
    fp = compute_materialized_views_fingerprint(staging_dir)
    out_path = staging_dir / MATERIALIZED_VIEWS_FILENAME

    # Fast reuse if fingerprint unchanged and previous file is valid
    if (
        previous_fingerprint
        and previous_fingerprint == fp
        and previous_mat_path is not None
        and previous_mat_path.is_file()
    ):
        try:
            raw_prev = previous_mat_path.read_bytes()
            parsed_prev = json.loads(raw_prev.decode("utf-8"))
            if (
                isinstance(parsed_prev, Mapping)
                and parsed_prev.get("schema") == MATERIALIZED_VIEWS_SCHEMA
                and parsed_prev.get("input_fingerprint") == fp
            ):
                atomic(out_path, raw_prev)
                return {
                    "schema": MATERIALIZED_VIEWS_SCHEMA,
                    "input_fingerprint": fp,
                    "reused": True,
                    "team_profile_count": len(parsed_prev.get("team_profile") or {}),
                    "player_form_count": len(parsed_prev.get("player_form") or {}),
                    "team_leaders_count": len(parsed_prev.get("team_leaders") or {}),
                    "daily_slate_count": len(parsed_prev.get("daily_slate") or {}),
                }, True
        except Exception:
            pass

    ds = KnowledgeDataset.from_data_dir(staging_dir)
    # Ensure live compute (never self-read stale cache)
    ds.materialized_analytics = None
    pub_auth = AuthContext(
        effective_tier="public",
        client_kind="engine-materializer",
        principal_masked="system:materializer",
        authenticated=True,
    )

    cp = ds.operational_checkpoint if isinstance(ds.operational_checkpoint, Mapping) else {}
    target_season = str(cp.get("target_season") or "").strip()
    if not target_season:
        seasons = sorted({
            str(m.get("season") or "").strip()
            for m in (ds.match_results or ())
            if isinstance(m, Mapping) and str(m.get("season") or "").strip()
        })
        target_season = seasons[-1] if seasons else ""
    observed_until = str(cp.get("observed_until") or cp.get("data_as_of_date") or "").strip()[:10]

    # Collect club org IDs (exclude league org)
    club_oids: List[str] = []
    for org in ds.organizations or ():
        if not isinstance(org, Mapping):
            continue
        oid = str(org.get("organization_id") or "").strip().upper()
        otype = str(org.get("org_type") or "").strip().upper()
        if not oid or oid == "ORG-CBA-LEAGUE" or otype == "LEAGUE":
            continue
        club_oids.append(oid)
    club_oids = sorted(set(club_oids))

    standings_by_org_season: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    for sr in getattr(ds, "club_season_standings", ()) or ():
        if isinstance(sr, Mapping) and standings_visible_to_tier(sr, "public"):
            o_s = str(sr.get("organization_id") or "").strip().upper()
            s_s = str(sr.get("season") or "").strip()
            if o_s and s_s:
                standings_by_org_season[(o_s, s_s)] = sr

    team_profiles: Dict[str, Any] = {}
    player_forms: Dict[str, Any] = {}
    team_leaders: Dict[str, Any] = {}

    season_variants: List[Optional[str]] = [target_season, None] if target_season else [None]
    for oid in club_oids:
        for s_val in season_variants:
            k = f"{oid}|{s_val or ''}"
            tp = ds.tool_get_team_profile({"club": oid, **({"season": s_val} if s_val else {})}, pub_auth)
            team_profiles[k] = _sanitize_value_for_tier(tp, "public")
            pf = ds.tool_get_player_form({"club": oid, **({"season": s_val} if s_val else {})}, pub_auth)
            player_forms[k] = _sanitize_value_for_tier(pf, "public")
        if target_season:
            tl = compute_team_leaders(
                ds,
                club=oid,
                season=target_season,
                sort_by="minutes",
                min_games=None,
                active_roster_only=True,
                limit=200,
                as_of=None,
                as_of_game=None,
                tier="public",
                bypass_materialized=True,
            )
            team_leaders[f"{oid}|{target_season}"] = _sanitize_value_for_tier(tl, "public")

    # Precompute daily_slate for observed_until +/- 3 calendar days (all 7 days incl. empty days)
    # plus up to max_slate_dates latest distinct game dates.
    all_dates = sorted({
        str(m.get("game_date") or "").strip()[:10]
        for m in (ds.match_results or ())
        if isinstance(m, Mapping) and len(str(m.get("game_date") or "").strip()[:10]) == 10
    })
    slate_dates = list(all_dates[-max_slate_dates:]) if len(all_dates) > max_slate_dates else list(all_dates)
    if observed_until and len(observed_until) == 10:
        try:
            obs_d = _date.fromisoformat(observed_until)
            for delta in range(-3, 4):
                slate_dates.append((obs_d + _timedelta(days=delta)).isoformat())
        except ValueError:
            slate_dates.append(observed_until)
    slate_dates = sorted(set(slate_dates))

    daily_slates: Dict[str, Any] = {}
    for d in slate_dates:
        sl = compute_daily_slate(
            ds,
            active_on_date=d,
            club=None,
            season=None,
            tier="public",
            standings_by_org_season=standings_by_org_season,
            bypass_materialized=True,
        )
        daily_slates[d] = _sanitize_value_for_tier(sl, "public")

    payload: Dict[str, Any] = {
        "schema": MATERIALIZED_VIEWS_SCHEMA,
        "visibility": "public_safe",
        "fingerprint": fp,
        "input_fingerprint": fp,
        "target_season": target_season,
        "observed_until": observed_until,
        "team_profile": team_profiles,
        "player_form": player_forms,
        "team_leaders": team_leaders,
        "daily_slate": daily_slates,
    }
    atomic(out_path, canonical_json_bytes(payload))
    return {
        "schema": MATERIALIZED_VIEWS_SCHEMA,
        "input_fingerprint": fp,
        "reused": False,
        "team_profile_count": len(team_profiles),
        "player_form_count": len(player_forms),
        "team_leaders_count": len(team_leaders),
        "daily_slate_count": len(daily_slates),
    }, False
