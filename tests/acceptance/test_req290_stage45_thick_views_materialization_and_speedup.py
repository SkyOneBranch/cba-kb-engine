"""REQ-290 (v2.9.0 · Phase 3 Stage 4.5 · Wire Contract v3.5.0) Stage A frozen acceptance tests.

Covers all REQ-290 functional specs (ENG-290-E1 .. ENG-290-E4) using 100% synthetic clean-room fixtures:
- T290-01 (Architecture & Locks): 15-tool lock, 100% stdlib dependencies = [], monotonic version >= (2, 9, 0),
  KnowledgeDataset identity, strict module line ceilings (<=250 / <=1,500 / <=1,200), T2 filename ban,
  and query_stats_and_games expanded schema.
- T290-02 (ENG-290-E1 Thick Query Views): query_stats_and_games mode="daily_slate", enhanced mode="matches"
  (date_from/date_to + scope="all"|"upcoming"|"completed" + summary), and mode="team_leaders"
  (active_roster_only=True default excluding historical departed players, dynamic min_games, multi-metric
  sort_by, AFUs, INV-17 zero combine leak).
- T290-03 (ENG-290-E2 Materialized Hot Views <50ms & Dirty Cache): refresh-instance-shards builds
  materialized_analytics_v1.json for team_profile / player_form / team_leaders / daily_slate;
  no-as_of hot calls hit cache <50ms with 100% parity against live compute; as_of/as_of_game bypasses
  cache causally; Pass 2 invalidates materialized cache on input mutations; SQLite/sharded/memory 3-way parity.
- T290-04 (ENG-290-E3 Team oreb/dreb, Pregame Baseline AFUs & Exact Career Milestone):
  get_game_dossier.team_totals.{home,away}.{oreb,dreb} strictly following Unknown != 0 + team_stat_pair AFU;
  PLAYER_SEASON_HIGH pregame_season_avg_pts & prior_season_high_pts structured AFUs;
  EXACT_CAREER_MILESTONE activation with full integer season_totals and False fuse when any prior row is None.
- T290-05 (ENG-290-E4 Speedup, Substage Timings & Wire Contract v3.5.0):
  Byte-exact docs/contracts/cross_repo_contract_v3_5.json (2,560B, SHA-256 98c394d3...),
  validate_cross_repo_contract_v3_5 positive/negative checks, 0-byte locks on v3..v3_4 contracts,
  DELETE-mode zero-sidecar SQLite batch build, and stage_timings_ms substage keys
  (shards_pack_ms / sqlite_build_ms / invariants_ms).
"""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import tarfile
import time
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

import cba_kb
from cba_kb import instance_refresh, mcp_tools
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains import dataset as dataset_mod
from cba_kb.mcp_domains import rulesets_and_slo
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import TIERED_TOOL_DEFINITIONS, KnowledgeDataset

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
GS_ORG = "ORG-CBA-GUANGSHA"
JL_ORG = "ORG-CBA-JILIN"

SEASON_2627 = "2026-2027"
SEASON_2526 = "2025-2026"
SEASON_2425 = "2024-2025"

PUBLIC_AUTH = AuthContext("public", "test-req290-pub", "test:public", True)
SCOUT_AUTH = AuthContext("club_scout", "test-req290-scout", "test:scout", True)

_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

EXPECTED_CONTRACT_V3_5_BYTES = 2560
EXPECTED_CONTRACT_V3_5_SHA256 = "98c394d3c8dd1612406c2944dd3cf2f82d03001c36a7e34fc26a6efc6f8d9733"

FROZEN_CONTRACT_LOCKS: Dict[str, str] = {
    "docs/contracts/cross_repo_contract_v3.json": "43d0697ea682ddab70cc6c8495a0422e942b3198faaed00cf5c9c16176e1a935",
    "docs/contracts/cross_repo_contract_v3_1.json": "0e82523046d7e17cea83be9ecf94b5e02c9b83a2409605f7c68bbc407ba22fdb",
    "docs/contracts/cross_repo_contract_v3_2.json": "a93295c9ac041cdc047fd69659b1c7b8e20d8f9601ed35897b59ae8f494285d6",
    "docs/contracts/cross_repo_contract_v3_3.json": "f564db00bd22c894dace5ceaed9285585ed59d8f2796b5d15dc10c8a037506f9",
    "docs/contracts/cross_repo_contract_v3_4.json": "abee2ec6c29e10c8416a25991f3fc99d1d95dcf4c9149efd51695ef2e24c6f54",
}


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _write_manifest(batch: Path, *, contract_version: str = "0.2.0") -> None:
    files_sha = {
        f.relative_to(batch).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
        for f in sorted(batch.rglob("*"))
        if f.is_file() and f.name != "manifest.json"
    }
    _write_json(
        batch / "manifest.json",
        {
            "contract_version": contract_version,
            "batch_id": batch.name,
            "files_sha256": files_sha,
        },
    )


def _all_21_orgs() -> List[Dict[str, Any]]:
    orgs: List[Dict[str, Any]] = []
    for spec in _CLUB_SPECS:
        orgs.append(
            {
                "organization_id": spec.organization_id,
                "canonical_name": spec.canonical_name,
                "short_name": spec.short_name,
                "aliases": list(
                    dict.fromkeys([spec.canonical_name, spec.short_name, *spec.short_names, *spec.predecessors])
                ),
                "status": spec.status,
                "seasons": [SEASON_2526, SEASON_2627] if spec.status != "HISTORICAL_DISSOLVED" else [SEASON_2526],
            }
        )
    return orgs


def _domain_coverage_payload(ts: str) -> Dict[str, Any]:
    sources = {
        k: {"status": "SUCCEEDED", "stale": False, "last_attempt_at": ts, "last_success_at": ts}
        for k in ("domestic", "coaches", "notices", "national_games", "fiba_reports")
    }
    return {
        "schema": "cba-kb.domain-coverage.v1",
        "freshness": {"last_attempt_at": ts, "last_success_at": ts, "stale": False, "sources": sources},
        "domains": {"injury_availability_events": {"record_count": 3, "status": "SUCCEEDED"}},
    }


def _call_jsonrpc(
    server: TieredKnowledgeMCPServer,
    tool_name: str,
    arguments: Dict[str, Any],
    *,
    auth_context: AuthContext = PUBLIC_AUTH,
) -> Dict[str, Any]:
    resp = server.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}},
        auth_context=auth_context,
    )
    assert "result" in resp, f"JSON-RPC error on {tool_name}: {resp}"
    res = resp["result"]
    assert res.get("isError") is not True, f"Tool error on {tool_name}: {res}"
    sc = res.get("structuredContent")
    if isinstance(sc, dict):
        return sc
    return json.loads(res["content"][0]["text"])


