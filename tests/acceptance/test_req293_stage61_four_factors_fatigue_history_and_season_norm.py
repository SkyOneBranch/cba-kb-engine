"""Frozen acceptance tests for REQ-293 (Phase 3 · Stage 6.1 · cba-kb-engine v2.9.3).

Covers:
- ENG-293-E0: Monotonic version lock (>= (2, 9, 3), pyproject == cba_kb.__version__),
  safety-zone line caps (mcp_domains/*.py <= 950L, refresh_stages/pipeline.py <= 1,050L,
  refresh_stages/*.py <= 1,500L, instance_refresh.py & mcp_tools.py <= 250L), T2 naming guard,
  15-tool lock, zero external dependencies, KnowledgeDataset identity, and Wire Contract v3.6.0
  0-byte freeze (3,071B, SHA-256 7a9c92de...).
- ENG-293-E1: Deterministic Four Factors / Pace (40 + 5*OT) / ORtg / DRtg / NetRtg
  (`advanced_team_factors`, Unknown != 0 on SCHEDULED / missing inputs), schedule fatigue
  (`schedule_fatigue`: rest_days, B2B, 5d3g, consecutive_road_games), Without-X star
  redistribution (`without_star_redistribution`: G_on >= 3 & G_off >= 2 vs [] when insufficient),
  plus 100% parity between materialized fast path and `bypass_materialized=True` realtime path.
- ENG-293-E2: 10-year historical & career milestone context (`historical_context_signals`)
  with strict `(season, match_type)` deduplication (never double-counting current-season
  `career_stats.season_totals` + current-season `game_logs`), `career_totals_complete=False`
  blocking milestones when any prior season lacks `season_totals`, multi-season team/player
  extremes, and >=10-game 0-GP no-injury zombie rotation folding (keeping confirmed injured stars).
- ENG-293-E3: Season shorthand normalization (`"2026-27" / "2026/27" / "26-27"` -> `"2026-2027"`,
  rejecting invalid spans like `"2026-29"`), and same-version incremental invariant memo
  (`staging/invariant_memo.json`) speedup with 100% violation detection (zero false negatives).
"""
from __future__ import annotations

import hashlib
import importlib
import json
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

import cba_kb
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.definitions import TIERED_TOOL_DEFINITIONS
from cba_kb.mcp_domains.thick_query_views import compute_daily_slate
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset as FacadeKnowledgeDataset
from cba_kb.refresh_stages.materialized_views import (
    MATERIALIZED_VIEWS_FILENAME,
    MATERIALIZED_VIEWS_IMPL_VERSION,
    build_materialized_analytics,
)
from cba_kb.semantic_invariants import run_semantic_invariants

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"
CONTRACT_V36_PATH = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_6.json"
CONTRACT_V36_SHA256 = "7a9c92de2a8b8447268e3e85656bfe1e3cf540a65c9545355cd9f17774d20401"
_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

SEASON_2627 = "2026-2027"
SEASON_2526 = "2025-2026"
SEASON_2425 = "2024-2025"
SEASON_1617 = "2016-2017"

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
BK_ORG = "ORG-CBA-BEIKONG"
GS_ORG = "ORG-CBA-GUANGSHA"

_PUB_AUTH = AuthContext(
    effective_tier="public",
    client_kind="test-req293",
    principal_masked="test:req293",
    authenticated=True,
)


def _parse_semver_tuple(ver: str) -> tuple[int, int, int]:
    parts = ver.strip().split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts), f"Non-3-part semver: {ver!r}"
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def _call_tool_raw(srv: TieredKnowledgeMCPServer, name: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
    return srv.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": dict(arguments)}},
        auth_context=_PUB_AUTH,
    )


