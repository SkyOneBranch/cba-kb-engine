"""Acceptance tests for REQ-292 (Phase 3 Stage 6 · cba-kb-engine v2.9.2).

Covers:
- ENG-292-E0: Version monotonicity (>= 2.9.2), safety-zone line caps (mcp_domains <= 950L,
  pipeline <= 1050L, facades <= 250L), T2 naming guard, 15-tool lock, zero deps, Wire v3.6.0 freeze.
- ENG-292-E1: daily_slate schedule_time, captured_at, FINAL quarter_scores (+ flow_summary),
  team_totals (Unknown != 0), key_stat_diffs (+ entity-bound AFUs), SCHEDULED Unknown != 0,
  and 100% parity between materialized fast path and bypass_materialized=True real-time path.
- ENG-292-E2: KEY_INJURY_MATCHUP Tier-1 (confirmed active injury, 0-game star allowed) vs
  Tier-2 (unexplained >=3 consecutive absences requiring current or prior-season rotation baseline),
  zero duplicate '连续缺席X场，连缺X场', per-team top-3 cap and priority ordering.
- ENG-292-E3: Single canonical team display name per (org_id, season) across daily_slate header,
  KEY_INJURY_MATCHUP player prefix, and h2h_desc; refresh_receipt.json refresh_kind stratification
  ('cold_or_cross_version' vs 'incremental_same_version') and incremental SLO fields.
"""
from __future__ import annotations

import hashlib
import json
import re
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping

import cba_kb
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.definitions import TIERED_TOOL_DEFINITIONS
from cba_kb.mcp_domains.thick_query_views import compute_daily_slate
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.refresh_stages.materialized_views import (
    MATERIALIZED_VIEWS_FILENAME,
    MATERIALIZED_VIEWS_IMPL_VERSION,
    build_materialized_analytics,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"
CONTRACT_V36_PATH = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_6.json"
CONTRACT_V36_SHA256 = "7a9c92de2a8b8447268e3e85656bfe1e3cf540a65c9545355cd9f17774d20401"
_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

SEASON_2627 = "2026-2027"
SEASON_2526 = "2025-2026"
GS_ORG = "ORG-CBA-GUANGSHA"
BK_ORG = "ORG-CBA-BEIKONG"
SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"

_PUB_AUTH = AuthContext(
    effective_tier="public",
    client_kind="test-req292",
    principal_masked="test:req292",
    authenticated=True,
)


def _parse_semver_tuple(ver: str) -> tuple[int, int, int]:
    parts = ver.strip().split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts), f"Non-3-part semver: {ver!r}"
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def _call_tool(srv: TieredKnowledgeMCPServer, name: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
    resp = srv.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": dict(arguments)}},
        auth_context=_PUB_AUTH,
    )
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
    reb: int,
    oreb: int | None,
    dreb: int | None,
    ast: int,
    stl: int,
    blk: int,
    tov: int,
    fgm: int,
    fga: int,
    fg3m: int,
    fg3a: int,
    ftm: int,
    fta: int,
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
        "player_uid": uid,
        "player_name": pname,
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
            "canonical_url": f"https://official.req292.test/gamelog/{gid}/{uid}",
            "captured_at": "2026-12-20T15:00:00Z",
        },
        "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
    }