def _build_stage45_dataset(*, include_oreb_dreb: bool = True, full_season_totals: bool = True) -> KnowledgeDataset:
    """Build synthetic in-memory KnowledgeDataset exercising all REQ-290 E1/E2/E3 scenarios."""
    ev_sha = hashlib.sha256(b"req290-official-evidence").hexdigest()
    orgs = _all_21_orgs()

    # Shenzhen active players (5 domestic + 1 foreign) + 1 departed historical player + 1 head coach
    # Guangdong active players (5 domestic) + 1 retired injured person
    persons: List[Dict[str, Any]] = [
        # Shenzhen active domestic
        {
            "person_uid": "PERS-290000000001", "canonical_name": "贺希宁",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        {
            "person_uid": "PERS-290000000002", "canonical_name": "周鹏",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        {
            "person_uid": "PERS-290000000003", "canonical_name": "王浩然",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        {
            "person_uid": "PERS-290000000004", "canonical_name": "孙浩钦",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        {
            "person_uid": "PERS-290000000005", "canonical_name": "容子峰",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        # Shenzhen active foreign player ("巴吉")
        {
            "person_uid": "PERS-290000000006", "canonical_name": "巴吉",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        # Shenzhen departed historical player (ONLY played in 2024-2025, MUST be excluded when active_roster_only=True)
        {
            "person_uid": "PERS-290000000007", "canonical_name": "顾全旧将",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": None,
            "last_registered_season": SEASON_2425, "last_registered_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [{"organization_id": SZ_ORG, "season_start": SEASON_2425, "season_end": SEASON_2425, "role": "PLAYER"}],
        },
        # Shenzhen head coach (MUST be excluded from KEY_INJURY_MATCHUP)
        {
            "person_uid": "PERS-290000000008", "canonical_name": "郑永刚主帅",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "HEAD_COACH", "roles": ["HEAD_COACH"],
        },
        # Guangdong active players (5)
        {
            "person_uid": "PERS-290000000011", "canonical_name": "胡明轩",
            "primary_organization_id": GD_ORG, "organization_id": GD_ORG, "current_club": "广东宏远",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        {
            "person_uid": "PERS-290000000012", "canonical_name": "徐杰",
            "primary_organization_id": GD_ORG, "organization_id": GD_ORG, "current_club": "广东宏远",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        {
            "person_uid": "PERS-290000000013", "canonical_name": "杜润旺",
            "primary_organization_id": GD_ORG, "organization_id": GD_ORG, "current_club": "广东宏远",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        {
            "person_uid": "PERS-290000000014", "canonical_name": "任骏飞",
            "primary_organization_id": GD_ORG, "organization_id": GD_ORG, "current_club": "广东宏远",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        {
            "person_uid": "PERS-290000000015", "canonical_name": "张皓嘉",
            "primary_organization_id": GD_ORG, "organization_id": GD_ORG, "current_club": "广东宏远",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
        # Guangdong retired player (MUST be excluded from KEY_INJURY_MATCHUP)
        {
            "person_uid": "PERS-HIST-2900000016", "canonical_name": "易建联退役",
            "primary_organization_id": GD_ORG, "organization_id": GD_ORG, "current_club": None,
            "primary_role": "PLAYER", "roles": ["PLAYER"],
        },
    ]

    master_rows = [
        {"person_uid": f"PERS-29000000000{i}", "organization_id": SZ_ORG, "season": SEASON_2627, "club_official": "深圳新世纪"}
        for i in range(1, 6)
    ] + [
        {"person_uid": f"PERS-29000000001{i}", "organization_id": GD_ORG, "season": SEASON_2627, "club_official": "广东宏远"}
        for i in range(1, 6)
    ]
    foreign_rows = [
        {"person_uid": "PERS-290000000006", "organization_id": SZ_ORG, "season": SEASON_2627, "club": "深圳新世纪", "player_name": "巴吉"}
    ]

    # 6 FINAL games for SZ (2026-12-01..2026-12-15) + 2 SCHEDULED games (2026-12-15 evening & 2026-12-18)
    match_results: List[Dict[str, Any]] = [
        {
            "game_id": "GAME-290-01", "season": SEASON_2627, "game_date": "2026-12-01", "status": "FINAL",
            "match_type": "REGULAR", "round": 1, "home_org_id": SZ_ORG, "home_team": "深圳马可波罗", "home_score": 102,
            "away_org_id": GD_ORG, "away_team": "广东东阳光", "away_score": 96,
            "quarter_scores": {"home": [26, 25, 26, 25], "away": [24, 24, 24, 24]},
        },
        {
            "game_id": "GAME-290-02", "season": SEASON_2627, "game_date": "2026-12-04", "status": "FINAL",
            "match_type": "REGULAR", "round": 2, "home_org_id": GD_ORG, "home_team": "广东东阳光", "home_score": 98,
            "away_org_id": SZ_ORG, "away_team": "深圳马可波罗", "away_score": 92,
            "quarter_scores": {"home": [25, 25, 24, 24], "away": [23, 23, 23, 23]},
        },
        {
            "game_id": "GAME-290-03", "season": SEASON_2627, "game_date": "2026-12-07", "status": "FINAL",
            "match_type": "REGULAR", "round": 3, "home_org_id": SZ_ORG, "home_team": "深圳马可波罗", "home_score": 105,
            "away_org_id": GD_ORG, "away_team": "广东东阳光", "away_score": 95,
            "quarter_scores": {"home": [27, 26, 26, 26], "away": [24, 24, 24, 23]},
        },
        {
            "game_id": "GAME-290-04", "season": SEASON_2627, "game_date": "2026-12-10", "status": "FINAL",
            "match_type": "REGULAR", "round": 4, "home_org_id": GD_ORG, "home_team": "广东东阳光", "home_score": 90,
            "away_org_id": SZ_ORG, "away_team": "深圳马可波罗", "away_score": 100,
            "quarter_scores": {"home": [22, 23, 22, 23], "away": [25, 25, 25, 25]},
        },
        {
            "game_id": "GAME-290-05", "season": SEASON_2627, "game_date": "2026-12-12", "status": "FINAL",
            "match_type": "REGULAR", "round": 5, "home_org_id": SZ_ORG, "home_team": "深圳马可波罗", "home_score": 108,
            "away_org_id": GD_ORG, "away_team": "广东东阳光", "away_score": 99,
            "quarter_scores": {"home": [28, 27, 27, 26], "away": [25, 25, 25, 24]},
        },
        {
            "game_id": "GAME-290-06", "season": SEASON_2627, "game_date": "2026-12-15", "status": "FINAL",
            "match_type": "REGULAR", "round": 6, "home_org_id": SZ_ORG, "home_team": "深圳马可波罗", "home_score": 110,
            "away_org_id": GD_ORG, "away_team": "广东东阳光", "away_score": 95,
            "quarter_scores": {"home": [30, 26, 28, 26], "away": [24, 24, 23, 24]},
        },
        # Same-day SCHEDULED game on 2026-12-15
        {
            "game_id": "GAME-290-07", "season": SEASON_2627, "game_date": "2026-12-15", "status": "SCHEDULED",
            "match_type": "REGULAR", "round": 6, "home_org_id": GS_ORG, "home_team": "浙江浙商证券", "home_score": None,
            "away_org_id": SZ_ORG, "away_team": "深圳马可波罗", "away_score": None,
        },
        # Future SCHEDULED game on 2026-12-18
        {
            "game_id": "GAME-290-08", "season": SEASON_2627, "game_date": "2026-12-18", "status": "SCHEDULED",
            "match_type": "REGULAR", "round": 7, "home_org_id": SZ_ORG, "home_team": "深圳马可波罗", "home_score": None,
            "away_org_id": JL_ORG, "away_team": "长白山恩都里", "away_score": None,
        },
    ]

    def _make_gl(
        gid: str, gdate: str, uid: str, pname: str, org_id: str, club: str, opp: str,
        pts: int, reb: int, ast: int, mins: int, fgm: int, fga: int, tpm: int, tpa: int,
        ftm: int, fta: int, stl: int = 1, blk: int = 1, tov: int = 2,
        oreb: Optional[int] = 2, dreb: Optional[int] = None, season: str = SEASON_2627,
    ) -> Dict[str, Any]:
        metrics: Dict[str, Any] = {
            "minutes_played": mins, "points": pts, "rebounds": reb, "assists": ast,
            "steals": stl, "blocks": blk, "turnovers": tov,
            "field_goals_made": fgm, "field_goals_attempted": fga,
            "three_point_made": tpm, "three_point_attempted": tpa,
            "free_throws_made": ftm, "free_throws_attempted": fta,
        }
        if include_oreb_dreb:
            o_v = oreb if oreb is not None else 1
            d_v = dreb if dreb is not None else max(0, reb - o_v)
            metrics["offensive_rebounds"] = o_v
            metrics["defensive_rebounds"] = d_v
        return {
            "game_id": gid, "season": season, "game_date": gdate,
            "person_uid": uid, "player_name": pname, "team_id": org_id, "club": club, "opponent": opp,
            "minutes_played": mins, "points": pts, "rebounds": reb, "assists": ast,
            "steals": stl, "blocks": blk, "turnovers": tov,
            "field_goals_made": fgm, "field_goals_attempted": fga,
            "three_point_made": tpm, "three_point_attempted": tpa,
            "free_throws_made": ftm, "free_throws_attempted": fta,
            "metrics": metrics,
            "visibility": "public_safe",
        }

    game_logs: List[Dict[str, Any]] = []
    # Games 1..5: Baji scores [5, 7, 15, 3, 5] -> prior_cnt=5, prior_avg=7.0 (or [4, 6, 15, 5, 5] -> 7.0; let's use [5, 6, 15, 4, 5] -> 35/5=7.0)
    # Wait: let's make Baji prior 5 games = [4, 6, 15, 4, 5] -> sum=34, avg=6.8, max=15; then Game 6 Baji scores 27!
    baji_pts = [4, 6, 15, 4, 5, 27]
    he_pts = [24, 22, 26, 20, 25, 22]  # He Xining: prior_total=4900 + (24+22+26+20+25=117)? Let's set prior_total=4885 -> before Game 6 = 4885+117=5002? No, make it cross 5000 ON Game 6!
    # 24+22+26+20+25 = 117. If prior_total = 4870 -> before Game 6 = 4987, after Game 6 (+22) = 5009 -> crosses 5000!
    sz_roster_spec = [
        ("PERS-290000000001", "贺希宁", 36, he_pts, 5, 6, 4, 9),
        ("PERS-290000000002", "周鹏", 28, [14, 12, 14, 14, 15, 13], 6, 3, 2, 5),
        ("PERS-290000000003", "王浩然", 30, [18, 16, 18, 20, 22, 16], 7, 2, 1, 3),
        ("PERS-290000000004", "孙浩钦", 26, [20, 18, 16, 20, 20, 16], 4, 8, 1, 4),
        ("PERS-290000000005", "容子峰", 22, [22, 18, 16, 22, 21, 16], 3, 4, 2, 5),
        ("PERS-290000000006", "巴吉", 24, baji_pts, 9, 2, 0, 1),
    ]
    gd_roster_spec = [
        ("PERS-290000000011", "胡明轩", 34, [22, 24, 21, 20, 23, 21], 4, 5, 3, 7),
        ("PERS-290000000012", "徐杰", 32, [18, 20, 19, 18, 20, 19], 3, 9, 3, 6),
        ("PERS-290000000013", "杜润旺", 28, [20, 18, 19, 18, 19, 19], 5, 2, 4, 8),
        ("PERS-290000000014", "任骏飞", 26, [18, 18, 18, 17, 19, 18], 8, 3, 1, 2),
        ("PERS-290000000015", "张皓嘉", 24, [18, 18, 18, 17, 18, 18], 6, 2, 1, 3),
    ]
    final_games = [m for m in match_results if m["status"] == "FINAL"]
    for idx_g, mr in enumerate(final_games):
        gid = mr["game_id"]
        gd = mr["game_date"]
        for uid, pname, mins, pts_seq, reb, ast, tpm, tpa in sz_roster_spec:
            # Make Sun Haoqin only play 2 games (idx 0, 1) to test min_games=3 filtering!
            if uid == "PERS-290000000004" and idx_g >= 2:
                continue
            pts = pts_seq[idx_g]
            tpm_eff = min(tpm, max(0, pts // 3))
            tpa_eff = max(tpa, tpm_eff)
            two_pm = max(0, (pts - tpm_eff * 3) // 2)
            fgm = tpm_eff + two_pm
            fga = max(fgm + 4, tpa_eff + two_pm + 2)
            ftm = pts - (two_pm * 2 + tpm_eff * 3)
            fta = ftm + 1
            game_logs.append(
                _make_gl(
                    gid, gd, uid, pname, SZ_ORG, "深圳马可波罗", "广东东阳光",
                    pts, reb, ast, mins, fgm, fga, tpm_eff, tpa_eff, ftm, fta,
                    oreb=2, dreb=max(0, reb - 2),
                )
            )
        for uid, pname, mins, pts_seq, reb, ast, tpm, tpa in gd_roster_spec:
            pts = pts_seq[idx_g]
            tpm_eff = min(tpm, max(0, pts // 3))
            tpa_eff = max(tpa, tpm_eff)
            two_pm = max(0, (pts - tpm_eff * 3) // 2)
            fgm = tpm_eff + two_pm
            fga = max(fgm + 5, tpa_eff + two_pm + 2)
            ftm = pts - (two_pm * 2 + tpm_eff * 3)
            fta = ftm + 1
            game_logs.append(
                _make_gl(
                    gid, gd, uid, pname, GD_ORG, "广东东阳光", "深圳马可波罗",
                    pts, reb, ast, mins, fgm, fga, tpm_eff, tpa_eff, ftm, fta,
                    oreb=1, dreb=max(0, reb - 1),
                )
            )

    # Historical departed player game_log in 2024-2025 (high minutes/points, MUST NOT appear in 2026-2027 active leaders)
    game_logs.append(
        _make_gl(
            "GAME-HIST-2425-01", "2025-01-10", "PERS-290000000007", "顾全旧将",
            SZ_ORG, "深圳马可波罗", "广东东阳光", 40, 10, 5, 45, 14, 20, 8, 12, 4, 4,
            season=SEASON_2425,
        )
    )

    season_stats: List[Dict[str, Any]] = [
        {
            "person_uid": "PERS-290000000001", "player_name": "贺希宁", "season": SEASON_2425,
            "club": "深圳马可波罗", "organization_id": SZ_ORG, "match_type": "常规赛",
            "games_played": 40, "points_per_game": 20.0, "rebounds_per_game": 5.0, "assists_per_game": 4.0,
            "season_totals": {"points_total": 2400, "rebounds_total": 600, "assists_total": 400, "steals_total": 100, "blocks_total": 30} if full_season_totals else None,
            "visibility": "public_safe",
        },
        {
            "person_uid": "PERS-290000000001", "player_name": "贺希宁", "season": SEASON_2526,
            "club": "深圳马可波罗", "organization_id": SZ_ORG, "match_type": "常规赛",
            "games_played": 42, "points_per_game": 21.0, "rebounds_per_game": 5.2, "assists_per_game": 4.5,
            "season_totals": {"points_total": 2470, "rebounds_total": 620, "assists_total": 420, "steals_total": 110, "blocks_total": 35},
            "visibility": "public_safe",
        },
    ]

    standings = [
        {
            "organization_id": SZ_ORG, "season": SEASON_2627, "season_team_name": "深圳马可波罗",
            "canonical_club_name": "深圳新世纪", "wins": 5, "losses": 1, "rank": 2,
            "regular_raw_sha256": ev_sha, "source_url": "https://official.req290.test/st/sz",
            "known_time": "2026-12-15T23:00:00Z", "visibility": "public_safe",
        },
        {
            "organization_id": GD_ORG, "season": SEASON_2627, "season_team_name": "广东东阳光",
            "canonical_club_name": "广东宏远", "wins": 1, "losses": 5, "rank": 15,
            "regular_raw_sha256": ev_sha, "source_url": "https://official.req290.test/st/gd",
            "known_time": "2026-12-15T23:00:00Z", "visibility": "public_safe",
        },
        {
            "organization_id": GS_ORG, "season": SEASON_2627, "season_team_name": "浙江浙商证券",
            "canonical_club_name": "浙江广厦", "wins": 6, "losses": 0, "rank": 1,
            "regular_raw_sha256": ev_sha, "source_url": "https://official.req290.test/st/gs",
            "known_time": "2026-12-15T23:00:00Z", "visibility": "public_safe",
        },
        {
            "organization_id": JL_ORG, "season": SEASON_2627, "season_team_name": "长白山恩都里",
            "canonical_club_name": "吉林九台", "wins": 2, "losses": 4, "rank": 12,
            "regular_raw_sha256": ev_sha, "source_url": "https://official.req290.test/st/jl",
            "known_time": "2026-12-15T23:00:00Z", "visibility": "public_safe",
        },
    ]

    # Injury events: 1 active player + 1 head coach (must be filtered out) + 1 retired player (must be filtered out)
    injury_events = [
        {
            "event_id": "INJ-290-ACTIVE-1", "person_uid": "PERS-290000000002", "player_name": "周鹏",
            "organization_id": SZ_ORG, "season": SEASON_2627, "event_date": "2026-12-14",
            "availability_code": "OUT_WEEKS", "resolution_status": "ACTIVE",
            "epistemic_basis": "CLUB_OFFICIAL_ANNOUNCEMENT", "authority_tier": "A",
            "summary_zh": "右膝扭伤休战两周", "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED", "public_export_allowed": True,
        },
        {
            "event_id": "INJ-290-COACH-1", "person_uid": "PERS-290000000008", "player_name": "郑永刚主帅",
            "organization_id": SZ_ORG, "season": SEASON_2627, "event_date": "2026-12-14",
            "availability_code": "OUT_WEEKS", "resolution_status": "ACTIVE",
            "epistemic_basis": "CLUB_OFFICIAL_ANNOUNCEMENT", "authority_tier": "A",
            "summary_zh": "主教练流感缺席", "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED", "public_export_allowed": True,
        },
        {
            "event_id": "INJ-290-RETIRED-1", "person_uid": "PERS-HIST-2900000016", "player_name": "易建联退役",
            "organization_id": GD_ORG, "season": SEASON_2627, "event_date": "2026-12-14",
            "availability_code": "OUT_INDEFINITE", "resolution_status": "ACTIVE",
            "epistemic_basis": "TIER_AB_MEDIA_REPORT", "authority_tier": "B",
            "summary_zh": "历史伤病报道", "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED", "public_export_allowed": True,
        },
    ]

    # Combine metrics (internal_full only, MUST NEVER leak into public team_leaders or materialized cache)
    combine_metrics = [
        {
            "person_uid": "PERS-290000000001", "wingspan_cm": 203.5, "standing_reach_cm": 258.0,
            "body_fat_pct": 6.4, "visibility": "internal_full", "sensitivity_domain": "internal_combine",
        }
    ]

    return KnowledgeDataset(
        persons=persons,
        bio_profiles={},
        organizations=orgs,
        master_rows=master_rows,
        season_stats=season_stats,
        game_logs=game_logs,
        stories=[],
        roster_ledger=[],
        registration_time_slices=[],
        coach_role_facets={},
        overseas_tenures=[],
        youth_tenures=[],
        coverage_ledger={},
        operational_checkpoint={"target_season": SEASON_2627, "observed_until": "2026-12-15", "data_as_of_date": "2026-12-15"},
        shenzhen_pilot_context={},
        foreign_rows=foreign_rows,
        match_results=match_results,
        club_season_standings=standings,
        injury_availability_events=injury_events,
        raw_injury_availability_events=injury_events,
        physical_combine_metrics=combine_metrics,
    )


# ---------------------------------------------------------------------------
# T290-01: Architecture Locks, Monotonic Version >= (2, 9, 0) & Schema Checks
# ---------------------------------------------------------------------------
def test_req290_01_architecture_locks_version_and_15_tool_schema() -> None:
    assert KnowledgeDataset is dataset_mod.KnowledgeDataset
    assert mcp_tools.KnowledgeDataset is dataset_mod.KnowledgeDataset

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["dependencies"] == []
    assert pyproject["project"]["version"] == cba_kb.__version__
    ver_parts = cba_kb.__version__.split(".")
    assert len(ver_parts) == 3 and all(p.isdigit() for p in ver_parts)
    assert tuple(int(x) for x in ver_parts) >= (2, 9, 0)

    # 15-tool hard lock
    assert len(TIERED_TOOL_DEFINITIONS) == 15

    # query_stats_and_games expanded schema
    qsg_def = next(t for t in TIERED_TOOL_DEFINITIONS if t["name"] == "query_stats_and_games")
    props = qsg_def["inputSchema"]["properties"]
    modes = set(props["mode"]["enum"])
    assert {"season_stats", "game_logs", "matches", "standings", "daily_slate", "team_leaders"}.issubset(modes)
    assert set(props["scope"]["enum"]) == {"all", "upcoming", "completed"}
    assert props["active_roster_only"]["type"] == "boolean"
    assert props["min_games"]["type"] == "integer"
    sort_enum = set(props["sort_by"]["enum"])
    assert {"minutes", "points", "rebounds", "assists", "steals", "blocks", "tpm", "ts_pct", "efg_pct"}.issubset(sort_enum)

    # MCP serverInfo version == package version
    ds = _build_stage45_dataset()
    srv = TieredKnowledgeMCPServer(ds)
    init_resp = srv.handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        auth_context=PUBLIC_AUTH,
    )
    assert init_resp["result"]["serverInfo"]["version"] == cba_kb.__version__

    # Strict module line ceilings & T2 filename ban
    assert len((SRC_PKG / "instance_refresh.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "mcp_tools.py").read_text(encoding="utf-8").splitlines()) <= 250

    for rs_file in sorted((SRC_PKG / "refresh_stages").glob("*.py")):
        low = rs_file.name.lower()
        assert not low.startswith("drive"), f"Forbidden drive* in refresh_stages: {rs_file.name}"
        for sub in _T2_FORBIDDEN_SUBSTRINGS:
            assert sub not in low, f"Forbidden T2 substring {sub!r} in refresh_stages/{rs_file.name}"
        assert len(rs_file.read_text(encoding="utf-8").splitlines()) <= 1500, f"Line cap exceeded: {rs_file.name}"

    for md_file in sorted((SRC_PKG / "mcp_domains").glob("*.py")):
        low = md_file.name.lower()
        assert not low.startswith("drive"), f"Forbidden drive* in mcp_domains: {md_file.name}"
        for sub in _T2_FORBIDDEN_SUBSTRINGS:
            assert sub not in low, f"Forbidden T2 substring {sub!r} in mcp_domains/{md_file.name}"
        assert len(md_file.read_text(encoding="utf-8").splitlines()) <= 1200, f"Line cap exceeded: {md_file.name}"


# ---------------------------------------------------------------------------
# T290-02 (ENG-290-E1): Thick Views inside query_stats_and_games
# ---------------------------------------------------------------------------
def test_req290_e1_daily_slate_matches_scope_and_team_leaders() -> None:
    ds = _build_stage45_dataset()
    srv = TieredKnowledgeMCPServer(ds)

    # 1. mode="daily_slate" on 2026-12-15 (has 1 FINAL + 1 SCHEDULED)
    slate = _call_jsonrpc(srv, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-15"})
    assert slate["status"] == "FOUND"
    assert slate["mode"] == "daily_slate"
    assert slate["date"] == "2026-12-15"
    games = slate["games"]
    assert len(games) == 2
    gids = {g["game_id"] for g in games}
    assert gids == {"GAME-290-06", "GAME-290-07"}

    g_final = next(g for g in games if g["game_id"] == "GAME-290-06")
    assert g_final["status"] == "FINAL"
    assert isinstance(g_final.get("team_names"), dict) and g_final["team_names"]["home"] is not None
    assert g_final.get("home_standing") is not None and g_final.get("away_standing") is not None
    assert isinstance(g_final.get("news_value_score"), int) and 0 <= g_final["news_value_score"] <= 100
    assert isinstance(g_final.get("news_value_signals"), list) and len(g_final["news_value_signals"]) <= 3
    assert isinstance(g_final.get("atomic_fact_units"), list) and len(g_final["atomic_fact_units"]) > 0

    g_sched = next(g for g in games if g["game_id"] == "GAME-290-07")
    assert g_sched["status"] == "SCHEDULED"
    inj_sigs = [s for s in g_sched.get("news_value_signals", []) if s.get("code") == "KEY_INJURY_MATCHUP"]
    assert inj_sigs, "SCHEDULED game with active injured player must emit KEY_INJURY_MATCHUP"
    inj_entries = inj_sigs[0]["details"]["injuries_and_absences"]
    inj_uids = {e.get("person_uid") for e in inj_entries}
    assert "PERS-290000000002" in inj_uids, "Active injured player 周鹏 must be included"
    assert "PERS-290000000008" not in inj_uids, "Head coach must be excluded from KEY_INJURY_MATCHUP"
    assert "PERS-HIST-2900000016" not in inj_uids, "Retired/inactive player must be excluded from KEY_INJURY_MATCHUP"

    # Default date fallback (no active_on_date -> uses observed_until 2026-12-15)
    slate_def = _call_jsonrpc(srv, "query_stats_and_games", {"mode": "daily_slate"})
    assert slate_def["date"] == "2026-12-15"
    assert len(slate_def["games"]) == 2

    # 2. mode="matches" with scope="upcoming" | "completed" | "all" + date_from/date_to
    m_up = _call_jsonrpc(srv, "query_stats_and_games", {"mode": "matches", "club": "深圳", "scope": "upcoming"})
    assert m_up["status"] == "FOUND"
    assert [m["game_id"] for m in m_up["matches"]] == ["GAME-290-07", "GAME-290-08"], "upcoming must be ascending by date"
    assert m_up["matches"][0]["round"] == 6
    assert m_up["matches"][0]["home_away"] == "AWAY"
    assert m_up["matches"][1]["home_away"] == "HOME"

    m_comp = _call_jsonrpc(srv, "query_stats_and_games", {"mode": "matches", "club": "深圳", "scope": "completed"})
    assert len(m_comp["matches"]) == 6
    assert m_comp["matches"][0]["game_id"] == "GAME-290-06", "completed must be descending by date"

    m_all = _call_jsonrpc(srv, "query_stats_and_games", {"mode": "matches", "club": "深圳", "scope": "all"})
    assert m_all["summary"] == {"total_games": 8, "completed_games": 6, "upcoming_games": 2}
    assert len(m_all["matches"]) == 8

    m_range = _call_jsonrpc(
        srv, "query_stats_and_games",
        {"mode": "matches", "club": "深圳", "scope": "all", "date_from": "2026-12-10", "date_to": "2026-12-15"},
    )
    assert all("2026-12-10" <= m["game_date"] <= "2026-12-15" for m in m_range["matches"])

    # 3. mode="team_leaders" with active_roster_only=True & dynamic min_games=3 (since SZ has 6 >= 5 final games)
    tl_pts = _call_jsonrpc(
        srv, "query_stats_and_games",
        {"mode": "team_leaders", "club": "深圳马可波罗", "season": SEASON_2627, "sort_by": "points"},
    )
    assert tl_pts["status"] == "FOUND"
    assert tl_pts["mode"] == "team_leaders"
    assert tl_pts["active_roster_only"] is True
    assert tl_pts["min_games"] == 3
    leaders = tl_pts["leaders"]
    leader_uids = [r["person_uid"] for r in leaders]
    assert "PERS-290000000007" not in leader_uids, "Historical departed player must be excluded when active_roster_only=True"
    assert "PERS-290000000004" not in leader_uids, "Player with 2 games must be filtered out by dynamic min_games=3"
    assert "PERS-290000000006" in leader_uids, "Active bridged foreign player must be included"
    assert leaders[0]["person_uid"] == "PERS-290000000001"  # 贺希宁 leads PPG
    assert leaders[0]["rank"] == 1
    assert leaders[0]["games_played"] == 6
    assert isinstance(leaders[0].get("atomic_fact_units"), list) and len(leaders[0]["atomic_fact_units"]) > 0
    # INV-17: no combine leakage in public tier
    tl_json = json.dumps(tl_pts, ensure_ascii=False)
    assert "wingspan_cm" not in tl_json and "203.5" not in tl_json

    # Explicit min_games=1 includes Sun Haoqin
    tl_m1 = _call_jsonrpc(
        srv, "query_stats_and_games",
        {"mode": "team_leaders", "club": "深圳", "season": SEASON_2627, "sort_by": "assists", "min_games": 1},
    )
    assert any(r["person_uid"] == "PERS-290000000004" for r in tl_m1["leaders"])
    assert tl_m1["leaders"][0]["person_uid"] == "PERS-290000000004"  # 孙浩钦 8 APG

    # Multi-metric sort_by support: minutes, tpm, ts_pct, efg_pct
    for sb in ("minutes", "rebounds", "tpm", "ts_pct", "efg_pct", "steals", "blocks"):
        res_sb = _call_jsonrpc(
            srv, "query_stats_and_games",
            {"mode": "team_leaders", "club": "深圳", "season": SEASON_2627, "sort_by": sb},
        )
        assert res_sb["status"] == "FOUND"
        assert res_sb["sort_by"] == sb
        assert len(res_sb["leaders"]) >= 1


# ---------------------------------------------------------------------------
# T290-03 (ENG-290-E2): Materialized Hot Views <50ms, Causal Bypass & 3-Way Parity
# ---------------------------------------------------------------------------
def test_req290_e2_materialized_views_hot_latency_causal_bypass_and_dirty_cache(tmp_path: Path) -> None:
    ev_sha = hashlib.sha256(b"req290-pipeline-evidence").hexdigest()
    seed_dir = tmp_path / "seed"
    _write_json(seed_dir / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(seed_dir / "person_registry.json", {"persons": []})
    _write_manifest(seed_dir)

    ds_base = _build_stage45_dataset()

    def _make_batch(bdir: Path, *, extra_pts_baji: int = 27) -> Path:
        _write_json(bdir / "organization_profiles.json", {"organizations": _all_21_orgs()})
        _write_json(bdir / "person_registry.json", {"persons": ds_base.persons})
        _write_jsonl(bdir / "master_rows.jsonl", ds_base.master_rows)
        _write_jsonl(bdir / "foreign_rows.jsonl", ds_base.foreign_rows)
        _write_jsonl(bdir / "match_results.jsonl", ds_base.match_results)
        gl_rows = copy.deepcopy(ds_base.game_logs)
        for gl in gl_rows:
            if gl["game_id"] == "GAME-290-06" and gl["person_uid"] == "PERS-290000000006":
                gl["points"] = extra_pts_baji
                gl["metrics"]["points"] = extra_pts_baji
        _write_jsonl(bdir / "game_logs.jsonl", gl_rows)
        _write_jsonl(bdir / "career_stats.jsonl", ds_base.season_stats)
        _write_jsonl(bdir / "club_season_standings.jsonl", ds_base.club_season_standings)
        _write_jsonl(bdir / "injury_availability_events.jsonl", ds_base.injury_availability_events)
        _write_jsonl(bdir / "physical_combine_metrics.jsonl", ds_base.physical_combine_metrics)
        _write_json(bdir / "domain_coverage.json", _domain_coverage_payload("2026-12-15T23:00:00Z"))
        _write_json(
            bdir / "operational_checkpoint.json",
            {"target_season": SEASON_2627, "observed_until": "2026-12-15"},
        )
        _write_manifest(bdir)
        return bdir

    b1 = _make_batch(tmp_path / "batch-290p1", extra_pts_baji=27)
    out1 = tmp_path / "out1"
    rec1 = instance_refresh.refresh_instance_shards(b1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    assert rec1["semantic_invariants_passed"] is True and rec1["semantic_invariant_violations"] == 0

    mat_path = out1 / "staging" / "materialized_analytics_v1.json"
    assert mat_path.is_file(), "refresh-instance-shards must emit materialized_analytics_v1.json"
    mat_doc = json.loads(mat_path.read_text(encoding="utf-8"))
    assert mat_doc.get("schema") == "cba-kb.materialized-analytics.v1"
    assert isinstance(mat_doc.get("fingerprint"), str) and len(mat_doc["fingerprint"]) == 64
    assert "team_profile" in mat_doc and "player_form" in mat_doc and "team_leaders" in mat_doc and "daily_slate" in mat_doc
    # INV-17: materialized_analytics_v1.json must contain zero combine metrics
    mat_txt = mat_path.read_text(encoding="utf-8")
    assert "wingspan_cm" not in mat_txt and "203.5" not in mat_txt

    # Load sharded dataset (with SQLite) & pure-memory dataset (without SQLite)
    ds_sql = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    assert getattr(ds_sql, "materialized_analytics", None) is not None
    srv_sql = TieredKnowledgeMCPServer(ds_sql)

    # Hot calls (no as_of) must complete in < 50ms
    for t_name, t_args in (
        ("get_team_profile", {"club": SZ_ORG, "season": SEASON_2627}),
        ("get_player_form", {"club": SZ_ORG, "season": SEASON_2627}),
        ("query_stats_and_games", {"mode": "team_leaders", "club": SZ_ORG, "season": SEASON_2627, "sort_by": "points"}),
        ("query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-15"}),
    ):
        t0 = time.perf_counter()
        res_hot = _call_jsonrpc(srv_sql, t_name, t_args)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 50.0, f"Materialized hot call {t_name} took {elapsed_ms:.1f}ms >= 50ms"
        assert res_hot is not None

    # Parity: materialized hit == live compute (when materialized_analytics is cleared)
    ds_live = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    ds_live.materialized_analytics = None
    srv_live = TieredKnowledgeMCPServer(ds_live)
    assert _call_jsonrpc(srv_sql, "get_team_profile", {"club": SZ_ORG, "season": SEASON_2627}) == _call_jsonrpc(
        srv_live, "get_team_profile", {"club": SZ_ORG, "season": SEASON_2627}
    )
    assert _call_jsonrpc(srv_sql, "get_player_form", {"club": SZ_ORG, "season": SEASON_2627}) == _call_jsonrpc(
        srv_live, "get_player_form", {"club": SZ_ORG, "season": SEASON_2627}
    )
    assert _call_jsonrpc(
        srv_sql, "query_stats_and_games", {"mode": "team_leaders", "club": SZ_ORG, "season": SEASON_2627, "sort_by": "points"}
    ) == _call_jsonrpc(
        srv_live, "query_stats_and_games", {"mode": "team_leaders", "club": SZ_ORG, "season": SEASON_2627, "sort_by": "points"}
    )
    assert _call_jsonrpc(
        srv_sql, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-15"}
    ) == _call_jsonrpc(
        srv_live, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-15"}
    )

    # Causal bypass: as_of="2026-12-07" must NOT return 6-game full-season materialized data
    tp_causal = _call_jsonrpc(srv_sql, "get_team_profile", {"club": SZ_ORG, "season": SEASON_2627, "as_of": "2026-12-07"})
    tp_full = _call_jsonrpc(srv_sql, "get_team_profile", {"club": SZ_ORG, "season": SEASON_2627})
    assert tp_causal["games_played"] == 3 and tp_full["games_played"] == 6

    # Pure-memory (no SQLite) parity
    (out1 / "runtime_index.sqlite3").unlink()
    ds_mem = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    srv_mem = TieredKnowledgeMCPServer(ds_mem)
    assert _call_jsonrpc(srv_sql, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-15"}) == _call_jsonrpc(
        srv_mem, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-15"}
    )
    assert _call_jsonrpc(
        srv_sql, "query_stats_and_games", {"mode": "team_leaders", "club": SZ_ORG, "season": SEASON_2627}
    ) == _call_jsonrpc(
        srv_mem, "query_stats_and_games", {"mode": "team_leaders", "club": SZ_ORG, "season": SEASON_2627}
    )
    assert _call_jsonrpc(
        srv_sql, "query_stats_and_games", {"mode": "matches", "club": SZ_ORG, "scope": "all"}
    ) == _call_jsonrpc(
        srv_mem, "query_stats_and_games", {"mode": "matches", "club": SZ_ORG, "scope": "all"}
    )

    # Pass 2: mutate Baji points 27 -> 33, dirty_cache fingerprint MUST change & materialized view updates
    b2 = _make_batch(tmp_path / "batch-290p2", extra_pts_baji=33)
    out2 = tmp_path / "out2"
    rec2 = instance_refresh.refresh_instance_shards(
        b2, out2, history_dirs=[seed_dir], previous_output_dir=out1, reject_synthetic_stubs=False,
    )
    assert rec2["semantic_invariants_passed"] is True
    mat2 = json.loads((out2 / "staging" / "materialized_analytics_v1.json").read_text(encoding="utf-8"))
    assert mat2["fingerprint"] != mat_doc["fingerprint"], "Materialized fingerprint must invalidate on game_logs change"


# ---------------------------------------------------------------------------
# T290-04 (ENG-290-E3): oreb/dreb Team Totals, Pregame Baseline AFUs & Milestone
# ---------------------------------------------------------------------------
def test_req290_e3_team_rebound_splits_pregame_baseline_afus_and_exact_milestone() -> None:
    # 1. With oreb/dreb & full integer season_totals
    ds = _build_stage45_dataset(include_oreb_dreb=True, full_season_totals=True)
    srv = TieredKnowledgeMCPServer(ds)
    dos = _call_jsonrpc(srv, "get_game_dossier", {"game_id": "GAME-290-06"})

    tt_h = dos["team_totals"]["home"]
    tt_a = dos["team_totals"]["away"]
    assert isinstance(tt_h.get("oreb"), int) and tt_h["oreb"] > 0
    assert isinstance(tt_h.get("dreb"), int) and tt_h["dreb"] > 0
    assert tt_h["oreb"] + tt_h["dreb"] == tt_h["reb"]
    assert isinstance(tt_a.get("oreb"), int) and isinstance(tt_a.get("dreb"), int)
    assert tt_a["oreb"] + tt_a["dreb"] == tt_a["reb"]

    afus = dos["atomic_fact_units"]
    pair_afus = [u for u in afus if u.get("metric_family") == "team_stat_pair"]
    assert pair_afus, "Must emit team_stat_pair AFUs for oreb/dreb when present"

    # PLAYER_SEASON_HIGH for Baji (27 pts vs prior avg 6.8, prior high 15) must emit structured pregame AFUs
    sh_sigs = [s for s in dos["news_value_signals"] if s.get("code") == "PLAYER_SEASON_HIGH" and "PERS-290000000006" in s.get("entity_ids", [])]
    assert sh_sigs, "Baji 27 pts must trigger PLAYER_SEASON_HIGH"
    baji_afus = [u for u in afus if u.get("entity_id") == "PERS-290000000006"]
    baji_fams = {u.get("metric_family") for u in baji_afus}
    assert "pregame_season_avg_pts" in baji_fams, "Must mint pregame_season_avg_pts AFU for PLAYER_SEASON_HIGH"
    assert "prior_season_high_pts" in baji_fams, "Must mint prior_season_high_pts AFU for PLAYER_SEASON_HIGH"
    avg_u = next(u for u in baji_afus if u["metric_family"] == "pregame_season_avg_pts")
    high_u = next(u for u in baji_afus if u["metric_family"] == "prior_season_high_pts")
    assert 6.8 in avg_u["numbers"]
    assert 15 in high_u["numbers"]

    # EXACT_CAREER_MILESTONE activates for He Xining (4870 + 117 = 4987 -> +22 = 5009 crossing 5000)
    ms_sigs = [s for s in dos["news_value_signals"] if s.get("code") == "EXACT_CAREER_MILESTONE"]
    assert ms_sigs and ms_sigs[0]["details"]["threshold"] == 5000

    # 2. Unknown != 0: when oreb/dreb absent -> None (never 0); when any prior season_totals is None -> no EXACT_CAREER_MILESTONE
    ds_miss = _build_stage45_dataset(include_oreb_dreb=False, full_season_totals=False)
    srv_miss = TieredKnowledgeMCPServer(ds_miss)
    dos_miss = _call_jsonrpc(srv_miss, "get_game_dossier", {"game_id": "GAME-290-06"})
    assert dos_miss["team_totals"]["home"]["oreb"] is None
    assert dos_miss["team_totals"]["home"]["dreb"] is None
    assert dos_miss["team_totals"]["away"]["oreb"] is None
    assert dos_miss["team_totals"]["away"]["dreb"] is None
    assert not any(s.get("code") == "EXACT_CAREER_MILESTONE" for s in dos_miss["news_value_signals"])


# ---------------------------------------------------------------------------
# T290-05 (ENG-290-E4): Substage Timings, SQLite DELETE Batch Build & Contract v3.5.0
# ---------------------------------------------------------------------------
def test_req290_e4_substage_timings_sqlite_delete_and_contract_v3_5(tmp_path: Path) -> None:
    # 1. Byte-exact Wire Contract v3.5.0
    c35_path = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_5.json"
    assert c35_path.is_file(), "docs/contracts/cross_repo_contract_v3_5.json is missing"
    raw_bytes = c35_path.read_bytes()
    assert len(raw_bytes) == EXPECTED_CONTRACT_V3_5_BYTES, f"Expected 2560 bytes, got {len(raw_bytes)}"
    assert hashlib.sha256(raw_bytes).hexdigest() == EXPECTED_CONTRACT_V3_5_SHA256

    c35 = json.loads(raw_bytes.decode("utf-8"))
    assert hasattr(rulesets_and_slo, "validate_cross_repo_contract_v3_5")
    assert rulesets_and_slo.validate_cross_repo_contract_v3_5(c35) == []

    # Negative validation checks
    for mut_fn in (
        lambda d: d.update({"contract_version": "3.4.0"}),
        lambda d: d["min_versions"].update({"cba-kb-engine": "2.8.2"}),
        lambda d: d["engine_mcp_contract_v3_5"].update({"mcp_tools_count": 16}),
        lambda d: d["engine_mcp_contract_v3_5"].update({"team_leaders_active_roster_only_default": False}),
        lambda d: d["engine_mcp_contract_v3_5"].update({"sqlite_and_invariants_substage_timings": ["shards_pack_ms"]}),
        lambda d: d["agent_mcp_contract_v1_3"].update({"agent_mcp_tools_count": 6}),
    ):
        bad = copy.deepcopy(c35)
        mut_fn(bad)
        assert rulesets_and_slo.validate_cross_repo_contract_v3_5(bad), f"Validator failed to reject: {bad}"

    # Frozen 0-byte locks on v3..v3_4 contracts
    for rel_path, expected_sha in FROZEN_CONTRACT_LOCKS.items():
        fp = REPO_ROOT / rel_path
        assert fp.is_file()
        assert hashlib.sha256(fp.read_bytes()).hexdigest() == expected_sha

    # 2. Substage timings & SQLite DELETE mode with 0 sidecars and 0 .sqlite3 in tarballs
    seed_dir = tmp_path / "seed"
    _write_json(seed_dir / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(seed_dir / "person_registry.json", {"persons": []})
    _write_manifest(seed_dir)

    ds_base = _build_stage45_dataset()
    b1 = tmp_path / "batch-290e4"
    _write_json(b1 / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(b1 / "person_registry.json", {"persons": ds_base.persons})
    _write_jsonl(b1 / "master_rows.jsonl", ds_base.master_rows)
    _write_jsonl(b1 / "foreign_rows.jsonl", ds_base.foreign_rows)
    _write_jsonl(b1 / "match_results.jsonl", ds_base.match_results)
    _write_jsonl(b1 / "game_logs.jsonl", ds_base.game_logs)
    _write_jsonl(b1 / "career_stats.jsonl", ds_base.season_stats)
    _write_jsonl(b1 / "club_season_standings.jsonl", ds_base.club_season_standings)
    _write_jsonl(b1 / "injury_availability_events.jsonl", ds_base.injury_availability_events)
    _write_json(b1 / "domain_coverage.json", _domain_coverage_payload("2026-12-15T23:00:00Z"))
    _write_json(b1 / "operational_checkpoint.json", {"target_season": SEASON_2627, "observed_until": "2026-12-15"})
    _write_manifest(b1)

    out1 = tmp_path / "out_e4"
    rec = instance_refresh.refresh_instance_shards(b1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    assert rec["semantic_invariants_passed"] is True and rec["semantic_invariant_violations"] == 0

    timings = rec["stage_timings_ms"]
    for k in ("shards_pack_ms", "sqlite_build_ms", "invariants_ms", "shards_sqlite_and_invariants_ms", "total_ms"):
        assert isinstance(timings.get(k), int) and timings[k] >= 0, f"Missing/invalid substage timing {k}: {timings}"

    # SQLite journal_mode=DELETE, 0 sidecars, 0 .sqlite3 in tarballs
    sq_path = out1 / "runtime_index.sqlite3"
    assert sq_path.is_file()
    assert not list(out1.rglob("*-wal")) and not list(out1.rglob("*-shm")) and not list(out1.rglob("*-journal"))
    conn = sqlite3.connect(f"file:{sq_path}?mode=ro", uri=True)
    try:
        jm = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(jm).lower() == "delete"
    finally:
        conn.close()
    for tgz in out1.rglob("*.tar.gz"):
        with tarfile.open(tgz, "r:gz") as tf:
            for m in tf.getmembers():
                assert not m.name.endswith((".sqlite3", "-wal", "-shm"))