def _call_tool(srv: TieredKnowledgeMCPServer, name: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
    resp = _call_tool_raw(srv, name, arguments)
    assert "result" in resp, f"Tool {name} failed: {resp}"
    res = resp["result"]
    if "structuredContent" in res:
        return res["structuredContent"]
    return json.loads(res["content"][0]["text"])


def _make_log(
    *,
    gid: str,
    gdate: str,
    season: str,
    uid: str,
    pname: str,
    oid: str,
    opp_oid: str,
    pts: int,
    reb: int = 4,
    oreb: Optional[int] = 1,
    dreb: Optional[int] = 3,
    ast: int = 3,
    stl: int = 1,
    blk: int = 0,
    tov: Optional[int] = 2,
    fgm: int = 6,
    fga: int = 12,
    fg3m: int = 2,
    fg3a: int = 5,
    ftm: int = 2,
    fta: int = 2,
    minutes: float = 28.0,
) -> Dict[str, Any]:
    return {
        "schema": "cba-kb.player-game-stats.v1",
        "semantic_grain": "player_game",
        "record_id": f"game_stats:cba_official:{season}:REGULAR:{gid}:{uid}",
        "provider": "cba_official",
        "competition": "CBA",
        "season": season,
        "match_type": "REGULAR",
        "game_id": gid,
        "game_date": gdate,
        "person_uid": uid,
        "player_uid": uid,
        "player_name": pname,
        "organization_id": oid,
        "team_id": oid,
        "opponent_team_id": opp_oid,
        "metrics": {
            "minutes_played": minutes,
            "points": pts,
            "rebounds": reb,
            "offensive_rebounds": oreb,
            "defensive_rebounds": dreb,
            "assists": ast,
            "steals": stl,
            "blocks": blk,
            "turnovers": tov,
            "field_goals_made": fgm,
            "field_goals_attempted": fga,
            "three_point_made": fg3m,
            "three_point_attempted": fg3a,
            "free_throws_made": ftm,
            "free_throws_attempted": fta,
        },
        "provenance": {
            "raw_sha256": "a" * 64,
            "canonical_url": f"https://official.req293.test/gamelog/{gid}/{uid}",
            "captured_at": "2026-12-22T15:00:00Z",
        },
        "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
    }


def _make_match(
    *,
    gid: str,
    gdate: str,
    season: str,
    home_oid: str,
    away_oid: str,
    home_name: str,
    away_name: str,
    status: str = "FINAL",
    home_score: Optional[int] = 100,
    away_score: Optional[int] = 90,
    quarter_scores: Optional[Dict[str, Any]] = None,
    round_num: int = 1,
) -> Dict[str, Any]:
    return {
        "game_id": gid,
        "season": season,
        "game_date": gdate,
        "schedule_time": "19:35",
        "round": round_num,
        "match_type": "REGULAR",
        "status": status,
        "home_org_id": home_oid,
        "away_org_id": away_oid,
        "home_team": home_name,
        "away_team": away_name,
        "home_score": home_score if status == "FINAL" else None,
        "away_score": away_score if status == "FINAL" else None,
        "quarter_scores": quarter_scores if status == "FINAL" else None,
        "captured_at": "2026-12-22T15:00:00Z",
        "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
    }


def _build_stage61_dataset() -> KnowledgeDataset:
    ev_sha = "c" * 64
    organizations = [
        {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "short_name": "深圳", "org_type": "CLUB"},
        {"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "org_type": "CLUB"},
        {"organization_id": BK_ORG, "canonical_name": "北京控股", "short_name": "北京控股", "org_type": "CLUB"},
        {"organization_id": GS_ORG, "canonical_name": "浙江广厦", "short_name": "浙江广厦", "org_type": "CLUB"},
    ]

    persons: List[Dict[str, Any]] = []
    master_rows: List[Dict[str, Any]] = []

    def _add_player(uid: str, name: str, oid: str, club: str) -> None:
        persons.append({
            "person_uid": uid,
            "canonical_name": name,
            "primary_organization_id": oid,
            "current_club": club,
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": oid, "organization_name": club, "season_start": SEASON_2627, "season_end": SEASON_2627, "role": "PLAYER"}
            ],
        })
        master_rows.append({
            "person_uid": uid,
            "player": name,
            "organization_id": oid,
            "club_official": club,
            "season": SEASON_2627,
            "status": "ACTIVE",
            "identity_track": "CONFIRMED",
        })

    # Shenzhen players:
    # - SZ_STAR (贺希宁): career milestone 5000 pts crossed on 2026-12-22; also has current-season row in season_stats to test NO double-counting!
    # - SZ_INCOMPLETE: missing prior season_totals -> career_totals_complete=False
    # - SZ_HELPER: role player
    _add_player("PERS-SZ-STAR", "贺希宁", SZ_ORG, "深圳")
    _add_player("PERS-SZ-INC", "周鹏", SZ_ORG, "深圳")
    _add_player("PERS-SZ-HLP", "王浩然", SZ_ORG, "深圳")

    # Guangdong players:
    # - GD_STAR (胡明轩): plays 3 games, misses 3 games (G_on=3, G_off=3) -> Without-X redistribution!
    # - GD_SURGE (徐杰): averages 12 pts with GD_STAR, 24 pts without GD_STAR (+12.0 ppg_delta!)
    # - GD_BENCH: plays in both sets with minimal delta (+0.5) -> filtered out
    _add_player("PERS-GD-STAR", "胡明轩", GD_ORG, "广东")
    _add_player("PERS-GD-SURGE", "徐杰", GD_ORG, "广东")
    _add_player("PERS-GD-BENCH", "杜润旺", GD_ORG, "广东")

    # Beikong players (>= 10 team games completed):
    # - BK_ZOU (邹雨宸): 0 GP in 2026-2027, CONFIRMED_INJURY OUT_INDEFINITE -> MUST BE KEPT!
    # - BK_ZOMBIE (杜伯超): 0 GP in 2026-2027, NO injury event, prior-season rotation -> MUST BE FOLDED!
    # - BK_RECENT (廖三宁): played 6 games in 2026-2027, missed last 4 games -> MUST BE KEPT!
    # - BK_ACTIVE (张帆): active starter + close to 3000 career rebounds (2992, within <=12 countdown!)
    _add_player("PERS-BK-ZOU", "邹雨宸", BK_ORG, "北京控股")
    _add_player("PERS-BK-ZOMBIE", "杜伯超", BK_ORG, "北京控股")
    _add_player("PERS-BK-RECENT", "廖三宁", BK_ORG, "北京控股")
    _add_player("PERS-BK-ACTIVE", "张帆", BK_ORG, "北京控股")

    # Guangsha players (for OT game & missing boxscore game)
    _add_player("PERS-GS-A", "胡金秋", GS_ORG, "浙江广厦")
    _add_player("PERS-GS-B", "孙铭徽", GS_ORG, "浙江广厦")

    match_results: List[Dict[str, Any]] = []
    game_logs: List[Dict[str, Any]] = []

    # Historical 2016-2017 SZ game so "自2016-2017赛季以来" is anchored
    match_results.append(_make_match(
        gid="G-HIST-1617-01", gdate="2016-11-10", season=SEASON_1617,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_name="深圳", away_name="广东",
        home_score=105, away_score=98,
        quarter_scores={"home": [26, 27, 25, 27], "away": [24, 25, 24, 25]},
    ))
    match_results.append(_make_match(
        gid="G-HIST-2526-01", gdate="2025-11-15", season=SEASON_2526,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_name="深圳", away_name="广东",
        home_score=108, away_score=95,
        quarter_scores={"home": [28, 26, 27, 27], "away": [22, 24, 25, 24]},
    ))

    # 10 prior FINAL games for BK (and 6 prior FINAL games for GD & SZ) in 2026-2027
    # Dates chosen so we also exercise B2B, 5d3g, and consecutive_road_games!
    bk_dates = [
        "2026-11-01", "2026-11-04", "2026-11-07", "2026-11-10", "2026-11-13",
        "2026-11-16", "2026-11-20", "2026-11-24", "2026-12-19", "2026-12-21",
    ]
    for idx, d in enumerate(bk_dates, start=1):
        gid = f"G-BK-PRIOR-{idx:02d}"
        # Last 2 games of BK (idx 9, 10) are AWAY games -> upcoming 2026-12-23 AWAY game is 3rd straight road game
        is_bk_away = idx >= 9
        h_o, a_o = (GS_ORG, BK_ORG) if is_bk_away else (BK_ORG, GS_ORG)
        h_n, a_n = ("浙江广厦", "北京控股") if is_bk_away else ("北京控股", "浙江广厦")
        match_results.append(_make_match(
            gid=gid, gdate=d, season=SEASON_2627,
            home_oid=h_o, away_oid=a_o, home_name=h_n, away_name=a_n,
            home_score=96, away_score=92,
            quarter_scores={"home": [24, 24, 24, 24], "away": [23, 23, 23, 23]},
            round_num=idx,
        ))
        # BK_ACTIVE plays every game (8 reb each -> 80 reb in 2026-2027)
        game_logs.append(_make_log(
            gid=gid, gdate=d, season=SEASON_2627,
            uid="PERS-BK-ACTIVE", pname="张帆", oid=BK_ORG, opp_oid=GS_ORG,
            pts=15, reb=8, oreb=2, dreb=6, ast=3, tov=1, fgm=5, fga=12, fg3m=3, fg3a=7, ftm=2, fta=2, minutes=32.0,
        ))
        # BK_RECENT plays first 6 games, misses last 4 games (>=3 consecutive missed)
        if idx <= 6:
            game_logs.append(_make_log(
                gid=gid, gdate=d, season=SEASON_2627,
                uid="PERS-BK-RECENT", pname="廖三宁", oid=BK_ORG, opp_oid=GS_ORG,
                pts=18, reb=4, oreb=1, dreb=3, ast=6, tov=2, fgm=7, fga=14, fg3m=2, fg3a=5, ftm=2, fta=2, minutes=30.0,
            ))
        # GS players
        game_logs.append(_make_log(
            gid=gid, gdate=d, season=SEASON_2627,
            uid="PERS-GS-A", pname="胡金秋", oid=GS_ORG, opp_oid=BK_ORG,
            pts=20, reb=10, oreb=3, dreb=7, ast=2, tov=1, fgm=8, fga=13, fg3m=0, fg3a=1, ftm=4, fta=5, minutes=31.0,
        ))

    # 6 prior FINAL games for GD vs SZ in 2026-2027:
    # Games 1..3: GD_STAR plays (G_on=3), GD_SURGE scores 12 pts (10 FGA)
    # Games 4..6: GD_STAR absent (G_off=3), GD_SURGE scores 24 pts (18 FGA) -> +12.0 ppg_delta, +8.0 fga_delta!
    # Also SZ_STAR plays all 6 games scoring 20 pts each -> 120 pts before 2026-12-22
    # Dates for GD/SZ: 12-10, 12-12, 12-14, 12-18, 12-20, 12-21 (so 2026-12-22 is B2B AND 5d3g!)
    sz_gd_dates = ["2026-12-10", "2026-12-12", "2026-12-14", "2026-12-18", "2026-12-20", "2026-12-21"]
    for idx, d in enumerate(sz_gd_dates, start=1):
        gid = f"G-SZGD-PRIOR-{idx:02d}"
        match_results.append(_make_match(
            gid=gid, gdate=d, season=SEASON_2627,
            home_oid=GD_ORG, away_oid=SZ_ORG, home_name="广东", away_name="深圳",
            home_score=98, away_score=94,
            quarter_scores={"home": [25, 24, 25, 24], "away": [24, 23, 24, 23]},
            round_num=idx,
        ))
        # SZ_STAR: 20 pts per game (total 120 before 12-22)
        game_logs.append(_make_log(
            gid=gid, gdate=d, season=SEASON_2627,
            uid="PERS-SZ-STAR", pname="贺希宁", oid=SZ_ORG, opp_oid=GD_ORG,
            pts=20, reb=5, oreb=1, dreb=4, ast=4, tov=2, fgm=7, fga=15, fg3m=3, fg3a=7, ftm=3, fta=4, minutes=33.0,
        ))
        game_logs.append(_make_log(
            gid=gid, gdate=d, season=SEASON_2627,
            uid="PERS-SZ-INC", pname="周鹏", oid=SZ_ORG, opp_oid=GD_ORG,
            pts=12, reb=4, oreb=1, dreb=3, ast=2, tov=1, fgm=5, fga=10, fg3m=2, fg3a=5, ftm=0, fta=0, minutes=25.0,
        ))
        game_logs.append(_make_log(
            gid=gid, gdate=d, season=SEASON_2627,
            uid="PERS-SZ-HLP", pname="王浩然", oid=SZ_ORG, opp_oid=GD_ORG,
            pts=10, reb=5, oreb=2, dreb=3, ast=1, tov=1, fgm=4, fga=8, fg3m=1, fg3a=3, ftm=1, fta=2, minutes=24.0,
        ))
        if idx <= 3:
            game_logs.append(_make_log(
                gid=gid, gdate=d, season=SEASON_2627,
                uid="PERS-GD-STAR", pname="胡明轩", oid=GD_ORG, opp_oid=SZ_ORG,
                pts=19, reb=3, oreb=0, dreb=3, ast=5, tov=2, fgm=7, fga=14, fg3m=3, fg3a=6, ftm=2, fta=2, minutes=32.0,
            ))
            game_logs.append(_make_log(
                gid=gid, gdate=d, season=SEASON_2627,
                uid="PERS-GD-SURGE", pname="徐杰", oid=GD_ORG, opp_oid=SZ_ORG,
                pts=12, reb=3, oreb=1, dreb=2, ast=5, tov=1, fgm=4, fga=10, fg3m=2, fg3a=5, ftm=2, fta=2, minutes=26.0,
            ))
            game_logs.append(_make_log(
                gid=gid, gdate=d, season=SEASON_2627,
                uid="PERS-GD-BENCH", pname="杜润旺", oid=GD_ORG, opp_oid=SZ_ORG,
                pts=8, reb=3, oreb=1, dreb=2, ast=1, tov=1, fgm=3, fga=7, fg3m=2, fg3a=5, ftm=0, fta=0, minutes=20.0,
            ))
        else:
            game_logs.append(_make_log(
                gid=gid, gdate=d, season=SEASON_2627,
                uid="PERS-GD-SURGE", pname="徐杰", oid=GD_ORG, opp_oid=SZ_ORG,
                pts=24, reb=4, oreb=1, dreb=3, ast=8, tov=2, fgm=9, fga=18, fg3m=4, fg3a=9, ftm=2, fta=2, minutes=36.0,
            ))
            game_logs.append(_make_log(
                gid=gid, gdate=d, season=SEASON_2627,
                uid="PERS-GD-BENCH", pname="杜润旺", oid=GD_ORG, opp_oid=SZ_ORG,
                pts=8, reb=3, oreb=1, dreb=2, ast=1, tov=1, fgm=3, fga=7, fg3m=2, fg3a=5, ftm=0, fta=0, minutes=21.0,
            ))

    # Target Date 1: 2026-12-22
    # Game A (FINAL, 40-min regular): SZ (home, 120) vs GD (away, 85) -> SZ team high since 2016-2017, SZ_STAR scores 28 pts (season high >=25 AND crosses 5000 career pts: 4860 prior + 120 cur = 4980 -> 5008!)
    match_results.append(_make_match(
        gid="G-20261222-REG", gdate="2026-12-22", season=SEASON_2627,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_name="深圳", away_name="广东",
        status="FINAL", home_score=120, away_score=85,
        quarter_scores={"home": [32, 30, 28, 30], "away": [20, 22, 21, 22]},
        round_num=7,
    ))
    # Home SZ totals: pts=120, fgm=44, fga=80, fg3m=16, fg3a=32, ftm=16, fta=20, oreb=12, dreb=34, reb=46, tov=10
    # poss_home = 80 + 0.44*20 - 12 + 10 = 86.8
    game_logs.append(_make_log(
        gid="G-20261222-REG", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-SZ-STAR", pname="贺希宁", oid=SZ_ORG, opp_oid=GD_ORG,
        pts=28, reb=6, oreb=2, dreb=4, ast=5, tov=2, fgm=10, fga=18, fg3m=4, fg3a=8, ftm=4, fta=5, minutes=34.0,
    ))
    game_logs.append(_make_log(
        gid="G-20261222-REG", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-SZ-INC", pname="周鹏", oid=SZ_ORG, opp_oid=GD_ORG,
        pts=42, reb=15, oreb=4, dreb=11, ast=4, tov=3, fgm=16, fga=30, fg3m=6, fg3a=12, ftm=4, fta=5, minutes=32.0,
    ))
    game_logs.append(_make_log(
        gid="G-20261222-REG", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-SZ-HLP", pname="王浩然", oid=SZ_ORG, opp_oid=GD_ORG,
        pts=50, reb=25, oreb=6, dreb=19, ast=6, tov=5, fgm=18, fga=32, fg3m=6, fg3a=12, ftm=8, fta=10, minutes=30.0,
    ))
    # Away GD totals: pts=85, fgm=30, fga=76, fg3m=7, fg3a=26, ftm=18, fta=25, oreb=8, dreb=24, reb=32, tov=16
    # poss_away = 76 + 0.44*25 - 8 + 16 = 95.0
    game_logs.append(_make_log(
        gid="G-20261222-REG", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-GD-SURGE", pname="徐杰", oid=GD_ORG, opp_oid=SZ_ORG,
        pts=45, reb=16, oreb=4, dreb=12, ast=8, tov=8, fgm=16, fga=40, fg3m=4, fg3a=14, ftm=9, fta=12, minutes=38.0,
    ))
    game_logs.append(_make_log(
        gid="G-20261222-REG", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-GD-BENCH", pname="杜润旺", oid=GD_ORG, opp_oid=SZ_ORG,
        pts=40, reb=16, oreb=4, dreb=12, ast=4, tov=8, fgm=14, fga=36, fg3m=3, fg3a=12, ftm=9, fta=13, minutes=34.0,
    ))

    # Game B (FINAL, 1-OT = 45 min): GS (home, 112) vs BK (away, 108)
    match_results.append(_make_match(
        gid="G-20261222-OT", gdate="2026-12-22", season=SEASON_2627,
        home_oid=GS_ORG, away_oid=BK_ORG, home_name="浙江广厦", away_name="北京控股",
        status="FINAL", home_score=112, away_score=108,
        quarter_scores={"home": [24, 26, 25, 23, 14], "away": [25, 24, 24, 25, 10], "overtime_periods": 1},
        round_num=11,
    ))
    # Home GS totals: fga=90, fta=25, oreb=11, dreb=30, tov=10 -> poss = 90 + 11 - 11 + 10 = 100.0
    game_logs.append(_make_log(
        gid="G-20261222-OT", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-GS-A", pname="胡金秋", oid=GS_ORG, opp_oid=BK_ORG,
        pts=60, reb=22, oreb=6, dreb=16, ast=6, tov=5, fgm=24, fga=46, fg3m=4, fg3a=10, ftm=8, fta=12, minutes=42.0,
    ))
    game_logs.append(_make_log(
        gid="G-20261222-OT", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-GS-B", pname="孙铭徽", oid=GS_ORG, opp_oid=BK_ORG,
        pts=52, reb=19, oreb=5, dreb=14, ast=12, tov=5, fgm=18, fga=44, fg3m=6, fg3a=14, ftm=10, fta=13, minutes=41.0,
    ))
    # Away BK totals: fga=88, fta=20, oreb=10, dreb=28, tov=12 -> poss = 88 + 8.8 - 10 + 12 = 98.8
    game_logs.append(_make_log(
        gid="G-20261222-OT", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-BK-ACTIVE", pname="张帆", oid=BK_ORG, opp_oid=GS_ORG,
        pts=108, reb=38, oreb=10, dreb=28, ast=14, tov=12, fgm=40, fga=88, fg3m=12, fg3a=30, ftm=16, fta=20, minutes=43.0,
    ))

    # Game C (FINAL with missing oreb/tov -> Unknown != 0)
    match_results.append(_make_match(
        gid="G-20261222-MISSING", gdate="2026-12-22", season=SEASON_2627,
        home_oid=SZ_ORG, away_oid=GS_ORG, home_name="深圳", away_name="浙江广厦",
        status="FINAL", home_score=90, away_score=88,
        quarter_scores={"home": [22, 23, 22, 23], "away": [22, 22, 22, 22]},
        round_num=8,
    ))
    game_logs.append(_make_log(
        gid="G-20261222-MISSING", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-SZ-HLP", pname="王浩然", oid=SZ_ORG, opp_oid=GS_ORG,
        pts=90, reb=30, oreb=None, dreb=None, ast=10, tov=None, fgm=35, fga=75, fg3m=10, fg3a=25, ftm=10, fta=12, minutes=30.0,
    ))
    game_logs.append(_make_log(
        gid="G-20261222-MISSING", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-GS-A", pname="胡金秋", oid=GS_ORG, opp_oid=SZ_ORG,
        pts=88, reb=30, oreb=None, dreb=None, ast=10, tov=None, fgm=34, fga=74, fg3m=10, fg3a=24, ftm=10, fta=12, minutes=30.0,
    ))

    # Target Date 2: 2026-12-23 (SCHEDULED)
    # Game D: GD (home) vs BK (away)
    # - SCHEDULED -> advanced_team_factors is None
    # - BK has >= 10 prior FINAL games: BK_ZOU (confirmed injury, 0 GP) KEPT; BK_ZOMBIE (no injury, 0 GP) FOLDED; BK_RECENT KEPT
    # - GD has GD_STAR absent -> without_star_redistribution surfaces GD_SURGE (+12.0 ppg_delta)!
    # - BK_ZOU has 0 GP -> without_star_redistribution does NOT emit fabricated redistribution for BK_ZOU!
    # - BK_ACTIVE has 2992 career reb (2874 prior + 80 prior10 + 38 OT = 2992 -> 8 away from 3000!) -> CAREER_MILESTONE_COUNTDOWN!
    # - BK away game is 4th straight road game (12-19, 12-21, 12-22, 12-23) AND B2B!
    match_results.append(_make_match(
        gid="G-20261223-SCHED", gdate="2026-12-23", season=SEASON_2627,
        home_oid=GD_ORG, away_oid=BK_ORG, home_name="广东", away_name="北京控股",
        status="SCHEDULED", round_num=12,
    ))

    # Season stats / career stats (with exact season_totals)
    season_stats: List[Dict[str, Any]] = [
        # SZ_STAR: prior seasons total = 2400 + 2460 = 4860 pts.
        # ALSO include a 2026-2027 season_totals row (pts=148) to verify NO DOUBLE-COUNTING!
        {
            "person_uid": "PERS-SZ-STAR", "player_name": "贺希宁", "season": SEASON_2425,
            "match_type": "REGULAR", "games_played": 40, "points_per_game": 60.0, "minutes_per_game": 32.0,
            "season_totals": {"points_total": 2400, "rebounds_total": 400, "assists_total": 300, "three_point_made_total": 120},
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
        {
            "person_uid": "PERS-SZ-STAR", "player_name": "贺希宁", "season": SEASON_2526,
            "match_type": "REGULAR", "games_played": 41, "points_per_game": 60.0, "minutes_per_game": 33.0,
            "season_totals": {"points_total": 2460, "rebounds_total": 420, "assists_total": 310, "three_point_made_total": 130},
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
        {
            "person_uid": "PERS-SZ-STAR", "player_name": "贺希宁", "season": SEASON_2627,
            "match_type": "REGULAR", "games_played": 7, "points_per_game": 21.1, "minutes_per_game": 33.1,
            "season_totals": {"points_total": 148, "rebounds_total": 36, "assists_total": 29, "three_point_made_total": 22},
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
        # SZ_INC: one prior season has exact totals, another has season_totals=None -> career_totals_complete=False!
        {
            "person_uid": "PERS-SZ-INC", "player_name": "周鹏", "season": SEASON_2425,
            "match_type": "REGULAR", "games_played": 40, "points_per_game": 20.0, "minutes_per_game": 30.0,
            "season_totals": None,
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
        {
            "person_uid": "PERS-SZ-INC", "player_name": "周鹏", "season": SEASON_2526,
            "match_type": "REGULAR", "games_played": 40, "points_per_game": 20.0, "minutes_per_game": 30.0,
            "season_totals": {"points_total": 4900, "rebounds_total": 1990, "assists_total": 995, "three_point_made_total": 495},
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
        # BK_ZOMBIE: strong prior-season rotation baseline (25 GP, 22 mpg) so it WOULD trigger Tier-2 without folding!
        {
            "person_uid": "PERS-BK-ZOMBIE", "player_name": "杜伯超", "season": SEASON_2526,
            "match_type": "REGULAR", "games_played": 25, "points_per_game": 11.2, "minutes_per_game": 22.5,
            "season_totals": {"points_total": 280, "rebounds_total": 150, "assists_total": 40, "three_point_made_total": 20},
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
        # BK_ZOU: prior-season star
        {
            "person_uid": "PERS-BK-ZOU", "player_name": "邹雨宸", "season": SEASON_2526,
            "match_type": "REGULAR", "games_played": 30, "points_per_game": 14.5, "minutes_per_game": 28.0,
            "season_totals": {"points_total": 435, "rebounds_total": 240, "assists_total": 55, "three_point_made_total": 10},
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
        # BK_ACTIVE: prior career rebounds = 2874; + 80 (10 prior) + 38 (OT) = 2992 -> 8 away from 3000!
        {
            "person_uid": "PERS-BK-ACTIVE", "player_name": "张帆", "season": SEASON_2526,
            "match_type": "REGULAR", "games_played": 40, "points_per_game": 14.0, "minutes_per_game": 30.0,
            "season_totals": {"points_total": 3100, "rebounds_total": 2874, "assists_total": 600, "three_point_made_total": 350},
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
        # GD_STAR: prior-season rotation
        {
            "person_uid": "PERS-GD-STAR", "player_name": "胡明轩", "season": SEASON_2526,
            "match_type": "REGULAR", "games_played": 36, "points_per_game": 16.5, "minutes_per_game": 31.0,
            "season_totals": {"points_total": 2100, "rebounds_total": 500, "assists_total": 650, "three_point_made_total": 320},
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
    ]

    injury_events = [
        {
            "event_id": "INJ-BK-ZOU-2627",
            "person_uid": "PERS-BK-ZOU",
            "player_name": "邹雨宸",
            "organization_id": BK_ORG,
            "season": SEASON_2627,
            "event_date": "2026-10-20",
            "availability_code": "OUT_INDEFINITE",
            "resolution_status": "ACTIVE",
            "summary_zh": "膝伤休战",
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
        {
            "event_id": "INJ-GD-STAR-2627",
            "person_uid": "PERS-GD-STAR",
            "player_name": "胡明轩",
            "organization_id": GD_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-17",
            "availability_code": "OUT",
            "resolution_status": "ACTIVE",
            "summary_zh": "肩部拉伤缺阵",
            "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
        },
    ]

    standings = [
        {"organization_id": SZ_ORG, "season": SEASON_2627, "wins": 5, "losses": 2, "rank": 4, "season_team_name": "深圳", "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True}},
        {"organization_id": GD_ORG, "season": SEASON_2627, "wins": 6, "losses": 1, "rank": 2, "season_team_name": "广东", "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True}},
        {"organization_id": BK_ORG, "season": SEASON_2627, "wins": 7, "losses": 4, "rank": 5, "season_team_name": "北京控股", "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True}},
        {"organization_id": GS_ORG, "season": SEASON_2627, "wins": 9, "losses": 2, "rank": 1, "season_team_name": "浙江广厦", "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True}},
    ]

    files = {
        "person_registry.json": json.dumps({"schema": "cba-kb.person-registry.v1", "persons": persons}, ensure_ascii=False).encode("utf-8"),
        "organization_profiles.json": json.dumps({"schema": "cba-kb.organization-profiles.v1", "organizations": organizations}, ensure_ascii=False).encode("utf-8"),
        "master_rows.jsonl": "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in master_rows).encode("utf-8"),
        "match_results.jsonl": "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in match_results).encode("utf-8"),
        "game_logs/player_game_stats.jsonl": "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in game_logs).encode("utf-8"),
        "season_stats.jsonl": "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in season_stats).encode("utf-8"),
        "injury_availability_events.jsonl": "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in injury_events).encode("utf-8"),
        "club_season_standings.jsonl": "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in standings).encode("utf-8"),
        "operational_checkpoint.json": json.dumps({
            "target_season": SEASON_2627,
            "observed_until": "2026-12-23",
            "release_id": f"v{cba_kb.__version__}",
            "verified_evidence_shas": [ev_sha],
        }, ensure_ascii=False).encode("utf-8"),
        "coverage_ledger.json": json.dumps({"observed_until": "2026-12-23"}, ensure_ascii=False).encode("utf-8"),
    }
    return KnowledgeDataset._from_file_map(files, audited_shards=True, from_engine_shard=True)


# ---------------------------------------------------------------------------
# ENG-293-E0: Version, line ceilings, T2 naming, 15 tools, 0 deps, v3.6 freeze
# ---------------------------------------------------------------------------

def test_req293_e0_version_ceilings_t2_naming_and_wire_v36_freeze() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = str(pyproject["project"]["version"])
    pkg_ver = str(cba_kb.__version__)
    assert proj_ver == pkg_ver, f"Version drift: pyproject={proj_ver!r} != __init__={pkg_ver!r}"
    assert _parse_semver_tuple(pkg_ver) >= (2, 9, 3), f"Expected version >= 2.9.3, got {pkg_ver!r}"
    assert list(pyproject["project"].get("dependencies") or []) == [], "Runtime dependencies must remain empty []"
    assert len(TIERED_TOOL_DEFINITIONS) == 15, f"15-tool lock violated: {len(TIERED_TOOL_DEFINITIONS)}"
    assert FacadeKnowledgeDataset is KnowledgeDataset, "KnowledgeDataset identity lock violated"

    # Line ceilings
    assert len((SRC_PKG / "instance_refresh.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "mcp_tools.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "refresh_stages" / "pipeline.py").read_text(encoding="utf-8").splitlines()) <= 1050
    for rs_file in sorted((SRC_PKG / "refresh_stages").glob("*.py")):
        lines = len(rs_file.read_text(encoding="utf-8").splitlines())
        assert lines <= 1500, f"refresh_stages/{rs_file.name} exceeds 1500-line cap: {lines}"
    for md_file in sorted((SRC_PKG / "mcp_domains").glob("*.py")):
        lines = len(md_file.read_text(encoding="utf-8").splitlines())
        assert lines <= 950, f"mcp_domains/{md_file.name} exceeds 950-line cap: {lines}"
        low = md_file.name.lower()
        assert not low.startswith("drive"), f"T2 naming violation: {md_file.name}"
        for bad in _T2_FORBIDDEN_SUBSTRINGS:
            assert bad not in low, f"T2 naming violation ({bad}): {md_file.name}"

    # Required new modular files exist and obey T2 naming
    ff_mod = SRC_PKG / "mcp_domains" / "four_factors_and_historical_context.py"
    memo_mod = SRC_PKG / "refresh_stages" / "incremental_invariant_memo.py"
    assert ff_mod.is_file(), f"Missing modular file: {ff_mod.name}"
    assert memo_mod.is_file(), f"Missing modular file: {memo_mod.name}"
    assert len(ff_mod.read_text(encoding="utf-8").splitlines()) <= 650
    assert len(memo_mod.read_text(encoding="utf-8").splitlines()) <= 400

    # Wire Contract v3.6.0 byte-exact freeze
    raw_v36 = CONTRACT_V36_PATH.read_bytes()
    assert len(raw_v36) == 3071, f"cross_repo_contract_v3_6.json size changed: {len(raw_v36)}"
    assert hashlib.sha256(raw_v36).hexdigest() == CONTRACT_V36_SHA256

    # Materialized impl version bumped beyond v2.9.2 to prevent stale cache reuse
    assert not MATERIALIZED_VIEWS_IMPL_VERSION.startswith("v2.9.2"), (
        f"MATERIALIZED_VIEWS_IMPL_VERSION must be bumped beyond v2.9.2, got {MATERIALIZED_VIEWS_IMPL_VERSION!r}"
    )


# ---------------------------------------------------------------------------
# ENG-293-E1: Four Factors / Pace / ORtg / Fatigue / Without-X + Materialized Parity
# ---------------------------------------------------------------------------

def test_req293_e1_four_factors_pace_ot_unknown_ne_zero_and_fatigue() -> None:
    ds = _build_stage61_dataset()
    slate_22 = compute_daily_slate(
        ds, active_on_date="2026-12-22", club=None, season=SEASON_2627, tier="public", bypass_materialized=True
    )
    by_gid = {g["game_id"]: g for g in slate_22["games"]}

    # 1. Regular 40-min FINAL game
    g_reg = by_gid["G-20261222-REG"]
    adv_reg = g_reg.get("advanced_team_factors")
    assert isinstance(adv_reg, Mapping), "FINAL game must expose advanced_team_factors"
    assert adv_reg["game_minutes"] == 40
    # Home poss = 80 + 0.44*20 - 12 + 10 = 86.8; Away poss = 76 + 0.44*25 - 8 + 16 = 95.0
    assert adv_reg["home"]["possessions_est"] == pytest.approx(86.8, abs=0.05)
    assert adv_reg["away"]["possessions_est"] == pytest.approx(95.0, abs=0.05)
    assert adv_reg["game_possessions"] == pytest.approx(90.9, abs=0.05)
    assert adv_reg["pace_40"] == pytest.approx(90.9, abs=0.1)
    assert adv_reg["home"]["ortg"] == pytest.approx(round(120 / 86.8 * 100.0, 1), abs=0.1)
    assert adv_reg["away"]["ortg"] == pytest.approx(round(85 / 95.0 * 100.0, 1), abs=0.1)
    assert adv_reg["home"]["drtg"] == adv_reg["away"]["ortg"]
    assert adv_reg["home"]["net_rtg"] == pytest.approx(round(adv_reg["home"]["ortg"] - adv_reg["home"]["drtg"], 1), abs=0.1)
    # Four Factors: efg_pct = (44 + 0.5*16)/80 = 0.65, tov_pct = 10/86.8, oreb_pct = 12/(12+24)=0.3333, ft_rate = 20/80 = 0.25
    assert adv_reg["home"]["efg_pct"] == pytest.approx(0.65, abs=0.001)
    assert adv_reg["home"]["tov_pct"] == pytest.approx(round(10 / 86.8, 4), abs=0.001)
    assert adv_reg["home"]["oreb_pct"] == pytest.approx(round(12 / 36, 4), abs=0.001)
    assert adv_reg["home"]["ft_rate"] == pytest.approx(0.25, abs=0.001)
    assert isinstance(adv_reg.get("four_factors_summary_zh"), str) and len(adv_reg["four_factors_summary_zh"]) > 5

    # Entity-bound AFUs include Four Factors / pace / ratings
    ff_afus = [u for u in g_reg.get("atomic_fact_units", []) if "four_factors" in str(u.get("metric_family") or "") or "advanced_team" in str(u.get("metric_family") or "")]
    assert len(ff_afus) >= 1, "FINAL game must mint Four Factors / advanced_team_factors AFUs"

    # 2. 1-OT (45-min) FINAL game: pace_40 scaled by 40/45!
    g_ot = by_gid["G-20261222-OT"]
    adv_ot = g_ot.get("advanced_team_factors")
    assert isinstance(adv_ot, Mapping)
    assert adv_ot["game_minutes"] == 45
    # game_poss = (100.0 + 98.8)/2 = 99.4; pace_40 = 99.4 * (40/45) = 88.4
    assert adv_ot["game_possessions"] == pytest.approx(99.4, abs=0.05)
    assert adv_ot["pace_40"] == pytest.approx(round(99.4 * 40.0 / 45.0, 1), abs=0.1)

    # 3. Missing oreb/tov FINAL game -> strict Unknown != 0
    g_miss = by_gid["G-20261222-MISSING"]
    adv_miss = g_miss.get("advanced_team_factors")
    assert isinstance(adv_miss, Mapping)
    assert adv_miss["home"]["possessions_est"] is None
    assert adv_miss["home"]["ortg"] is None
    assert adv_miss["home"]["tov_pct"] is None
    assert adv_miss["home"]["oreb_pct"] is None
    assert adv_miss["pace_40"] is None
    # efg_pct & ft_rate only need fgm/tpm/fga/fta which ARE present
    assert adv_miss["home"]["efg_pct"] is not None
    assert adv_miss["home"]["ft_rate"] is not None

    # 4. Schedule fatigue on 2026-12-22 (SZ & GD played 12-18, 12-20, 12-21 -> B2B & 5天4赛)
    fat_reg = g_reg.get("schedule_fatigue")
    assert isinstance(fat_reg, Mapping)
    assert fat_reg["home"]["rest_days"] == 0
    assert fat_reg["home"]["is_back_to_back"] is True
    assert fat_reg["home"]["games_in_last_5d"] >= 3
    assert fat_reg["home"]["consecutive_road_games"] == 0  # home game
    assert isinstance(fat_reg.get("fatigue_summary_zh"), str) and "背靠背" in fat_reg["fatigue_summary_zh"]

    # 5. SCHEDULED game on 2026-12-23 -> advanced_team_factors is None, schedule_fatigue & without_star_redistribution populated
    slate_23 = compute_daily_slate(
        ds, active_on_date="2026-12-23", club=None, season=SEASON_2627, tier="public", bypass_materialized=True
    )
    g_sched = slate_23["games"][0]
    assert g_sched["game_id"] == "G-20261223-SCHED"
    assert g_sched.get("advanced_team_factors") is None, "SCHEDULED game must have advanced_team_factors=None"

    fat_23 = g_sched.get("schedule_fatigue")
    assert isinstance(fat_23, Mapping)
    assert fat_23["away"]["is_back_to_back"] is True
    assert fat_23["away"]["consecutive_road_games"] >= 3
    assert isinstance(fat_23.get("fatigue_summary_zh"), str) and "客场" in fat_23["fatigue_summary_zh"]

    # Without-X redistribution: GD_STAR (G_on=3, G_off=4 including 12-22) -> GD_SURGE surfaced; BK_ZOU (0 GP) -> NOT surfaced
    redist = g_sched.get("without_star_redistribution")
    assert isinstance(redist, list) and len(redist) >= 1
    gd_entries = [r for r in redist if r.get("absent_person_uid") == "PERS-GD-STAR"]
    assert len(gd_entries) == 1
    beneficiaries = gd_entries[0].get("beneficiaries") or []
    assert any(b.get("person_uid") == "PERS-GD-SURGE" and float(b.get("ppg_delta") or 0) >= 3.0 for b in beneficiaries)
    # GD_BENCH had 0 delta -> excluded
    assert not any(b.get("person_uid") == "PERS-GD-BENCH" for b in beneficiaries)
    # BK_ZOU has 0 GP (len(G_on)=0 < 3) -> must NOT fabricate redistribution
    assert not any(r.get("absent_person_uid") == "PERS-BK-ZOU" for r in redist)

    # 6. get_game_dossier & get_team_profile also expose the new fields
    srv = TieredKnowledgeMCPServer(ds)
    dossier = _call_tool(srv, "get_game_dossier", {"game_id": "G-20261222-REG"})
    assert isinstance(dossier.get("advanced_team_factors"), Mapping)
    assert dossier["advanced_team_factors"]["game_minutes"] == 40
    assert isinstance(dossier.get("schedule_fatigue"), Mapping)
    assert isinstance(dossier.get("historical_context_signals"), list)

    profile = _call_tool(srv, "get_team_profile", {"club": SZ_ORG, "season": SEASON_2627})
    assert isinstance(profile.get("advanced_team_factors"), Mapping)
    assert profile["advanced_team_factors"].get("ortg") is not None


def test_req293_e1_materialized_vs_realtime_parity(tmp_path: Path) -> None:
    ds = _build_stage61_dataset()
    # Stage files so build_materialized_analytics can precompute
    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    for fname, raw in ds._source_files.items() if hasattr(ds, "_source_files") else ():
        pass

    # Write dataset tables to staging dir cleanly
    (staging / "person_registry.json").write_text(json.dumps({"schema": "cba-kb.person-registry.v1", "persons": list(ds.persons)}, ensure_ascii=False), encoding="utf-8")
    (staging / "organization_profiles.json").write_text(json.dumps({"schema": "cba-kb.organization-profiles.v1", "organizations": list(ds.organizations)}, ensure_ascii=False), encoding="utf-8")
    (staging / "master_rows.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ds.master_rows), encoding="utf-8")
    (staging / "match_results.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ds.match_results), encoding="utf-8")
    (staging / "game_logs").mkdir(parents=True, exist_ok=True)
    (staging / "game_logs" / "player_game_stats.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ds.game_logs), encoding="utf-8")
    (staging / "season_stats.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ds.season_stats), encoding="utf-8")
    (staging / "injury_availability_events.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ds.injury_availability_events), encoding="utf-8")
    (staging / "club_season_standings.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ds.club_season_standings), encoding="utf-8")
    (staging / "operational_checkpoint.json").write_text(json.dumps(ds.operational_checkpoint, ensure_ascii=False), encoding="utf-8")
    (staging / "coverage_ledger.json").write_text(json.dumps({"observed_until": "2026-12-23"}, ensure_ascii=False), encoding="utf-8")

    summary, reused = build_materialized_analytics(staging)
    assert reused is False
    mat_doc = json.loads((staging / MATERIALIZED_VIEWS_FILENAME).read_text(encoding="utf-8"))
    ds.materialized_analytics = mat_doc

    for target_date in ("2026-12-22", "2026-12-23"):
        mat_slate = compute_daily_slate(ds, active_on_date=target_date, club=None, season=SEASON_2627, tier="public", bypass_materialized=False)
        live_slate = compute_daily_slate(ds, active_on_date=target_date, club=None, season=SEASON_2627, tier="public", bypass_materialized=True)
        assert len(mat_slate["games"]) >= 1
        for g in mat_slate["games"]:
            assert isinstance(g.get("schedule_fatigue"), Mapping), f"Missing schedule_fatigue on {g['game_id']}"
            assert isinstance(g.get("historical_context_signals"), list), f"Missing historical_context_signals on {g['game_id']}"
            if str(g.get("status") or "").upper() == "FINAL":
                assert isinstance(g.get("advanced_team_factors"), Mapping), f"Missing advanced_team_factors on {g['game_id']}"
        assert mat_slate == live_slate, f"Materialized vs live mismatch on {target_date}"


# ---------------------------------------------------------------------------
# ENG-293-E2: Career/Historical Context (No Double-Counting) & Zombie Folding
# ---------------------------------------------------------------------------

def test_req293_e2_career_no_double_counting_incomplete_guard_and_extremes() -> None:
    ds = _build_stage61_dataset()
    slate_22 = compute_daily_slate(
        ds, active_on_date="2026-12-22", club=None, season=SEASON_2627, tier="public", bypass_materialized=True
    )
    by_gid = {g["game_id"]: g for g in slate_22["games"]}
    g_reg = by_gid["G-20261222-REG"]
    hist_sigs = g_reg.get("historical_context_signals")
    assert isinstance(hist_sigs, list) and len(hist_sigs) >= 1

    # 1. SZ_STAR: 4860 (prior seasons) + 120 (6 prior 2026-2027 game_logs) = 4980 before; + 28 = 5008 after!
    # Must NOT double-count the 2026-2027 season_totals (148) which would wrongly give 5128!
    star_ms = [
        s for s in hist_sigs
        if s.get("code") == "CAREER_MILESTONE_REACHED"
        and (s.get("details") or {}).get("person_uid") == "PERS-SZ-STAR"
        and (s.get("details") or {}).get("metric") == "points"
    ]
    assert len(star_ms) == 1, f"Expected exact 5000-pt milestone for SZ_STAR, got {hist_sigs}"
    det = star_ms[0]["details"]
    assert det["career_totals_complete"] is True
    assert det["before_total"] == 4980, f"Double-counted current season! before_total={det['before_total']}"
    assert det["after_total"] == 5008
    assert det["threshold"] == 5000

    # 2. SZ_INC has season_totals=None in 2024-2025 -> MUST NOT emit career milestone even though 4900+114=5014!
    inc_ms = [
        s for s in hist_sigs
        if s.get("code") in ("CAREER_MILESTONE_REACHED", "CAREER_MILESTONE_COUNTDOWN")
        and (s.get("details") or {}).get("person_uid") == "PERS-SZ-INC"
    ]
    assert inc_ms == [], f"Incomplete career totals must NEVER emit career milestone: {inc_ms}"

    # Verify direct helper returns career_totals_complete=False for PERS-SZ-INC
    ff_mod = importlib.import_module("cba_kb.mcp_domains.four_factors_and_historical_context")
    agg_fn = getattr(ff_mod, "aggregate_career_totals_dedup", None)
    assert callable(agg_fn)
    inc_agg = agg_fn(
        ds.season_stats, ds.game_logs, person_uid="PERS-SZ-INC", target_season=SEASON_2627,
        cutoff_date="2026-12-22", cutoff_game_id="G-20261222-REG",
    )
    assert inc_agg["career_totals_complete"] is False

    # 3. Team multi-season extreme: SZ scored 120 > 108 (25-26) and > 105 (16-17) -> cites 自2016-2017赛季以来
    team_ext = [s for s in hist_sigs if s.get("code") == "TEAM_HISTORICAL_EXTREME"]
    assert any("2016-2017" in str(s.get("summary_zh") or "") for s in team_ext), f"Expected since-2016-2017 team extreme, got {hist_sigs}"

    # 4. SCHEDULED game countdown: BK_ACTIVE has 2992 rebounds -> 8 away from 3000 (<= 12)
    slate_23 = compute_daily_slate(
        ds, active_on_date="2026-12-23", club=None, season=SEASON_2627, tier="public", bypass_materialized=True
    )
    g_sched = slate_23["games"][0]
    sched_hist = g_sched.get("historical_context_signals") or []
    bk_cd = [
        s for s in sched_hist
        if s.get("code") == "CAREER_MILESTONE_COUNTDOWN"
        and (s.get("details") or {}).get("person_uid") == "PERS-BK-ACTIVE"
        and (s.get("details") or {}).get("metric") == "rebounds"
    ]
    assert len(bk_cd) == 1, f"Expected 3000-reb countdown for BK_ACTIVE, got {sched_hist}"
    assert bk_cd[0]["details"]["current_total"] == 2992
    assert bk_cd[0]["details"]["remaining"] == 8
    assert bk_cd[0]["details"]["threshold"] == 3000


def test_req293_e2_zombie_rotation_folding_keeps_confirmed_injured_star() -> None:
    ds = _build_stage61_dataset()
    slate_23 = compute_daily_slate(
        ds, active_on_date="2026-12-23", club=None, season=SEASON_2627, tier="public", bypass_materialized=True
    )
    g_sched = slate_23["games"][0]
    inj_sigs = [s for s in (g_sched.get("news_value_signals") or []) if s.get("code") == "KEY_INJURY_MATCHUP"]
    assert len(inj_sigs) == 1, f"Expected KEY_INJURY_MATCHUP signal, got {g_sched.get('news_value_signals')}"
    sig = inj_sigs[0]
    items = (sig.get("details") or {}).get("injuries_and_absences") or []
    uids = {it.get("person_uid") for it in items}

    # Confirmed injured 0-GP star (邹雨宸) MUST be 100% preserved!
    assert "PERS-BK-ZOU" in uids, "Confirmed injured 0-GP star 邹雨宸 must NOT be folded"
    assert "邹雨宸" in str(sig.get("summary_zh") or "")

    # Recent rotation absence (廖三宁: played 6 games, missed last 4) MUST be preserved!
    assert "PERS-BK-RECENT" in uids, "Recent rotation absence 廖三宁 must be preserved"

    # Uninjured 0-GP zombie rotation (杜伯超) on >=10-game team MUST be folded out!
    assert "PERS-BK-ZOMBIE" not in uids, "0-GP no-injury zombie rotation 杜伯超 must be folded when team_games_played >= 10"
    assert "杜伯超" not in str(sig.get("summary_zh") or "")
    assert int((sig.get("details") or {}).get("folded_season_zero_gp_inactive_count") or 0) >= 1


# ---------------------------------------------------------------------------
# ENG-293-E3: Season Shorthand Normalization & Incremental Invariant Memo
# ---------------------------------------------------------------------------

def test_req293_e3_season_shorthand_normalization_and_invalid_span_rejection() -> None:
    rpg = importlib.import_module("cba_kb.mcp_domains.resolve_param_guard")
    norm_fn = getattr(rpg, "normalize_season_param", None)
    assert callable(norm_fn), "resolve_param_guard.normalize_season_param must exist"

    assert norm_fn("2026-27") == "2026-2027"
    assert norm_fn("2026/27") == "2026-2027"
    assert norm_fn("2026/2027") == "2026-2027"
    assert norm_fn("26-27") == "2026-2027"
    assert norm_fn("99-00") == "1999-2000"
    assert norm_fn("2026-2027") == "2026-2027"
    # Invalid spans must NOT be normalized
    assert norm_fn("2026-29") == "2026-29"
    assert norm_fn("2026-26") == "2026-26"

    ds = _build_stage61_dataset()
    srv = TieredKnowledgeMCPServer(ds)
    base = _call_tool(srv, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-22", "season": "2026-2027"})
    for shorthand in ("2026-27", "2026/27", "26-27"):
        alt = _call_tool(srv, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-22", "season": shorthand})
        assert alt == base, f"Season shorthand {shorthand!r} must return identical payload to '2026-2027'"

    # Also works on get_team_profile & resolve_entity
    tp_full = _call_tool(srv, "get_team_profile", {"club": SZ_ORG, "season": "2026-2027"})
    tp_short = _call_tool(srv, "get_team_profile", {"club": SZ_ORG, "season": "2026-27"})
    assert tp_short == tp_full

    # Invalid span "2026-29" must be strictly rejected via JSON-RPC error
    bad_resp = _call_tool_raw(srv, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-22", "season": "2026-29"})
    assert "error" in bad_resp, f"Invalid season span '2026-29' must be rejected, got {bad_resp}"


def test_req293_e3_incremental_invariant_memo_and_zero_false_negative(tmp_path: Path) -> None:
    memo_mod = importlib.import_module("cba_kb.refresh_stages.incremental_invariant_memo")
    assert hasattr(memo_mod, "INVARIANT_MEMO_FILENAME")

    # Build a minimal valid instance snapshot for two-pass refresh
    inst_dir = tmp_path / "instance"
    inst_dir.mkdir(parents=True, exist_ok=True)
    orgs = [
        {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "short_name": "深圳", "org_type": "CLUB", "status": "ACTIVE"},
        {"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "org_type": "CLUB", "status": "ACTIVE"},
        {"organization_id": BK_ORG, "canonical_name": "北京控股", "short_name": "北控", "org_type": "CLUB", "status": "ACTIVE"},
    ]
    persons = [
        {
            "person_uid": "PERS-SZ-HE000001", "canonical_name": "贺希宁",
            "primary_organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [{"organization_id": SZ_ORG, "organization_name": "深圳新世纪", "season_start": SEASON_2627, "season_end": SEASON_2627, "role": "PLAYER"}],
        },
        {
            "person_uid": "PERS-GD-HU000002", "canonical_name": "胡明轩",
            "primary_organization_id": GD_ORG, "current_club": "广东宏远",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [{"organization_id": GD_ORG, "organization_name": "广东宏远", "season_start": SEASON_2627, "season_end": SEASON_2627, "role": "PLAYER"}],
        },
    ]
    roster_ledger = [
        {"person_uid": "PERS-SZ-HE000001", "organization_id": SZ_ORG, "club": "深圳新世纪", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
        {"person_uid": "PERS-GD-HU000002", "organization_id": GD_ORG, "club": "广东宏远", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
    ]
    hist_match = _make_match(
        gid="G-HIST-2425-01", gdate="2024-11-10", season=SEASON_2425,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_name="深圳新世纪", away_name="广东宏远",
        home_score=100, away_score=95,
        quarter_scores={"home": [25, 25, 25, 25], "away": [24, 24, 24, 23]},
    )
    cur_match_1 = _make_match(
        gid="G-CUR-2627-01", gdate="2026-12-20", season=SEASON_2627,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_name="深圳新世纪", away_name="广东宏远",
        home_score=102, away_score=96,
        quarter_scores={"home": [26, 25, 26, 25], "away": [24, 24, 24, 24]},
    )
    hist_log = _make_log(
        gid="G-HIST-2425-01", gdate="2024-11-10", season=SEASON_2425,
        uid="PERS-SZ-HE000001", pname="贺希宁", oid=SZ_ORG, opp_oid=GD_ORG, pts=22,
    )
    cur_log_1 = _make_log(
        gid="G-CUR-2627-01", gdate="2026-12-20", season=SEASON_2627,
        uid="PERS-SZ-HE000001", pname="贺希宁", oid=SZ_ORG, opp_oid=GD_ORG, pts=24,
    )

    def _write_snapshot(matches: List[Dict[str, Any]], logs: List[Dict[str, Any]], obs_date: str) -> None:
        (inst_dir / "organization_profiles.json").write_text(json.dumps({"schema": "cba-kb.organization-profiles.v1", "organizations": orgs}, ensure_ascii=False), encoding="utf-8")
        (inst_dir / "person_registry.json").write_text(json.dumps({"schema": "cba-kb.person-registry.v1", "persons": persons}, ensure_ascii=False), encoding="utf-8")
        (inst_dir / "club_season_roster_ledger.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in roster_ledger), encoding="utf-8")
        (inst_dir / "match_results.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in matches), encoding="utf-8")
        (inst_dir / "game_logs.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in logs), encoding="utf-8")
        (inst_dir / "operational_checkpoint.json").write_text(json.dumps({
            "target_season": SEASON_2627, "observed_until": obs_date, "release_id": f"v{cba_kb.__version__}",
        }, ensure_ascii=False), encoding="utf-8")

    _write_snapshot([hist_match, cur_match_1], [hist_log, cur_log_1], "2026-12-20")
    out1 = tmp_path / "out_pass1"
    rec1 = refresh_instance_shards(inst_dir, out1, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec1["semantic_invariants_passed"] is True
    assert rec1["semantic_invariant_violations"] == 0
    memo1_path = out1 / "staging" / memo_mod.INVARIANT_MEMO_FILENAME
    assert memo1_path.is_file(), "Pass 1 must persist staging/invariant_memo.json"
    assert rec1.get("invariant_memo_used") is False

    # Pass 2: add 1 new current-season game (historical 2024-2025 unchanged; GD person HTML unchanged)
    cur_match_2 = _make_match(
        gid="G-CUR-2627-02", gdate="2026-12-22", season=SEASON_2627,
        home_oid=SZ_ORG, away_oid=BK_ORG, home_name="深圳新世纪", away_name="北京控股",
        home_score=104, away_score=99,
        quarter_scores={"home": [26, 26, 26, 26], "away": [25, 25, 25, 24]},
        round_num=2,
    )
    cur_log_2 = _make_log(
        gid="G-CUR-2627-02", gdate="2026-12-22", season=SEASON_2627,
        uid="PERS-SZ-HE000001", pname="贺希宁", oid=SZ_ORG, opp_oid=BK_ORG, pts=26,
    )
    _write_snapshot([hist_match, cur_match_1, cur_match_2], [hist_log, cur_log_1, cur_log_2], "2026-12-22")
    out2 = tmp_path / "out_pass2"
    rec2 = refresh_instance_shards(inst_dir, out2, previous_output_dir=out1, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec2["semantic_invariants_passed"] is True
    assert rec2["semantic_invariant_violations"] == 0
    assert rec2.get("refresh_kind") == "incremental_same_version"
    assert rec2.get("invariant_memo_used") is True
    assert int(rec2.get("invariant_memo_reused_html_pages") or 0) >= 1
    assert int(rec2.get("invariant_memo_reused_historical_seasons") or 0) >= 1

    # Adversarial zero-false-negative check: inject a real INV-05 violation into a previously memoized HTML page!
    gd_html = out2 / "public_site" / "persons" / "pers-gd-hu000002.html"
    assert gd_html.is_file()
    gd_html.write_text(gd_html.read_text(encoding="utf-8") + "\n<p>League registration lists role as HEAD_COACH</p>\n", encoding="utf-8")
    tampered_report = run_semantic_invariants(out2, fail_closed=False, prior_dir=out1)
    assert tampered_report["passed"] is False
    assert tampered_report["total_violations"] > 0
    assert tampered_report["invariants"]["INV-05"]["violations"] > 0