def _build_stage6_dataset() -> KnowledgeDataset:
    ev_sha = "b" * 64
    organizations = [
        {"organization_id": GS_ORG, "canonical_name": "浙江广厦", "short_name": "浙江广厦", "org_type": "CLUB"},
        {"organization_id": BK_ORG, "canonical_name": "北京控股", "short_name": "北京控股", "org_type": "CLUB"},
        {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "short_name": "深圳", "org_type": "CLUB"},
        {"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "org_type": "CLUB"},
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
        })
        master_rows.append({
            "person_uid": uid,
            "player_name": name,
            "organization_id": oid,
            "club": club,
            "season": SEASON_2627,
            "status_code": "ACTIVE",
        })

    # Guangsha active roster (5 starters + 1 injured star + 5 absent/injured candidates to test cap & tiers)
    gs_starters = [
        ("PERS-292000000001", "胡金秋"),
        ("PERS-292000000002", "孙铭徽"),
        ("PERS-292000000003", "朱俊龙"),
        ("PERS-292000000004", "赵岩昊"),
        ("PERS-292000000005", "巴里布朗"),
    ]
    for uid, nm in gs_starters:
        _add_player(uid, nm, GS_ORG, "浙江广厦")

    # GS Tier-1 confirmed injury (0 games played, summary ALREADY contains 缺席 -> must NOT duplicate 连缺)
    _add_player("PERS-292000000006", "赵嘉仁", GS_ORG, "浙江广厦")
    # GS Tier-2 current-season rotation player (>=10 mpg, missed 4 games)
    _add_player("PERS-292000000007", "吴骁", GS_ORG, "浙江广厦")
    # GS Tier-2 prior-season rotation player (0 games this season, 2025-2026 gp=30 mpg=18.5, missed 5 games)
    _add_player("PERS-292000000008", "许可", GS_ORG, "浙江广厦")
    # GS 0-game third-string fringe player (no injury event, no prior rotation, missed 5 games -> MUST EXCLUDE)
    _add_player("PERS-292000000009", "三阵新秀甲", GS_ORG, "浙江广厦")
    # GS low-minute fringe player (no injury event, 3.0 mpg this season, missed 4 games -> MUST EXCLUDE)
    _add_player("PERS-292000000010", "边缘替补乙", GS_ORG, "浙江广厦")
    # GS extra confirmed injuries to test per-team top-3 cap (total 5 qualifying on GS: 3 Tier-1 + 2 Tier-2)
    _add_player("PERS-292000000011", "伤兵一号", GS_ORG, "浙江广厦")
    _add_player("PERS-292000000012", "伤兵二号", GS_ORG, "浙江广厦")

    # Beikong active roster (5 starters + 邹雨宸 0-game preseason injury + 0-game fringe player)
    bk_starters = [
        ("PERS-292000000021", "廖三宁"),
        ("PERS-292000000022", "张帆"),
        ("PERS-292000000023", "沈梓捷"),
        ("PERS-292000000024", "萨林杰"),
        ("PERS-292000000025", "里勒"),
    ]
    for uid, nm in bk_starters:
        _add_player(uid, nm, BK_ORG, "北京控股")
    # BK Tier-1 preseason injured star (0 games played in 2026-2027, summary has NO 缺席/连缺 -> allowed to append 连缺)
    _add_player("PERS-292000000026", "邹雨宸", BK_ORG, "北京控股")
    # BK 0-game fringe player with NO injury event -> MUST EXCLUDE
    _add_player("PERS-292000000027", "北控三阵丙", BK_ORG, "北京控股")

    # 5 prior FINAL games for GS & BK so consecutive_team_games_missed >= 3..5 is real
    match_results: List[Dict[str, Any]] = [
        {
            "game_id": "G292-01", "season": SEASON_2627, "match_type": "REGULAR", "round": 1,
            "game_date": "2026-12-10", "schedule_time": "2026-12-10 19:35:00",
            "captured_at": "2026-12-10T14:30:00Z", "status": "FINAL",
            "home_org_id": GS_ORG, "home_team": "浙江广厦", "home_score": 108,
            "away_org_id": BK_ORG, "away_team": "北京控股", "away_score": 96,
            "quarter_scores": {"home": [28, 26, 29, 25], "away": [22, 24, 25, 25]},
            "visibility": "public_safe", "public_export_allowed": True,
        },
        {
            "game_id": "G292-02", "season": SEASON_2627, "match_type": "REGULAR", "round": 2,
            "game_date": "2026-12-12", "schedule_time": "2026-12-12 19:35:00",
            "captured_at": "2026-12-12T14:30:00Z", "status": "FINAL",
            "home_org_id": GS_ORG, "home_team": "浙江广厦", "home_score": 100,
            "away_org_id": SZ_ORG, "away_team": "深圳", "away_score": 92,
            "quarter_scores": {"home": [25, 25, 25, 25], "away": [23, 23, 23, 23]},
            "visibility": "public_safe", "public_export_allowed": True,
        },
        {
            "game_id": "G292-03", "season": SEASON_2627, "match_type": "REGULAR", "round": 3,
            "game_date": "2026-12-14", "schedule_time": "2026-12-14 19:35:00",
            "captured_at": "2026-12-14T14:30:00Z", "status": "FINAL",
            "home_org_id": BK_ORG, "home_team": "北京控股", "home_score": 98,
            "away_org_id": GD_ORG, "away_team": "广东", "away_score": 94,
            "quarter_scores": {"home": [24, 24, 25, 25], "away": [23, 23, 24, 24]},
            "visibility": "public_safe", "public_export_allowed": True,
        },
        {
            "game_id": "G292-04", "season": SEASON_2627, "match_type": "REGULAR", "round": 4,
            "game_date": "2026-12-16", "schedule_time": "2026-12-16 19:35:00",
            "captured_at": "2026-12-16T14:30:00Z", "status": "FINAL",
            "home_org_id": GS_ORG, "home_team": "浙江广厦", "home_score": 104,
            "away_org_id": GD_ORG, "away_team": "广东", "away_score": 95,
            "quarter_scores": {"home": [26, 26, 26, 26], "away": [24, 24, 24, 23]},
            "visibility": "public_safe", "public_export_allowed": True,
        },
        {
            "game_id": "G292-05", "season": SEASON_2627, "match_type": "REGULAR", "round": 5,
            "game_date": "2026-12-18", "schedule_time": "2026-12-18 19:35:00",
            "captured_at": "2026-12-18T14:30:00Z", "status": "FINAL",
            "home_org_id": BK_ORG, "home_team": "北京控股", "home_score": 101,
            "away_org_id": SZ_ORG, "away_team": "深圳", "away_score": 97,
            "quarter_scores": {"home": [25, 26, 25, 25], "away": [24, 24, 25, 24]},
            "visibility": "public_safe", "public_export_allowed": True,
        },
        # Target FINAL game on 2026-12-20 (with rich boxscore, 3pt/reb/tov diffs, and partial missing oreb)
        {
            "game_id": "G292-FINAL", "season": SEASON_2627, "match_type": "REGULAR", "round": 6,
            "game_date": "2026-12-20", "schedule_time": "2026-12-20 19:35:00",
            "captured_at": "2026-12-20T15:32:10Z", "status": "FINAL",
            "home_org_id": GS_ORG, "home_team": "浙江广厦", "home_score": 112,
            "away_org_id": BK_ORG, "away_team": "北京控股", "away_score": 98,
            "quarter_scores": {"home": [30, 28, 26, 28], "away": [22, 24, 27, 25]},
            "visibility": "public_safe", "public_export_allowed": True,
        },
        # Target SCHEDULED game on 2026-12-21 (tests schedule_time, Unknown != 0, KEY_INJURY_MATCHUP, canonical team names)
        {
            "game_id": "G292-SCHED", "season": SEASON_2627, "match_type": "REGULAR", "round": 7,
            "game_date": "2026-12-21", "schedule_time": "2026-12-21 19:35:00",
            "captured_at": "2026-12-20T18:00:00Z", "status": "SCHEDULED",
            "home_org_id": GS_ORG, "home_team": "浙江广厦", "home_score": None,
            "away_org_id": BK_ORG, "away_team": "北京控股", "away_score": None,
            "visibility": "public_safe", "public_export_allowed": True,
        },
    ]

    game_logs: List[Dict[str, Any]] = []
    # Wu Xiao (Tier-2 current rotation) and fringe player played ONLY in G292-01 (so they miss G292-02, G292-04, G292-FINAL = 3 games)
    game_logs.append(_make_log(
        gid="G292-01", gdate="2026-12-10", season=SEASON_2627,
        uid="PERS-292000000007", pname="吴骁", oid=GS_ORG, opp_oid=BK_ORG,
        pts=10, reb=8, oreb=3, dreb=5, ast=2, stl=1, blk=1, tov=1,
        fgm=4, fga=7, fg3m=0, fg3a=0, ftm=2, fta=2, minutes=22.0,
    ))
    game_logs.append(_make_log(
        gid="G292-01", gdate="2026-12-10", season=SEASON_2627,
        uid="PERS-292000000010", pname="边缘替补乙", oid=GS_ORG, opp_oid=BK_ORG,
        pts=0, reb=0, oreb=0, dreb=0, ast=0, stl=0, blk=0, tov=0,
        fgm=0, fga=1, fg3m=0, fg3a=0, ftm=0, fta=0, minutes=3.0,
    ))
    # Starters play in all prior games so team game counts work
    for gid_p, gd_p, h_o, a_o in (
        ("G292-01", "2026-12-10", GS_ORG, BK_ORG),
        ("G292-02", "2026-12-12", GS_ORG, SZ_ORG),
        ("G292-03", "2026-12-14", BK_ORG, GD_ORG),
        ("G292-04", "2026-12-16", GS_ORG, GD_ORG),
        ("G292-05", "2026-12-18", BK_ORG, SZ_ORG),
    ):
        if GS_ORG in (h_o, a_o):
            opp = a_o if h_o == GS_ORG else h_o
            for uid, nm in gs_starters:
                game_logs.append(_make_log(
                    gid=gid_p, gdate=gd_p, season=SEASON_2627, uid=uid, pname=nm, oid=GS_ORG, opp_oid=opp,
                    pts=20, reb=6, oreb=2, dreb=4, ast=4, stl=1, blk=1, tov=2,
                    fgm=8, fga=14, fg3m=2, fg3a=5, ftm=2, fta=2, minutes=30.0,
                ))
        if BK_ORG in (h_o, a_o):
            opp = a_o if h_o == BK_ORG else h_o
            for uid, nm in bk_starters:
                game_logs.append(_make_log(
                    gid=gid_p, gdate=gd_p, season=SEASON_2627, uid=uid, pname=nm, oid=BK_ORG, opp_oid=opp,
                    pts=19, reb=5, oreb=1, dreb=4, ast=3, stl=1, blk=0, tov=2,
                    fgm=7, fga=15, fg3m=1, fg3a=5, ftm=4, fta=5, minutes=30.0,
                ))

    # G292-FINAL full 5v5 boxscore: GS 112 (14x 3PM, 48 REB, 10 TOV, 26 AST) vs BK 98 (6x 3PM, 36 REB, 18 TOV, 18 AST)
    # Leave away oreb/dreb as None on one player to verify Unknown != 0 in team_totals!
    gs_final_lines = [
        ("PERS-292000000001", "胡金秋", 28, 12, 4, 8, 2, 1, 2, 1, 11, 16, 2, 4, 4, 5),
        ("PERS-292000000002", "孙铭徽", 24, 6, 1, 5, 10, 3, 0, 3, 8, 15, 4, 8, 4, 4),
        ("PERS-292000000003", "朱俊龙", 18, 10, 3, 7, 4, 1, 1, 2, 6, 11, 3, 6, 3, 4),
        ("PERS-292000000004", "赵岩昊", 16, 8, 2, 6, 4, 1, 0, 2, 6, 12, 3, 7, 1, 2),
        ("PERS-292000000005", "巴里布朗", 26, 12, 2, 10, 6, 2, 0, 2, 10, 18, 2, 6, 4, 5),
    ]
    for uid, nm, pts, reb, oreb, dreb, ast, stl, blk, tov, fgm, fga, fg3m, fg3a, ftm, fta in gs_final_lines:
        game_logs.append(_make_log(
            gid="G292-FINAL", gdate="2026-12-20", season=SEASON_2627,
            uid=uid, pname=nm, oid=GS_ORG, opp_oid=BK_ORG,
            pts=pts, reb=reb, oreb=oreb, dreb=dreb, ast=ast, stl=stl, blk=blk, tov=tov,
            fgm=fgm, fga=fga, fg3m=fg3m, fg3a=fg3a, ftm=ftm, fta=fta, minutes=32.0,
        ))
    bk_final_lines = [
        ("PERS-292000000021", "廖三宁", 24, 6, None, None, 6, 2, 0, 4, 9, 18, 2, 6, 4, 5),
        ("PERS-292000000022", "张帆", 18, 5, 1, 4, 3, 1, 0, 3, 6, 14, 2, 7, 4, 4),
        ("PERS-292000000023", "沈梓捷", 16, 11, 3, 8, 2, 0, 2, 4, 7, 12, 0, 0, 2, 4),
        ("PERS-292000000024", "萨林杰", 22, 9, 2, 7, 4, 1, 1, 4, 8, 16, 1, 5, 5, 6),
        ("PERS-292000000025", "里勒", 18, 5, 1, 4, 3, 1, 0, 3, 7, 15, 1, 4, 3, 4),
    ]
    for uid, nm, pts, reb, oreb, dreb, ast, stl, blk, tov, fgm, fga, fg3m, fg3a, ftm, fta in bk_final_lines:
        game_logs.append(_make_log(
            gid="G292-FINAL", gdate="2026-12-20", season=SEASON_2627,
            uid=uid, pname=nm, oid=BK_ORG, opp_oid=GS_ORG,
            pts=pts, reb=reb, oreb=oreb, dreb=dreb, ast=ast, stl=stl, blk=blk, tov=tov,
            fgm=fgm, fga=fga, fg3m=fg3m, fg3a=fg3a, ftm=ftm, fta=fta, minutes=32.0,
        ))

    season_stats: List[Dict[str, Any]] = [
        # Prior-season rotation baseline for 许可 (2025-2026 REGULAR: 30 games, 18.5 mpg)
        {
            "person_uid": "PERS-292000000008",
            "player_name": "许可",
            "organization_id": GS_ORG,
            "season": SEASON_2526,
            "competition_phase": "REGULAR",
            "games_played": 30,
            "minutes_per_game": 18.5,
            "points_per_game": 9.2,
            "visibility": "public_safe",
            "public_export_allowed": True,
        },
    ]

    # Standings with sponsor name "浙江浙商证券" for Guangsha to test canonical display consistency (ENG-292-E3)
    standings = [
        {
            "organization_id": GS_ORG,
            "season": SEASON_2627,
            "season_team_name": "浙江浙商证券",
            "canonical_club_name": "浙江广厦",
            "wins": 4,
            "losses": 0,
            "rank": 1,
            "visibility": "public_safe",
            "public_export_allowed": True,
        },
        {
            "organization_id": BK_ORG,
            "season": SEASON_2627,
            "season_team_name": "北京控股",
            "canonical_club_name": "北京控股",
            "wins": 2,
            "losses": 2,
            "rank": 8,
            "visibility": "public_safe",
            "public_export_allowed": True,
        },
    ]

    injury_events = [
        # BK preseason injured star (0 games played, summary does NOT contain 缺席/连缺)
        {
            "event_id": "INJ-292-BK-ZYC",
            "person_uid": "PERS-292000000026",
            "player_name": "邹雨宸",
            "organization_id": BK_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-01",
            "availability_code": "OUT_INDEFINITE",
            "resolution_status": "ACTIVE",
            "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
            "authority_tier": "A",
            "summary_zh": "膝关节术前康复观察",
            "source_url": "https://official.req292.test/injuries/bk-zyc",
            "raw_sha256": ev_sha,
            "visibility": "public_safe",
            "public_export_allowed": True,
        },
        # GS confirmed injury (0 games played, summary ALREADY contains 缺席)
        {
            "event_id": "INJ-292-GS-ZJR",
            "person_uid": "PERS-292000000006",
            "player_name": "赵嘉仁",
            "organization_id": GS_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-05",
            "availability_code": "OUT_WEEKS",
            "resolution_status": "ACTIVE",
            "epistemic_basis": "CLUB_OFFICIAL_ANNOUNCEMENT",
            "authority_tier": "A",
            "summary_zh": "脚踝扭伤预计缺席4周",
            "source_url": "https://official.req292.test/injuries/gs-zjr",
            "raw_sha256": ev_sha,
            "visibility": "public_safe",
            "public_export_allowed": True,
        },
        # Two extra GS confirmed injuries to verify per-team cap of 3
        {
            "event_id": "INJ-292-GS-S1",
            "person_uid": "PERS-292000000011",
            "player_name": "伤兵一号",
            "organization_id": GS_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-11",
            "availability_code": "OUT_WEEKS",
            "resolution_status": "ACTIVE",
            "epistemic_basis": "CLUB_OFFICIAL_ANNOUNCEMENT",
            "authority_tier": "A",
            "summary_zh": "肩部拉伤恢复中",
            "source_url": "https://official.req292.test/injuries/gs-s1",
            "raw_sha256": ev_sha,
            "visibility": "public_safe",
            "public_export_allowed": True,
        },
        {
            "event_id": "INJ-292-GS-S2",
            "person_uid": "PERS-292000000012",
            "player_name": "伤兵二号",
            "organization_id": GS_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-12",
            "availability_code": "DAY_TO_DAY",
            "resolution_status": "ACTIVE",
            "epistemic_basis": "CLUB_OFFICIAL_ANNOUNCEMENT",
            "authority_tier": "A",
            "summary_zh": "手腕挫伤每日观察",
            "source_url": "https://official.req292.test/injuries/gs-s2",
            "raw_sha256": ev_sha,
            "visibility": "public_safe",
            "public_export_allowed": True,
        },
    ]

    files: Dict[str, bytes] = {
        "organization_profiles.json": json.dumps({"organizations": organizations}, ensure_ascii=False).encode("utf-8"),
        "person_registry.json": json.dumps({"persons": persons}, ensure_ascii=False).encode("utf-8"),
        "master_rows.jsonl": "\n".join(json.dumps(r, ensure_ascii=False) for r in master_rows).encode("utf-8"),
        "match_results.jsonl": "\n".join(json.dumps(r, ensure_ascii=False) for r in match_results).encode("utf-8"),
        "game_logs/game_logs.jsonl": "\n".join(json.dumps(r, ensure_ascii=False) for r in game_logs).encode("utf-8"),
        "season_stats.jsonl": "\n".join(json.dumps(r, ensure_ascii=False) for r in season_stats).encode("utf-8"),
        "club_season_standings.jsonl": "\n".join(json.dumps(r, ensure_ascii=False) for r in standings).encode("utf-8"),
        "injury_availability_events.jsonl": "\n".join(json.dumps(r, ensure_ascii=False) for r in injury_events).encode("utf-8"),
        "operational_checkpoint.json": json.dumps(
            {
                "target_season": SEASON_2627,
                "observed_until": "2026-12-20",
                "data_as_of_date": "2026-12-20",
                "has_v33_injury_extension": True,
            },
            ensure_ascii=False,
        ).encode("utf-8"),
    }
    return KnowledgeDataset._from_file_map(files, audited_shards=True, from_engine_shard=True)


