"""REQ-293 Stage A-R3 frozen regression guards for Round 2 audit findings (NEW-P1-01 & NEW-P1-02).

Uses ONLY public entrypoints; zero Stage B module imports.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.thick_query_views import compute_daily_slate
from cba_kb.refresh_stages.materialized_views import build_materialized_analytics


def _pub_auth() -> AuthContext:
    return AuthContext(
        effective_tier="public",
        client_kind="test-req293-r3",
        principal_masked="test:r3",
        authenticated=True,
    )


def _mk_box_log(
    gid: str,
    gdate: str,
    oid: str,
    uid: str,
    name: str,
    *,
    pts: Any = 20,
    fgm: Any = 8,
    fga: Any = 15,
    fg3m: Any = 2,
    fta: Any = 4,
    oreb: Any = 2,
    dreb: Any = 3,
    tov: Any = 2,
    minutes: Any = 30.0,
) -> Dict[str, Any]:
    return {
        "game_id": gid,
        "game_date": gdate,
        "season": "2026-2027",
        "match_type": "REGULAR",
        "organization_id": oid,
        "person_uid": uid,
        "player_name": name,
        "status": "FINAL",
        "visibility": "public_safe",
        "visibility_tier": "public",
        "metrics": {
            "points": pts,
            "rebounds": (oreb or 0) + (dreb or 0),
            "assists": 4,
            "field_goals_made": fgm,
            "field_goals_attempted": fga,
            "three_point_made": fg3m,
            "free_throws_attempted": fta,
            "offensive_rebounds": oreb,
            "defensive_rebounds": dreb,
            "turnovers": tov,
            "minutes_played": minutes,
        },
    }


def test_r3_new_p1_01_zero_gp_folded_count_no_cross_game_leak_and_dossier_mat_parity(tmp_path: Path) -> None:
    """NEW-P1-01: SCHEDULED zombie folding must NEVER leak into FINAL games or break game_dossier mat/live parity."""
    staging = tmp_path / "staging_mix"
    (staging / "game_logs").mkdir(parents=True, exist_ok=True)
    orgs = [
        {"organization_id": "ORG-CBA-BEIKONG", "canonical_name": "北京控股", "short_name": "北控"},
        {"organization_id": "ORG-CBA-SHENZHEN", "canonical_name": "深圳马可波罗", "short_name": "深圳"},
        {"organization_id": "ORG-CBA-GUANGDONG", "canonical_name": "广东东阳光", "short_name": "广东"},
        {"organization_id": "ORG-CBA-ZHEJIANG", "canonical_name": "浙江稠州金租", "short_name": "浙江"},
    ]
    persons = [
        {
            "person_uid": "PERS-R3-ZOMBIE",
            "canonical_name": "杜伯超",
            "primary_organization_id": "ORG-CBA-BEIKONG",
            "current_organization_id": "ORG-CBA-BEIKONG",
            "active": True,
            "role_tenures": [{"organization_id": "ORG-CBA-BEIKONG", "season_start": "2026-2027", "season_end": "2026-2027", "role": "PLAYER"}],
            "tenures": [{"organization_id": "ORG-CBA-BEIKONG", "season": "2026-2027", "active": True}],
        },
    ]
    roster_ledger = [
        {
            "person_uid": "PERS-R3-ZOMBIE",
            "organization_id": "ORG-CBA-BEIKONG",
            "season": "2026-2027",
            "status": "ACTIVE",
            "active": True,
        }
    ]
    season_stats = [
        {
            "person_uid": "PERS-R3-ZOMBIE",
            "season": "2025-2026",
            "match_type": "REGULAR",
            "organization_id": "ORG-CBA-BEIKONG",
            "metrics": {"games_played": 30, "minutes_per_game": 24.0, "points_per_game": 11.0},
        },
    ]
    # Beikong has 11 prior completed games so 0-GP zombie folds on G-MIX-SCHED
    matches: List[Dict[str, Any]] = [
        {
            "game_id": f"G-BK-PRIOR-{i:02d}",
            "season": "2026-2027",
            "match_type": "REGULAR",
            "game_date": f"2026-12-{i:02d}",
            "status": "FINAL",
            "home_org_id": "ORG-CBA-BEIKONG",
            "away_org_id": "ORG-CBA-SHENZHEN",
            "home_score": 96,
            "away_score": 90,
        }
        for i in range(1, 12)
    ] + [
        {
            "game_id": "G-MIX-SCHED",
            "season": "2026-2027",
            "match_type": "REGULAR",
            "game_date": "2026-12-20",
            "status": "SCHEDULED",
            "home_org_id": "ORG-CBA-BEIKONG",
            "away_org_id": "ORG-CBA-SHENZHEN",
        },
        {
            "game_id": "G-MIX-FINAL",
            "season": "2026-2027",
            "match_type": "REGULAR",
            "game_date": "2026-12-20",
            "status": "FINAL",
            "home_org_id": "ORG-CBA-GUANGDONG",
            "away_org_id": "ORG-CBA-ZHEJIANG",
            "home_score": 105,
            "away_score": 98,
        },
    ]
    logs = [
        _mk_box_log("G-MIX-FINAL", "2026-12-20", "ORG-CBA-GUANGDONG", "PERS-R3-GD01", "胡明轩", pts=105, fgm=38, fga=82, fg3m=12, fta=20, oreb=10, dreb=28, tov=11),
        _mk_box_log("G-MIX-FINAL", "2026-12-20", "ORG-CBA-ZHEJIANG", "PERS-R3-ZJ01", "吴前", pts=98, fgm=35, fga=80, fg3m=10, fta=18, oreb=9, dreb=26, tov=13),
    ]

    (staging / "organization_profiles.json").write_text(json.dumps(orgs, ensure_ascii=False), encoding="utf-8")
    (staging / "person_registry.json").write_text(json.dumps(persons, ensure_ascii=False), encoding="utf-8")
    (staging / "club_season_roster_ledger.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in roster_ledger), encoding="utf-8"
    )
    (staging / "season_stats.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in season_stats), encoding="utf-8"
    )
    (staging / "match_results.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in matches), encoding="utf-8"
    )
    (staging / "game_logs" / "logs.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in logs), encoding="utf-8"
    )
    (staging / "operational_checkpoint.json").write_text(
        json.dumps({"target_season": "2026-2027", "observed_until": "2026-12-20"}, ensure_ascii=False),
        encoding="utf-8",
    )

    build_materialized_analytics(staging)
    ds = KnowledgeDataset.from_data_dir(staging)
    auth = _pub_auth()

    # (a) Query SCHEDULED first, then FINAL -> FINAL must NEVER inherit folded_season_zero_gp_inactive_count
    sched_live = ds.tool_get_game_dossier({"game_id": "G-MIX-SCHED", "bypass_materialized": True}, auth)
    sched_mat = ds.tool_get_game_dossier({"game_id": "G-MIX-SCHED"}, auth)
    final_live = ds.tool_get_game_dossier({"game_id": "G-MIX-FINAL", "bypass_materialized": True}, auth)
    final_mat = ds.tool_get_game_dossier({"game_id": "G-MIX-FINAL"}, auth)

    assert int(sched_live.get("folded_season_zero_gp_inactive_count") or 0) >= 1, (
        f"Expected SCHEDULED game to retain folded zombie count >= 1, got {sched_live.get('folded_season_zero_gp_inactive_count')}"
    )
    assert "folded_season_zero_gp_inactive_count" not in final_live, (
        f"NEW-P1-01: Live FINAL dossier contaminated by SCHEDULED folded count: {final_live.get('folded_season_zero_gp_inactive_count')}"
    )
    assert "folded_season_zero_gp_inactive_count" not in final_mat, (
        f"NEW-P1-01: Materialized FINAL dossier contaminated by SCHEDULED folded count: {final_mat.get('folded_season_zero_gp_inactive_count')}"
    )

    # (b) Materialized vs live parity for BOTH FINAL and SCHEDULED dossiers
    assert final_mat == final_live, (
        f"NEW-P1-01/P1-06: FINAL dossier mat vs live mismatch: mat={final_mat.get('folded_season_zero_gp_inactive_count')} vs live={final_live.get('folded_season_zero_gp_inactive_count')}"
    )
    assert sched_mat == sched_live, "NEW-P1-01/P1-06: SCHEDULED dossier mat vs live mismatch"

    # (c) compute_daily_slate must also isolate FINAL from SCHEDULED folded count
    slate = compute_daily_slate(ds, active_on_date="2026-12-20", club=None, season="2026-2027", tier="public", bypass_materialized=True)
    by_gid = {g["game_id"]: g for g in slate.get("games") or []}
    assert "folded_season_zero_gp_inactive_count" not in by_gid["G-MIX-FINAL"], (
        f"NEW-P1-01: daily_slate FINAL game contaminated: {by_gid['G-MIX-FINAL'].get('folded_season_zero_gp_inactive_count')}"
    )
    assert int(by_gid["G-MIX-SCHED"].get("folded_season_zero_gp_inactive_count") or 0) >= 1


def test_r3_new_p1_02_boxscore_pts_fallback_when_match_scores_missing(tmp_path: Path) -> None:
    """NEW-P1-02: FINAL game with home_score=None/away_score=None must fall back to boxscore points for ORtg/DRtg."""
    staging = tmp_path / "staging_nosc"
    (staging / "game_logs").mkdir(parents=True, exist_ok=True)
    orgs = [
        {"organization_id": "ORG-CBA-SHENZHEN", "canonical_name": "深圳马可波罗", "short_name": "深圳"},
        {"organization_id": "ORG-CBA-BEIKONG", "canonical_name": "北京控股", "short_name": "北控"},
    ]
    match = {
        "game_id": "G-R3-NOSC",
        "season": "2026-2027",
        "match_type": "REGULAR",
        "game_date": "2026-12-20",
        "status": "FINAL",
        "home_org_id": "ORG-CBA-SHENZHEN",
        "away_org_id": "ORG-CBA-BEIKONG",
        "home_score": None,
        "away_score": None,
    }
    logs = [
        _mk_box_log("G-R3-NOSC", "2026-12-20", "ORG-CBA-SHENZHEN", "PERS-R3-SZ01", "贺希宁", pts=100, fgm=36, fga=80, fg3m=10, fta=20, oreb=10, dreb=30, tov=12),
        _mk_box_log("G-R3-NOSC", "2026-12-20", "ORG-CBA-BEIKONG", "PERS-R3-BK01", "廖三宁", pts=92, fgm=34, fga=78, fg3m=8, fta=18, oreb=9, dreb=28, tov=14),
    ]
    (staging / "organization_profiles.json").write_text(json.dumps(orgs, ensure_ascii=False), encoding="utf-8")
    (staging / "person_registry.json").write_text("[]", encoding="utf-8")
    (staging / "match_results.jsonl").write_text(json.dumps(match, ensure_ascii=False) + "\n", encoding="utf-8")
    (staging / "game_logs" / "logs.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in logs), encoding="utf-8"
    )
    (staging / "operational_checkpoint.json").write_text(
        json.dumps({"target_season": "2026-2027", "observed_until": "2026-12-20"}, ensure_ascii=False),
        encoding="utf-8",
    )

    ds = KnowledgeDataset.from_data_dir(staging)
    dossier = ds.tool_get_game_dossier({"game_id": "G-R3-NOSC", "bypass_materialized": True}, _pub_auth())
    adv = dossier.get("advanced_team_factors") or {}
    home = adv.get("home") or {}
    away = adv.get("away") or {}

    assert home.get("possessions_est") is not None, f"Fixture must produce valid possessions_est, got {home}"
    assert home.get("ortg") is not None and abs(float(home["ortg"]) - 110.1) <= 0.2, (
        f"NEW-P1-02: Expected home.ortg ~ 110.1 via boxscore pts fallback, got {home}"
    )
    assert home.get("drtg") is not None and abs(float(home["drtg"]) - 101.2) <= 0.2, (
        f"NEW-P1-02: Expected home.drtg ~ 101.2 via boxscore pts fallback, got {home}"
    )
    assert away.get("ortg") is not None and abs(float(away["ortg"]) - 101.2) <= 0.2, (
        f"NEW-P1-02: Expected away.ortg ~ 101.2 via boxscore pts fallback, got {away}"
    )