# ---------------------------------------------------------------------------
# T292-01 (ENG-292-E0): Version monotonicity, line caps, T2 naming & freeze locks
# ---------------------------------------------------------------------------
def test_req292_e0_version_line_caps_naming_and_contract_freeze() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    py_ver = str(pyproject["project"]["version"])
    assert py_ver == cba_kb.__version__
    assert _parse_semver_tuple(py_ver) >= (2, 9, 2), f"Expected version >= 2.9.2, got {py_ver!r}"
    assert list(pyproject["project"].get("dependencies") or ()) == []
    assert len(TIERED_TOOL_DEFINITIONS) == 15

    # Wire Contract v3.6.0 byte-for-byte freeze
    c_bytes = CONTRACT_V36_PATH.read_bytes()
    assert len(c_bytes) == 3071
    assert hashlib.sha256(c_bytes).hexdigest() == CONTRACT_V36_SHA256

    # Line count & T2 naming safety-zone guards
    assert len((SRC_PKG / "instance_refresh.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "mcp_tools.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "refresh_stages" / "pipeline.py").read_text(encoding="utf-8").splitlines()) <= 1050

    new_mod = SRC_PKG / "mcp_domains" / "postgame_recap_and_injury_quality.py"
    assert new_mod.is_file(), "New modular helper postgame_recap_and_injury_quality.py must exist"
    assert len(new_mod.read_text(encoding="utf-8").splitlines()) <= 400

    for md_file in sorted((SRC_PKG / "mcp_domains").glob("*.py")):
        low = md_file.name.lower()
        assert not low.startswith("drive"), f"Forbidden drive* prefix: {md_file.name}"
        for sub in _T2_FORBIDDEN_SUBSTRINGS:
            assert sub not in low, f"Forbidden T2 substring {sub!r} in {md_file.name}"
        lines = len(md_file.read_text(encoding="utf-8").splitlines())
        assert lines <= 950, f"{md_file.name} exceeds 950-line cap: {lines}"


# ---------------------------------------------------------------------------
# T292-02 (ENG-292-E1): daily_slate kickoff/postgame recap & materialized parity
# ---------------------------------------------------------------------------
def test_req292_e1_daily_slate_recap_fields_and_materialized_parity(tmp_path: Path) -> None:
    ds = _build_stage6_dataset()
    srv = TieredKnowledgeMCPServer(ds)

    # 1) FINAL game on 2026-12-20
    slate_final = _call_tool(srv, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-20"})
    assert slate_final["status"] == "FOUND"
    g_fin = next(g for g in slate_final["games"] if g["game_id"] == "G292-FINAL")

    assert g_fin.get("schedule_time") == "2026-12-20 19:35:00"
    assert g_fin.get("captured_at") == "2026-12-20T15:32:10Z"

    qs = g_fin.get("quarter_scores")
    assert isinstance(qs, dict)
    assert qs["home"] == [30, 28, 26, 28]
    assert qs["away"] == [22, 24, 27, 25]
    flow = qs.get("flow_summary")
    assert isinstance(flow, dict)
    assert flow["first_half_score"] == {"home": 58, "away": 46, "margin": 12}
    assert flow["third_quarter_cum_score"] == {"home": 84, "away": 73, "margin": 11}
    assert flow["final_margin"] == 14
    assert flow["is_overtime"] is False

    tt = g_fin.get("team_totals")
    assert isinstance(tt, dict) and tt.get("status") == "AVAILABLE"
    tt_h, tt_a = tt["home"], tt["away"]
    assert tt_h["points"] == 112 and tt_a["points"] == 98
    assert tt_h["tpm"] == 14 and tt_a["tpm"] == 6
    assert tt_h["rebounds"] == 48 and tt_a["rebounds"] == 36
    assert tt_h["assists"] == 26 and tt_a["assists"] == 18
    assert tt_h["turnovers"] == 10 and tt_a["turnovers"] == 18
    assert tt_h["fgm"] == 41 and tt_h["fga"] == 72
    # Unknown != 0: away team had one player with oreb/dreb=None -> must stay None, NEVER 0!
    assert tt_a["oreb"] is None and tt_a["dreb"] is None
    assert tt_h["oreb"] == 12 and tt_h["dreb"] == 36

    diffs = g_fin.get("key_stat_diffs")
    assert isinstance(diffs, list) and 2 <= len(diffs) <= 3
    for d in diffs:
        assert {"metric", "home_val", "away_val", "diff", "summary_zh"}.issubset(d.keys())
        assert isinstance(d["summary_zh"], str) and d["summary_zh"].strip()
    diff_metrics = {d["metric"] for d in diffs}
    assert "three_point_points_diff" in diff_metrics or "three_point_made" in diff_metrics

    # Entity-bound AFUs emitted for key_stat_diffs
    afus = g_fin.get("atomic_fact_units") or []
    diff_afus = [u for u in afus if str(u.get("metric_family") or "").startswith("key_stat_diff_")]
    assert len(diff_afus) == len(diffs)
    for u in diff_afus:
        assert u["entity_id"] == f"{GS_ORG}:{BK_ORG}"

    # 2) SCHEDULED game on 2026-12-21 (Unknown != 0: NO fake zeros!)
    slate_sched = _call_tool(srv, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-21"})
    g_sched = next(g for g in slate_sched["games"] if g["game_id"] == "G292-SCHED")
    assert g_sched.get("schedule_time") == "2026-12-21 19:35:00"
    assert g_sched.get("captured_at") == "2026-12-20T18:00:00Z"
    assert g_sched.get("quarter_scores") is None
    assert g_sched.get("team_totals") is None
    assert g_sched.get("key_stat_diffs") == []

    # 3) Materialized fast path vs bypass_materialized=True real-time parity
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)
    # Write staging files from dataset
    for fname, raw_obj in (
        ("organization_profiles.json", {"organizations": list(ds.organizations)}),
        ("person_registry.json", {"persons": list(ds.persons)}),
        ("operational_checkpoint.json", dict(ds.operational_checkpoint)),
    ):
        (staging_dir / fname).parent.mkdir(parents=True, exist_ok=True); (staging_dir / fname).write_text(json.dumps(raw_obj, ensure_ascii=False), encoding="utf-8")
    for fname, rows in (
        ("master_rows.jsonl", ds.master_rows),
        ("match_results.jsonl", ds.match_results),
        ("game_logs/game_logs.jsonl", ds.game_logs),
        ("season_stats.jsonl", ds.season_stats),
        ("club_season_standings.jsonl", ds.club_season_standings),
        ("injury_availability_events.jsonl", ds.injury_availability_events),
    ):
        (staging_dir / fname).parent.mkdir(parents=True, exist_ok=True); (staging_dir / fname).write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
            encoding="utf-8",
        )

    mat_summary, _ = build_materialized_analytics(staging_dir)
    assert mat_summary["daily_slate_count"] >= 2
    mat_doc = json.loads((staging_dir / MATERIALIZED_VIEWS_FILENAME).read_text(encoding="utf-8"))
    assert mat_doc["impl_version"] == MATERIALIZED_VIEWS_IMPL_VERSION
    assert MATERIALIZED_VIEWS_IMPL_VERSION >= "v2.9.2"

    ds.materialized_analytics = mat_doc
    for q_date in ("2026-12-20", "2026-12-21"):
        mat_res = compute_daily_slate(
            ds,
            active_on_date=q_date,
            date_from=None,
            date_to=None,
            club=None,
            season=None,
            as_of=None,
            as_of_game=None,
            tier="public",
            bypass_materialized=False,
        )
        live_res = compute_daily_slate(
            ds,
            active_on_date=q_date,
            date_from=None,
            date_to=None,
            club=None,
            season=None,
            as_of=None,
            as_of_game=None,
            tier="public",
            bypass_materialized=True,
        )
        assert mat_res == live_res, f"Materialized vs live mismatch on {q_date}"


# ---------------------------------------------------------------------------
# T292-03 (ENG-292-E2 & E3): Injury-rotation separation, no dup text, canonical team display
# ---------------------------------------------------------------------------
def test_req292_e2_e3_injury_rotation_separation_and_canonical_team_display() -> None:
    ds = _build_stage6_dataset()
    srv = TieredKnowledgeMCPServer(ds)
    slate = _call_tool(srv, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-21"})
    g_sched = next(g for g in slate["games"] if g["game_id"] == "G292-SCHED")

    inj_sig = next((s for s in (g_sched.get("news_value_signals") or []) if s.get("code") == "KEY_INJURY_MATCHUP"), None)
    assert inj_sig is not None
    items = inj_sig["details"]["injuries_and_absences"]
    uids = {x["person_uid"] for x in items}
    summary = inj_sig["summary_zh"]

    # Tier 1: 0-game preseason injured star 邹雨宸 MUST be preserved; 赵嘉仁 MUST be preserved
    assert "PERS-292000000026" in uids, "Preseason injured star 邹雨宸 (0 games) must be retained"
    assert "PERS-292000000006" in uids, "Confirmed injured player 赵嘉仁 must be retained"

    # Zero-game fringe & low-minute fringe with NO injury event MUST be excluded
    assert "PERS-292000000009" not in uids, "0-game third-string player without injury must be excluded"
    assert "PERS-292000000010" not in uids, "Low-minute fringe player (3.0 mpg) without injury must be excluded"
    assert "PERS-292000000027" not in uids, "BK 0-game third-string player without injury must be excluded"

    # Per-team cap <= 3 (GS had 3 confirmed injuries + 2 rotation absences -> capped to top 3, prioritizing Tier 1)
    gs_items = [x for x in items if x["organization_id"] == GS_ORG]
    bk_items = [x for x in items if x["organization_id"] == BK_ORG]
    assert len(gs_items) == 3, f"GS should be capped to 3 items, got {len(gs_items)}"
    assert len(bk_items) == 1, f"BK should only have 邹雨宸, got {bk_items}"
    assert all(x.get("qualification_tier") == "CONFIRMED_INJURY" for x in gs_items)

    # Duplicate phrase guard: NEVER '连续缺席X场，连缺X场' or '缺席4周，连缺'
    assert not re.search(r"连续缺席\d+场，连缺\d+场", summary), f"Duplicate absence text in {summary!r}"
    assert "缺席4周，连缺" not in summary, f"Duplicate 缺席+连缺 text in {summary!r}"

    # Verify Tier-2 rotation inclusion when GS has fewer than 3 confirmed injuries
    ds_t2 = _build_stage6_dataset()
    ds_t2.injury_availability_events = [
        e for e in ds_t2.injury_availability_events if e.get("event_id") in ("INJ-292-BK-ZYC", "INJ-292-GS-ZJR")
    ]
    srv_t2 = TieredKnowledgeMCPServer(ds_t2)
    slate_t2 = _call_tool(srv_t2, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-21"})
    g_t2 = next(g for g in slate_t2["games"] if g["game_id"] == "G292-SCHED")
    sig_t2 = next(s for s in g_t2["news_value_signals"] if s["code"] == "KEY_INJURY_MATCHUP")
    uids_t2 = {x["person_uid"] for x in sig_t2["details"]["injuries_and_absences"]}
    assert "PERS-292000000007" in uids_t2, "Current-season rotation player 吴骁 (>=10 mpg) must qualify (Tier 2)"
    assert "PERS-292000000008" in uids_t2, "Prior-season rotation player 许可 (30G, 18.5 mpg) must qualify (Tier 2)"
    assert "PERS-292000000009" not in uids_t2
    assert "PERS-292000000010" not in uids_t2
    assert not re.search(r"连续缺席\d+场，连缺\d+场", sig_t2["summary_zh"])
    # Tier-2 objective phrasing: must say 连续缺席X场 without speculating 因伤
    wx_item = next(x for x in sig_t2["details"]["injuries_and_absences"] if x["person_uid"] == "PERS-292000000007")
    assert wx_item.get("qualification_tier") == "ROTATION_ABSENCE"
    assert "因伤" not in str(wx_item.get("summary_zh") or "")

    # ENG-292-E3: Canonical team display consistency within the same game
    assert g_sched["home_team"] == "浙江广厦"
    assert g_sched["home_team_name"] == "浙江广厦"
    assert all(x["team_name"] == "浙江广厦" for x in gs_items)
    assert "广厦（浙江浙商证券）" not in summary, f"Mixed sponsor display leaked into signal: {summary!r}"
    assert "本季前序交手浙江广厦" in summary, f"H2H must use canonical display name: {summary!r}"
    # team_names context itself retains display_competition_name for audit/disambiguation
    assert g_sched["team_names"]["home"]["display_competition_name"] == "广厦（浙江浙商证券）"


# ---------------------------------------------------------------------------
# T292-04 (ENG-292-E3): refresh_receipt.json refresh_kind stratification & SLO
# ---------------------------------------------------------------------------
def test_req292_e3_refresh_receipt_refresh_kind_and_slo(tmp_path: Path) -> None:
    from tests.acceptance.test_req291_stage5_perf_disambiguation_and_domain_freshness import (
        _write_synthetic_snapshot,
    )

    approved_dir = tmp_path / "approved"
    _write_synthetic_snapshot(approved_dir)

    out_cold = tmp_path / "out_cold"
    rec_cold = refresh_instance_shards(
        approved_dir,
        out_cold,
        enforce_production_floors=False, reject_synthetic_stubs=False,
    )
    assert rec_cold.get("refresh_kind") == "cold_or_cross_version"
    assert rec_cold.get("incremental_slo_ceiling_seconds") == 240
    assert rec_cold.get("incremental_slo_met") is None

    # Same-version incremental refresh (Pass 2 using out_cold as previous_output_dir)
    out_inc = tmp_path / "out_inc"
    rec_inc = refresh_instance_shards(
        approved_dir,
        out_inc,
        previous_output_dir=out_cold,
        enforce_production_floors=False, reject_synthetic_stubs=False,
    )
    assert rec_inc.get("refresh_kind") == "incremental_same_version"
    assert rec_inc.get("incremental_slo_ceiling_seconds") == 240
    assert rec_inc.get("incremental_slo_met") is True

    # Cross-version refresh: simulate a v2.9.1 previous output dir -> must classify as cold_or_cross_version
    out_prev_old = tmp_path / "out_prev_v291"
    import shutil
    shutil.copytree(out_cold, out_prev_old)
    old_mat_p = out_prev_old / "staging" / MATERIALIZED_VIEWS_FILENAME
    old_mat = json.loads(old_mat_p.read_text(encoding="utf-8"))
    old_mat["impl_version"] = "v2.9.1-r1"
    old_mat_p.write_text(json.dumps(old_mat, ensure_ascii=False), encoding="utf-8")
    old_rec_p = out_prev_old / "refresh_receipt.json"
    old_rec = json.loads(old_rec_p.read_text(encoding="utf-8"))
    old_rec["engine_version"] = "2.9.1"
    old_rec["release_id"] = "v2.9.1"
    old_rec_p.write_text(json.dumps(old_rec, ensure_ascii=False), encoding="utf-8")

    out_cross = tmp_path / "out_cross"
    rec_cross = refresh_instance_shards(
        approved_dir,
        out_cross,
        previous_output_dir=out_prev_old,
        enforce_production_floors=False, reject_synthetic_stubs=False,
    )
    assert rec_cross.get("refresh_kind") == "cold_or_cross_version"
    assert rec_cross.get("incremental_slo_met") is None
    assert rec_cross.get("materialized_views_reused") is False
