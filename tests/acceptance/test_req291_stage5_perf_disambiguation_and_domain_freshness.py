"""REQ-291 (v2.9.1 · Phase 3 Stage 5 · Wire Contract v3.6.0) Stage A frozen acceptance tests.

Covers all REQ-291 functional specs (ENG-291-E1 .. ENG-291-E4) using 100% synthetic clean-room fixtures:
- T291-01 (Architecture, Hard Locks & Wire Contract v3.6.0): 15-tool hard lock, 100% stdlib dependencies = [],
  monotonic version >= (2, 9, 1) with pyproject == __version__, KnowledgeDataset identity, strict module line
  ceilings (<=250 / <=1,500 / <=1,200), T2 filename ban, byte-exact cross_repo_contract_v3_6.json (3,071B,
  SHA-256 7a9c92de...), validate_cross_repo_contract_v3_6 positive/negative checks, and 0-byte locks on v3..v3_5.
- T291-02 (ENG-291-E1 Refresh Speedup, Explicit Active-Season Materialized Hit <50ms & Dirty Cache):
  explicit season="2026-2027" hits materialized_analytics <50ms with field-for-field parity on daily_slate,
  team_leaders, get_team_profile, and get_player_form; as_of/as_of_game still bypasses causally; localized Pass 2
  reuses unaffected clubs' materialized entries; DELETE-mode zero-sidecar SQLite & substage timings persisted.
- T291-03 (ENG-291-E2 resolve_entity 4-Tier Parameter Governance & 100% Active-Roster Recall):
  Tier 1 alias keys (name/person_name/player_name/club_name/team_name) + conflict check; Tier 2 preserved
  disambiguation (club/team/organization_id/season) with homonym disambiguation (张昊/李文豪) and strict
  DISAMBIGUATION_MISMATCH on conflict (邹雨宸 + club="广东") without silent drop; Tier 3 unknown keys returning
  STRUCTURED_UNSUPPORTED_PARAMETER_ERROR; Tier 4 phonetic/edit-distance-1 fallback (邹雨辰->邹雨宸) + 100%
  active-roster recall including 0-game injured veterans.
- T291-04 (ENG-291-E3 Per-Game Quarantine quarantined_games & Conservation Invariants):
  whole-game quarantine for sidecar quarantined_games.jsonl and unanchored-player boxscore games, preserving
  INV-01..18 == 0 without splitting player rows vs team score or blocking normal games; exposed in kb_status,
  daily_slate, and runtime_index.sqlite3.
- T291-05 (ENG-291-E4 8-Domain domain_freshness & has_partial_domain_degradation Tri-Surface Parity):
  exact 8-domain domain_freshness + has_partial_domain_degradation across HTTP /healthz, MCP kb_status,
  runtime_index.sqlite3, and pure in-memory KnowledgeDataset; forbids false global healthy on partial 5xx;
  v3.5 backward-compatible default synthesis.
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
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import TIERED_TOOL_DEFINITIONS, KnowledgeDataset

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
QD_ORG = "ORG-CBA-QINGDAO"
BK_ORG = "ORG-CBA-BEIKONG"
LN_ORG = "ORG-CBA-LIAONING"

SEASON_2627 = "2026-2027"
SEASON_2526 = "2025-2026"

PUBLIC_AUTH = AuthContext("public", "test-req291-pub", "test:public", True)
SCOUT_AUTH = AuthContext("club_scout", "test-req291-scout", "test:scout", True)

_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

EXPECTED_CONTRACT_V3_6_BYTES = 3071
EXPECTED_CONTRACT_V3_6_SHA256 = "7a9c92de2a8b8447268e3e85656bfe1e3cf540a65c9545355cd9f17774d20401"

REQUIRED_8_DOMAINS = (
    "match_results",
    "game_logs",
    "domestic_registration",
    "foreign_registration",
    "official_announcements",
    "content_envelopes",
    "career_stats",
    "injury_availability_events",
)

REQUIRED_DOMAIN_ENTRY_KEYS = (
    "status",
    "observed_until",
    "last_succeeded_batch_id",
    "source_provider",
    "degraded_reason",
)

FROZEN_CONTRACT_LOCKS: Dict[str, str] = {
    "docs/contracts/cross_repo_contract_v3.json": "43d0697ea682ddab70cc6c8495a0422e942b3198faaed00cf5c9c16176e1a935",
    "docs/contracts/cross_repo_contract_v3_1.json": "0e82523046d7e17cea83be9ecf94b5e02c9b83a2409605f7c68bbc407ba22fdb",
    "docs/contracts/cross_repo_contract_v3_2.json": "a93295c9ac041cdc047fd69659b1c7b8e20d8f9601ed35897b59ae8f494285d6",
    "docs/contracts/cross_repo_contract_v3_3.json": "f564db00bd22c894dace5ceaed9285585ed59d8f2796b5d15dc10c8a037506f9",
    "docs/contracts/cross_repo_contract_v3_4.json": "abee2ec6c29e10c8416a25991f3fc99d1d95dcf4c9149efd51695ef2e24c6f54",
    "docs/contracts/cross_repo_contract_v3_5.json": "98c394d3c8dd1612406c2944dd3cf2f82d03001c36a7e34fc26a6efc6f8d9733",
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
        "domains": {"injury_availability_events": {"record_count": 2, "status": "SUCCEEDED"}},
    }


def _make_domain_freshness(
    *,
    observed_until: str = "2026-12-18",
    batch_id: str = "batch-291a0001",
    degraded_domains: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    provider_map = {
        "match_results": "cbaleague_official",
        "game_logs": "cbaleague_official",
        "domestic_registration": "cbaleague_official",
        "foreign_registration": "cbaleague_official",
        "official_announcements": "cbaleague_official",
        "content_envelopes": "tier_ab_media",
        "career_stats": "sina_cba_db",
        "injury_availability_events": "mixed_verified",
    }
    out: Dict[str, Dict[str, Any]] = {}
    for dom in REQUIRED_8_DOMAINS:
        entry: Dict[str, Any] = {
            "status": "HEALTHY",
            "observed_until": observed_until,
            "last_succeeded_batch_id": batch_id,
            "source_provider": provider_map[dom],
            "degraded_reason": None,
        }
        if degraded_domains and dom in degraded_domains:
            entry.update(degraded_domains[dom])
        out[dom] = entry
    return out


def _call_jsonrpc_raw(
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
    sc = res.get("structuredContent")
    if isinstance(sc, dict):
        return sc
    return json.loads(res["content"][0]["text"])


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


def _build_stage5_entities() -> Dict[str, Any]:
    """Synthetic multi-club roster covering homonyms (张昊/李文豪) and 0-game injured veteran (邹雨宸)."""
    orgs = _all_21_orgs()
    persons: List[Dict[str, Any]] = [
        # Beijing Beikong: 0-game injured veteran 邹雨宸
        {
            "person_uid": "PERS-291000000001", "canonical_name": "邹雨宸",
            "primary_organization_id": BK_ORG, "organization_id": BK_ORG, "current_club": "北京北控",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": BK_ORG, "organization_name": "北京北控", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
                {"organization_id": BK_ORG, "organization_name": "北京北控", "season": SEASON_2526, "role": "PLAYER", "status": "ACTIVE"},
            ],
        },
        # Homonym pair 1: 张昊 (青岛 vs 广东)
        {
            "person_uid": "PERS-291000000002", "canonical_name": "张昊",
            "primary_organization_id": QD_ORG, "organization_id": QD_ORG, "current_club": "青岛国信海天",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": QD_ORG, "organization_name": "青岛国信海天", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
            ],
        },
        {
            "person_uid": "PERS-291000000003", "canonical_name": "张昊",
            "primary_organization_id": GD_ORG, "organization_id": GD_ORG, "current_club": "广东宏远",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": GD_ORG, "organization_name": "广东宏远", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
            ],
        },
        # Homonym pair 2: 李文豪 (深圳 vs 辽宁)
        {
            "person_uid": "PERS-291000000004", "canonical_name": "李文豪",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": SZ_ORG, "organization_name": "深圳新世纪", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
            ],
        },
        {
            "person_uid": "PERS-291000000005", "canonical_name": "李文豪",
            "primary_organization_id": LN_ORG, "organization_id": LN_ORG, "current_club": "辽宁沈阳三生",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": LN_ORG, "organization_name": "辽宁沈阳三生", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
            ],
        },
        # Active Shenzhen & Guangdong players with game logs
        {
            "person_uid": "PERS-291000000006", "canonical_name": "贺希宁",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": SZ_ORG, "organization_name": "深圳新世纪", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
            ],
        },
        {
            "person_uid": "PERS-291000000007", "canonical_name": "胡明轩",
            "primary_organization_id": GD_ORG, "organization_id": GD_ORG, "current_club": "广东宏远",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": GD_ORG, "organization_name": "广东宏远", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
            ],
        },
        # Edit-distance-1 target at Shenzhen: 王浩然 vs 王浩宇 (for tie test at Guangdong: 徐杰/徐昕)
        {
            "person_uid": "PERS-291000000008", "canonical_name": "王浩然",
            "primary_organization_id": SZ_ORG, "organization_id": SZ_ORG, "current_club": "深圳新世纪",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": SZ_ORG, "organization_name": "深圳新世纪", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
            ],
        },
        {
            "person_uid": "PERS-291000000009", "canonical_name": "徐杰",
            "primary_organization_id": GD_ORG, "organization_id": GD_ORG, "current_club": "广东宏远",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": GD_ORG, "organization_name": "广东宏远", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
            ],
        },
        {
            "person_uid": "PERS-291000000010", "canonical_name": "徐昕",
            "primary_organization_id": GD_ORG, "organization_id": GD_ORG, "current_club": "广东宏远",
            "primary_role": "PLAYER", "roles": ["PLAYER"],
            "role_tenures": [
                {"organization_id": GD_ORG, "organization_name": "广东宏远", "season": SEASON_2627, "role": "PLAYER", "status": "ACTIVE"},
            ],
        },
    ]

    roster_ledger = [
        {
            "record_id": f"rl-291-{idx:02d}",
            "person_uid": p["person_uid"],
            "player_name": p["canonical_name"],
            "organization_id": p["primary_organization_id"],
            "club": p["current_club"],
            "season": SEASON_2627,
            "role": "PLAYER",
            "status": "ACTIVE",
            "registration_type": "DOMESTIC",
        }
        for idx, p in enumerate(persons, start=1)
    ]

    master_rows = [
        {
            "record_id": f"m-291-{idx:02d}",
            "person_uid": p["person_uid"],
            "player": p["canonical_name"],
            "organization_id": p["primary_organization_id"],
            "club_official": p["current_club"],
            "season": SEASON_2627,
            "status": "ACTIVE",
            "identity_track": "VERIFIED",
        }
        for idx, p in enumerate(persons, start=1)
    ]

    match_results = [
        {
            "game_id": "G-291-OK-01",
            "season": SEASON_2627,
            "game_date": "2026-12-16",
            "round": 1,
            "match_type": "REGULAR",
            "status": "FINAL",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team": "深圳马可波罗",
            "away_team": "广东东阳光",
            "home_score": 45,
            "away_score": 40,
            "quarter_scores": [[12, 10], [11, 10], [11, 10], [11, 10]],
            "visibility": "public_safe",
        },
        {
            "game_id": "G-291-OK-02",
            "season": SEASON_2627,
            "game_date": "2026-12-18",
            "round": 2,
            "match_type": "REGULAR",
            "status": "FINAL",
            "home_org_id": GD_ORG,
            "away_org_id": SZ_ORG,
            "home_score": 50,
            "away_score": 44,
            "quarter_scores": [[13, 11], [12, 11], [13, 11], [12, 11]],
            "visibility": "public_safe",
        },
        {
            "game_id": "G-291-UPCOMING-03",
            "season": SEASON_2627,
            "game_date": "2026-12-18",
            "round": 2,
            "match_type": "REGULAR",
            "status": "SCHEDULED",
            "home_org_id": BK_ORG,
            "away_org_id": QD_ORG,
            "home_team": "北京控股",
            "away_team": "青岛国信制药",
            "home_score": None,
            "away_score": None,
            "visibility": "public_safe",
        },
    ]

    game_logs = [
        # G-291-OK-01 (SZ 45 : GD 40)
        {
            "game_id": "G-291-OK-01", "season": SEASON_2627, "game_date": "2026-12-16",
            "person_uid": "PERS-291000000006", "player_name": "贺希宁",
            "team_id": SZ_ORG, "organization_id": SZ_ORG, "opponent": GD_ORG,
            "minutes_played": 34.0, "points": 25, "rebounds": 6, "assists": 5, "steals": 2, "blocks": 0,
            "field_goals_made": 9, "field_goals_attempted": 16, "three_point_made": 3, "three_point_attempted": 7,
            "free_throws_made": 4, "free_throws_attempted": 4, "visibility": "public_safe",
        },
        {
            "game_id": "G-291-OK-01", "season": SEASON_2627, "game_date": "2026-12-16",
            "person_uid": "PERS-291000000008", "player_name": "王浩然",
            "team_id": SZ_ORG, "organization_id": SZ_ORG, "opponent": GD_ORG,
            "minutes_played": 30.0, "points": 20, "rebounds": 8, "assists": 2, "steals": 1, "blocks": 1,
            "field_goals_made": 8, "field_goals_attempted": 14, "three_point_made": 2, "three_point_attempted": 4,
            "free_throws_made": 2, "free_throws_attempted": 2, "visibility": "public_safe",
        },
        {
            "game_id": "G-291-OK-01", "season": SEASON_2627, "game_date": "2026-12-16",
            "person_uid": "PERS-291000000007", "player_name": "胡明轩",
            "team_id": GD_ORG, "organization_id": GD_ORG, "opponent": SZ_ORG,
            "minutes_played": 35.0, "points": 22, "rebounds": 4, "assists": 6, "steals": 1, "blocks": 0,
            "field_goals_made": 8, "field_goals_attempted": 15, "three_point_made": 4, "three_point_attempted": 8,
            "free_throws_made": 2, "free_throws_attempted": 2, "visibility": "public_safe",
        },
        {
            "game_id": "G-291-OK-01", "season": SEASON_2627, "game_date": "2026-12-16",
            "person_uid": "PERS-291000000009", "player_name": "徐杰",
            "team_id": GD_ORG, "organization_id": GD_ORG, "opponent": SZ_ORG,
            "minutes_played": 32.0, "points": 18, "rebounds": 3, "assists": 8, "steals": 2, "blocks": 0,
            "field_goals_made": 7, "field_goals_attempted": 13, "three_point_made": 2, "three_point_attempted": 5,
            "free_throws_made": 2, "free_throws_attempted": 2, "visibility": "public_safe",
        },
        # G-291-OK-02 (GD 50 : SZ 44)
        {
            "game_id": "G-291-OK-02", "season": SEASON_2627, "game_date": "2026-12-18",
            "person_uid": "PERS-291000000006", "player_name": "贺希宁",
            "team_id": SZ_ORG, "organization_id": SZ_ORG, "opponent": GD_ORG,
            "minutes_played": 36.0, "points": 24, "rebounds": 5, "assists": 4, "steals": 1, "blocks": 0,
            "field_goals_made": 9, "field_goals_attempted": 17, "three_point_made": 3, "three_point_attempted": 8,
            "free_throws_made": 3, "free_throws_attempted": 4, "visibility": "public_safe",
        },
        {
            "game_id": "G-291-OK-02", "season": SEASON_2627, "game_date": "2026-12-18",
            "person_uid": "PERS-291000000008", "player_name": "王浩然",
            "team_id": SZ_ORG, "organization_id": SZ_ORG, "opponent": GD_ORG,
            "minutes_played": 31.0, "points": 20, "rebounds": 7, "assists": 3, "steals": 1, "blocks": 1,
            "field_goals_made": 8, "field_goals_attempted": 13, "three_point_made": 2, "three_point_attempted": 4,
            "free_throws_made": 2, "free_throws_attempted": 2, "visibility": "public_safe",
        },
        {
            "game_id": "G-291-OK-02", "season": SEASON_2627, "game_date": "2026-12-18",
            "person_uid": "PERS-291000000007", "player_name": "胡明轩",
            "team_id": GD_ORG, "organization_id": GD_ORG, "opponent": SZ_ORG,
            "minutes_played": 36.0, "points": 28, "rebounds": 5, "assists": 5, "steals": 2, "blocks": 0,
            "field_goals_made": 10, "field_goals_attempted": 18, "three_point_made": 4, "three_point_attempted": 9,
            "free_throws_made": 4, "free_throws_attempted": 4, "visibility": "public_safe",
        },
        {
            "game_id": "G-291-OK-02", "season": SEASON_2627, "game_date": "2026-12-18",
            "person_uid": "PERS-291000000009", "player_name": "徐杰",
            "team_id": GD_ORG, "organization_id": GD_ORG, "opponent": SZ_ORG,
            "minutes_played": 33.0, "points": 22, "rebounds": 4, "assists": 7, "steals": 1, "blocks": 0,
            "field_goals_made": 8, "field_goals_attempted": 14, "three_point_made": 3, "three_point_attempted": 6,
            "free_throws_made": 3, "free_throws_attempted": 3, "visibility": "public_safe",
        },
    ]

    season_stats = [
        {
            "person_uid": "PERS-291000000006", "player_name": "贺希宁",
            "organization_id": SZ_ORG, "season": SEASON_2627, "competition_phase": "REGULAR",
            "games_played": 2, "minutes_per_game": 35.0, "points_per_game": 24.5,
            "rebounds_per_game": 5.5, "assists_per_game": 4.5, "visibility": "public_safe",
        },
        {
            "person_uid": "PERS-291000000008", "player_name": "王浩然",
            "organization_id": SZ_ORG, "season": SEASON_2627, "competition_phase": "REGULAR",
            "games_played": 2, "minutes_per_game": 30.5, "points_per_game": 20.0,
            "rebounds_per_game": 7.5, "assists_per_game": 2.5, "visibility": "public_safe",
        },
        {
            "person_uid": "PERS-291000000007", "player_name": "胡明轩",
            "organization_id": GD_ORG, "season": SEASON_2627, "competition_phase": "REGULAR",
            "games_played": 2, "minutes_per_game": 35.5, "points_per_game": 25.0,
            "rebounds_per_game": 4.5, "assists_per_game": 5.5, "visibility": "public_safe",
        },
        {
            "person_uid": "PERS-291000000009", "player_name": "徐杰",
            "organization_id": GD_ORG, "season": SEASON_2627, "competition_phase": "REGULAR",
            "games_played": 2, "minutes_per_game": 32.5, "points_per_game": 20.0,
            "rebounds_per_game": 3.5, "assists_per_game": 7.5, "visibility": "public_safe",
        },
    ]

    standings = [
        {
            "organization_id": SZ_ORG, "season": SEASON_2627, "wins": 1, "losses": 1, "rank": 2,
            "season_team_name": "深圳马可波罗", "canonical_club_name": "深圳新世纪",
            "visibility": "public_safe",
        },
        {
            "organization_id": GD_ORG, "season": SEASON_2627, "wins": 1, "losses": 1, "rank": 1,
            "season_team_name": "广东东阳光", "canonical_club_name": "广东宏远",
            "visibility": "public_safe",
        },
    ]

    return {
        "orgs": orgs,
        "persons": persons,
        "roster_ledger": roster_ledger,
        "master_rows": master_rows,
        "match_results": match_results,
        "game_logs": game_logs,
        "season_stats": season_stats,
        "standings": standings,
    }


def _write_synthetic_snapshot(
    batch_dir: Path,
    *,
    observed_until: str = "2026-12-18",
    source_health: Optional[Dict[str, Any]] = None,
    include_quarantined_games: bool = False,
    extra_match_results: Optional[List[Dict[str, Any]]] = None,
    extra_game_logs: Optional[List[Dict[str, Any]]] = None,
) -> Path:
    batch_dir.mkdir(parents=True, exist_ok=True)
    data = _build_stage5_entities()
    ts = f"{observed_until}T22:00:00Z"

    matches = list(data["match_results"])
    glogs = list(data["game_logs"])
    if extra_match_results:
        matches.extend(extra_match_results)
    if extra_game_logs:
        glogs.extend(extra_game_logs)

    _write_json(batch_dir / "organization_profiles.json", {"organizations": data["orgs"]})
    _write_json(
        batch_dir / "person_registry.json",
        {"schema": "cba-kb.person-registry.v1", "persons": data["persons"]},
    )
    _write_json(
        batch_dir / "person_bio_profiles.json",
        {"schema": "cba-kb.person-bio-profiles.v1", "profiles": []},
    )
    _write_jsonl(batch_dir / "club_season_roster_ledger.jsonl", data["roster_ledger"])
    _write_jsonl(batch_dir / "master_rows.jsonl", data["master_rows"])
    _write_jsonl(batch_dir / "foreign_rows.jsonl", [])
    _write_jsonl(batch_dir / "match_results.jsonl", matches)
    _write_jsonl(batch_dir / "game_logs.jsonl", glogs)
    _write_jsonl(batch_dir / "season_stats.jsonl", data["season_stats"])
    _write_jsonl(batch_dir / "club_season_standings.jsonl", data["standings"])
    _write_jsonl(batch_dir / "injury_availability_events.jsonl", [])
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload(ts))
    _write_json(
        batch_dir / "operational_checkpoint.json",
        {
            "target_season": SEASON_2627,
            "observed_until": observed_until,
            "data_as_of_date": observed_until,
            "collector_version": "1.3.2",
        },
    )
    _write_json(
        batch_dir / "coverage_ledger.json",
        {"observed_until": observed_until, "coverage_status": "OBSERVED_UNTIL_HORIZON"},
    )

    if source_health is not None:
        _write_json(batch_dir / "source_health.json", source_health)

    if include_quarantined_games:
        # 1) Upstream sidecar quarantined_games.jsonl entry + its leaked match/game_log rows
        _write_jsonl(
            batch_dir / "quarantined_games.jsonl",
            [
                {
                    "game_id": "G-291-QUAR-SIDECAR",
                    "season": SEASON_2627,
                    "game_date": observed_until,
                    "home_org_id": QD_ORG,
                    "away_org_id": LN_ORG,
                    "home_team": "青岛国信制药",
                    "away_team": "辽宁本钢",
                    "quarantine_reason": "UNANCHORED_PLAYER_IN_BOXSCORE",
                    "source_provider": "cbaleague_official",
                }
            ],
        )
        matches.append(
            {
                "game_id": "G-291-QUAR-SIDECAR",
                "season": SEASON_2627,
                "game_date": observed_until,
                "round": 2,
                "match_type": "REGULAR",
                "status": "FINAL",
                "home_org_id": QD_ORG,
                "away_org_id": LN_ORG,
                "home_team": "青岛国信制药",
                "away_team": "辽宁本钢",
                "home_score": 88,
                "away_score": 82,
                "visibility": "public_safe",
            }
        )
        # 2) Inline unanchored player boxscore game (missing person_uid + unanchored=True)
        matches.append(
            {
                "game_id": "G-291-QUAR-UNANCHORED",
                "season": SEASON_2627,
                "game_date": observed_until,
                "round": 2,
                "match_type": "REGULAR",
                "status": "FINAL",
                "home_org_id": BK_ORG,
                "away_org_id": LN_ORG,
                "home_team": "北京控股",
                "away_team": "辽宁本钢",
                "home_score": 91,
                "away_score": 85,
                "visibility": "public_safe",
            }
        )
        glogs.extend(
            [
                {
                    "game_id": "G-291-QUAR-UNANCHORED",
                    "season": SEASON_2627,
                    "game_date": observed_until,
                    "person_uid": "PERS-291000000005",
                    "player_name": "李文豪",
                    "team_id": LN_ORG,
                    "organization_id": LN_ORG,
                    "opponent": BK_ORG,
                    "minutes_played": 28.0,
                    "points": 16,
                    "rebounds": 4,
                    "assists": 3,
                    "visibility": "public_safe",
                },
                {
                    "game_id": "G-291-QUAR-UNANCHORED",
                    "season": SEASON_2627,
                    "game_date": observed_until,
                    "person_uid": "",
                    "player_name": "未锚定新秀甲",
                    "unanchored": True,
                    "team_id": BK_ORG,
                    "organization_id": BK_ORG,
                    "opponent": LN_ORG,
                    "minutes_played": 20.0,
                    "points": 12,
                    "rebounds": 2,
                    "assists": 1,
                    "visibility": "public_safe",
                },
            ]
        )
        _write_jsonl(batch_dir / "match_results.jsonl", matches)
        _write_jsonl(batch_dir / "game_logs.jsonl", glogs)

    _write_manifest(batch_dir)
    return batch_dir


def _build_in_memory_dataset(*, source_health: Optional[Dict[str, Any]] = None) -> KnowledgeDataset:
    data = _build_stage5_entities()
    kwargs: Dict[str, Any] = {
        "persons": data["persons"],
        "bio_profiles": {},
        "organizations": data["orgs"],
        "master_rows": data["master_rows"],
        "foreign_rows": [],
        "season_stats": data["season_stats"],
        "game_logs": data["game_logs"],
        "match_results": data["match_results"],
        "club_season_standings": data["standings"],
        "stories": [],
        "roster_ledger": data["roster_ledger"],
        "registration_time_slices": [],
        "coach_role_facets": {},
        "overseas_tenures": [],
        "youth_tenures": [],
        "coverage_ledger": {"observed_until": "2026-12-18", "coverage_status": "OBSERVED_UNTIL_HORIZON"},
        "operational_checkpoint": {
            "target_season": SEASON_2627,
            "observed_until": "2026-12-18",
            "data_as_of_date": "2026-12-18",
            "collector_version": "1.3.2",
        },
        "shenzhen_pilot_context": {},
    }
    if source_health is not None:
        kwargs["source_health"] = source_health
    return KnowledgeDataset(**kwargs)


# ==============================================================================
# T291-01: Architecture, Hard Locks, Monotonic Version & Wire Contract v3.6.0
# ==============================================================================
def test_t291_01_architecture_locks_and_contract_v3_6() -> None:
    # 1. Monotonic version >= (2, 9, 1) & 3-part semver & pyproject == __version__
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = str(pyproject["project"]["version"]).strip()
    pkg_ver = str(cba_kb.__version__).strip()
    assert proj_ver == pkg_ver, f"pyproject.toml ({proj_ver}) != __version__ ({pkg_ver})"
    parts = tuple(int(x) for x in pkg_ver.split("."))
    assert len(parts) == 3, f"Expected 3-part integer semver, got {pkg_ver!r}"
    assert parts >= (2, 9, 1), f"Version must be >= (2, 9, 1), got {parts}"

    # 2. 100% stdlib dependencies = [] & 15-tool hard lock & KnowledgeDataset identity
    assert pyproject["project"].get("dependencies", []) == []
    assert len(TIERED_TOOL_DEFINITIONS) == 15
    assert mcp_tools.KnowledgeDataset is dataset_mod.KnowledgeDataset

    # 3. Module line ceilings
    assert len((SRC_PKG / "instance_refresh.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "mcp_tools.py").read_text(encoding="utf-8").splitlines()) <= 250
    for pyf in (SRC_PKG / "refresh_stages").glob("*.py"):
        assert len(pyf.read_text(encoding="utf-8").splitlines()) <= 1500, f"{pyf.name} exceeded 1500 lines"
    for pyf in (SRC_PKG / "mcp_domains").glob("*.py"):
        assert len(pyf.read_text(encoding="utf-8").splitlines()) <= 1200, f"{pyf.name} exceeded 1200 lines"

    # 4. Byte-exact Wire Contract v3.6.0 & SHA-256 lock
    c36_path = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_6.json"
    assert c36_path.is_file(), "docs/contracts/cross_repo_contract_v3_6.json missing"
    raw_c36 = c36_path.read_bytes()
    assert len(raw_c36) == EXPECTED_CONTRACT_V3_6_BYTES, f"Expected {EXPECTED_CONTRACT_V3_6_BYTES}B, got {len(raw_c36)}B"
    actual_sha = hashlib.sha256(raw_c36).hexdigest()
    assert actual_sha == EXPECTED_CONTRACT_V3_6_SHA256, f"SHA-256 mismatch: {actual_sha}"

    c36_obj = json.loads(raw_c36.decode("utf-8"))
    assert hasattr(rulesets_and_slo, "validate_cross_repo_contract_v3_6"), "validate_cross_repo_contract_v3_6 missing"
    assert rulesets_and_slo.validate_cross_repo_contract_v3_6(c36_obj) == []

    # Negative tamper checks on validate_cross_repo_contract_v3_6
    tampered_dom = copy.deepcopy(c36_obj)
    tampered_dom["domain_freshness_v3_6_schema"]["required_domains"].pop()
    assert rulesets_and_slo.validate_cross_repo_contract_v3_6(tampered_dom)

    tampered_5xx = copy.deepcopy(c36_obj)
    tampered_5xx["domain_freshness_v3_6_schema"]["forbid_false_global_healthy_on_partial_5xx"] = False
    assert rulesets_and_slo.validate_cross_repo_contract_v3_6(tampered_5xx)

    tampered_slo = copy.deepcopy(c36_obj)
    tampered_slo["engine_mcp_contract_v3_6"]["refresh_slo_ceiling_seconds"] = 600
    assert rulesets_and_slo.validate_cross_repo_contract_v3_6(tampered_slo)

    # 5. Zero-byte locks on v3..v3_5 contracts
    for rel_p, exp_sha in FROZEN_CONTRACT_LOCKS.items():
        p = REPO_ROOT / rel_p
        assert p.is_file(), f"Missing frozen contract: {rel_p}"
        assert hashlib.sha256(p.read_bytes()).hexdigest() == exp_sha, f"Frozen contract modified: {rel_p}"


# ==============================================================================
# T291-02: ENG-291-E1 Explicit Active-Season Materialized Hit <50ms & Dirty Cache
# ==============================================================================
def test_t291_02_explicit_active_season_materialized_hit_and_club_dirty_cache(tmp_path: Path) -> None:
    snap1 = _write_synthetic_snapshot(
        tmp_path / "approved" / "batch-291e1a",
        observed_until="2026-12-18",
        source_health={
            "last_status": "SUCCEEDED",
            "consecutive_failures": 0,
            "collector_version": "1.3.2",
            "domain_freshness": _make_domain_freshness(observed_until="2026-12-18", batch_id="batch-291e1a"),
        },
    )
    out1 = tmp_path / "out_pass1"
    receipt1 = instance_refresh.refresh_instance_shards(
        snap1,
        out1,
        reference_year=2026,
        reject_synthetic_stubs=False,
    )
    assert receipt1["semantic_invariants_passed"] is True
    assert receipt1["semantic_invariant_violations"] == 0

    timings1 = receipt1.get("stage_timings_ms") or {}
    for tk in ("shards_pack_ms", "sqlite_build_ms", "invariants_ms", "materialized_views_ms", "total_ms"):
        assert isinstance(timings1.get(tk), int) and timings1[tk] >= 0, f"Missing/invalid timing key {tk}"

    # Verify DELETE journal mode, zero -wal/-shm, and zero .sqlite3 inside tarballs
    sq_path = out1 / "runtime_index.sqlite3"
    assert sq_path.is_file()
    assert not Path(f"{sq_path}-wal").exists()
    assert not Path(f"{sq_path}-shm").exists()
    conn = sqlite3.connect(f"file:{sq_path}?mode=ro", uri=True)
    try:
        jmode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(jmode).lower() == "delete"
    finally:
        conn.close()
    for tgz in (out1 / "shards").glob("*.tar.gz"):
        with tarfile.open(tgz, "r:gz") as tf:
            assert not any(m.name.endswith(".sqlite3") for m in tf.getmembers())

    # Load sharded dataset and verify explicit active-season materialized hit (<50ms + exact parity)
    ds = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    assert isinstance(ds.materialized_analytics, dict)

    # 1) daily_slate with explicit season="2026-2027" MUST hit materialized cache & match live compute
    t0 = time.perf_counter()
    slate_cached = ds.call_tool(
        "query_stats_and_games",
        {"mode": "daily_slate", "active_on_date": "2026-12-18", "season": SEASON_2627},
        auth_context=PUBLIC_AUTH,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"daily_slate explicit season took {elapsed_ms:.2f}ms >= 50ms"

    # Prove it actually hit materialized_analytics (not live fallback) by checking sentinel parity + live bypass
    ds_live = copy.copy(ds)
    ds_live.materialized_analytics = None
    slate_live = ds_live.call_tool(
        "query_stats_and_games",
        {"mode": "daily_slate", "active_on_date": "2026-12-18", "season": SEASON_2627},
        auth_context=PUBLIC_AUTH,
    )
    assert slate_cached == slate_live

    # Direct sentinel check proving daily_slate(season="2026-2027") reads materialized_analytics["daily_slate"]
    ds_probe = copy.copy(ds)
    mat_probe = copy.deepcopy(ds.materialized_analytics)
    mat_probe["daily_slate"]["2026-12-18"]["_mat_hit_probe"] = "HIT_291"
    ds_probe.materialized_analytics = mat_probe
    probed = ds_probe.call_tool(
        "query_stats_and_games",
        {"mode": "daily_slate", "active_on_date": "2026-12-18", "season": SEASON_2627},
        auth_context=PUBLIC_AUTH,
    )
    assert probed.get("_mat_hit_probe") == "HIT_291", "daily_slate with explicit active season bypassed materialized cache!"

    # Causal as_of MUST still bypass materialized cache
    probed_hist = ds_probe.call_tool(
        "query_stats_and_games",
        {"mode": "daily_slate", "active_on_date": "2026-12-18", "season": SEASON_2627, "as_of": "2026-12-16"},
        auth_context=PUBLIC_AUTH,
    )
    assert "_mat_hit_probe" not in probed_hist

    # 2) team_leaders / get_team_profile / get_player_form with explicit season="2026-2027" <50ms + parity
    for tool_name, args in (
        ("query_stats_and_games", {"mode": "team_leaders", "club": "深圳", "season": SEASON_2627}),
        ("get_team_profile", {"club": "深圳", "season": SEASON_2627}),
        ("get_player_form", {"club": "深圳", "season": SEASON_2627}),
    ):
        t_s = time.perf_counter()
        res_c = ds.call_tool(tool_name, args, auth_context=PUBLIC_AUTH)
        dt_ms = (time.perf_counter() - t_s) * 1000.0
        assert dt_ms < 50.0, f"{tool_name} explicit season took {dt_ms:.2f}ms >= 50ms"
        res_l = ds_live.call_tool(tool_name, args, auth_context=PUBLIC_AUTH)
        assert res_c == res_l, f"{tool_name} materialized vs live parity mismatch"

    # 3) Localized Pass 2 update (1 new game between BK & QD only) reuses unaffected clubs' materialized views
    snap2 = _write_synthetic_snapshot(
        tmp_path / "approved" / "batch-291e1b",
        observed_until="2026-12-18",
        source_health={
            "last_status": "SUCCEEDED",
            "consecutive_failures": 0,
            "collector_version": "1.3.2",
            "domain_freshness": _make_domain_freshness(observed_until="2026-12-18", batch_id="batch-291e1b"),
        },
        extra_match_results=[
            {
                "game_id": "G-291-BK-QD-01",
                "season": SEASON_2627,
                "game_date": "2026-12-17",
                "round": 2,
                "match_type": "REGULAR",
                "status": "FINAL",
                "home_org_id": BK_ORG,
                "away_org_id": QD_ORG,
                "home_team": "北京控股",
                "away_team": "青岛国信制药",
                "home_score": 20,
                "away_score": 18,
                "quarter_scores": [[5, 5], [5, 4], [5, 5], [5, 4]],
                "visibility": "public_safe",
            }
        ],
        extra_game_logs=[
            {
                "game_id": "G-291-BK-QD-01", "season": SEASON_2627, "game_date": "2026-12-17",
                "person_uid": "PERS-291000000002", "player_name": "张昊",
                "team_id": QD_ORG, "organization_id": QD_ORG, "opponent": BK_ORG,
                "minutes_played": 25.0, "points": 18, "rebounds": 6, "assists": 2, "visibility": "public_safe",
            }
        ],
    )
    out2 = tmp_path / "out_pass2"
    receipt2 = instance_refresh.refresh_instance_shards(
        snap2,
        out2,
        previous_output_dir=out1,
        reference_year=2026,
        reject_synthetic_stubs=False,
    )
    assert receipt2["semantic_invariants_passed"] is True
    assert int(receipt2.get("materialized_views_reused_clubs") or 0) >= 1, (
        "Expected unaffected clubs' materialized views to be reused on localized Pass 2 update"
    )


# ==============================================================================
# T291-03: ENG-291-E2 resolve_entity 4-Tier Parameter Governance & Active Recall
# ==============================================================================
def test_t291_03_resolve_entity_four_tier_governance_and_active_recall() -> None:
    ds = _build_in_memory_dataset()
    srv = TieredKnowledgeMCPServer(ds)

    # Tier 1: All 5 alias keys map cleanly to query
    for alias_k, val, exp_uid in (
        ("name", "邹雨宸", "PERS-291000000001"),
        ("person_name", "邹雨宸", "PERS-291000000001"),
        ("player_name", "邹雨宸", "PERS-291000000001"),
        ("club_name", "北京北控", BK_ORG),
        ("team_name", "北京北控", BK_ORG),
    ):
        res = _call_jsonrpc(srv, "resolve_entity", {alias_k: val})
        assert res["status"] == "RESOLVED", f"Alias {alias_k}={val!r} failed: {res}"
        assert res["matched"] is True
        assert res["entity_id"] == exp_uid

    # Tier 1 dedup when query == alias, conflict when query != alias
    res_dedup = _call_jsonrpc(srv, "resolve_entity", {"query": "邹雨宸", "name": "邹雨宸"})
    assert res_dedup["status"] == "RESOLVED" and res_dedup["entity_id"] == "PERS-291000000001"

    res_conflict = _call_jsonrpc_raw(srv, "resolve_entity", {"query": "邹雨宸", "name": "贺希宁"})
    assert res_conflict.get("matched") is False
    assert res_conflict.get("error_code") == "STRUCTURED_UNSUPPORTED_PARAMETER_ERROR"

    # Tier 2: Homonym disambiguation (张昊: 青岛 vs 广东; 李文豪: 深圳 vs 辽宁)
    res_zh_amb = _call_jsonrpc(srv, "resolve_entity", {"query": "张昊", "entity_kind": "person"})
    assert res_zh_amb["status"] == "AMBIGUOUS"
    assert res_zh_amb["matched"] is False
    assert res_zh_amb["resolution_meta"]["mode"] == "AMBIGUOUS_REJECTED"
    assert len(res_zh_amb["matches"]) == 2

    res_zh_qd = _call_jsonrpc(srv, "resolve_entity", {"name": "张昊", "club": "青岛"})
    assert res_zh_qd["status"] == "RESOLVED" and res_zh_qd["entity_id"] == "PERS-291000000002"

    res_zh_gd = _call_jsonrpc(srv, "resolve_entity", {"player_name": "张昊", "team": "广东"})
    assert res_zh_gd["status"] == "RESOLVED" and res_zh_gd["entity_id"] == "PERS-291000000003"

    res_lwh_sz = _call_jsonrpc(srv, "resolve_entity", {"name": "李文豪", "organization_id": SZ_ORG})
    assert res_lwh_sz["status"] == "RESOLVED" and res_lwh_sz["entity_id"] == "PERS-291000000004"

    # Tier 2 CRITICAL: Conflicting club MUST return DISAMBIGUATION_MISMATCH (never silently ignore club!)
    res_mismatch = _call_jsonrpc(srv, "resolve_entity", {"name": "邹雨宸", "club": "广东"})
    assert res_mismatch["status"] == "DISAMBIGUATION_MISMATCH", f"Expected DISAMBIGUATION_MISMATCH, got: {res_mismatch}"
    assert res_mismatch["matched"] is False
    assert res_mismatch["matches"] == []
    cands = res_mismatch.get("candidates") or []
    assert len(cands) == 1
    assert cands[0]["entity_id"] == "PERS-291000000001"
    assert "北控" in cands[0]["club"]

    # Tier 2 season conflict check
    res_sea_mismatch = _call_jsonrpc(srv, "resolve_entity", {"name": "贺希宁", "season": "2018-2019"})
    assert res_sea_mismatch["status"] == "DISAMBIGUATION_MISMATCH"
    assert res_sea_mismatch["matched"] is False

    # Tier 3: Unknown filter keys -> STRUCTURED_UNSUPPORTED_PARAMETER_ERROR
    res_unknown = _call_jsonrpc_raw(
        srv,
        "resolve_entity",
        {"query": "邹雨宸", "min_ppg": 15.0, "position_filter": "C"},
    )
    assert res_unknown.get("matched") is False
    assert res_unknown.get("error_code") == "STRUCTURED_UNSUPPORTED_PARAMETER_ERROR"
    assert sorted(res_unknown.get("unsupported_keys") or []) == ["min_ppg", "position_filter"]

    # Tier 4: Phonetic homophone (邹雨辰 -> 邹雨宸) + club-scoped edit-distance-1 + NOT_FOUND
    res_homo = _call_jsonrpc(srv, "resolve_entity", {"name": "邹雨辰"})
    assert res_homo["status"] == "RESOLVED"
    assert res_homo["matched"] is True
    assert res_homo["entity_id"] == "PERS-291000000001"
    assert res_homo["resolution_meta"]["mode"] == "PINYIN_HOMOPHONE"

    res_ed1 = _call_jsonrpc(srv, "resolve_entity", {"name": "王浩宇", "club": "深圳"})
    assert res_ed1["status"] == "RESOLVED"
    assert res_ed1["entity_id"] == "PERS-291000000008"
    assert res_ed1["resolution_meta"]["mode"] == "CLUB_SCOPED_EDIT_DISTANCE_1"

    # Equal-weight edit-distance-1 collision at Guangdong (徐杰 / 徐昕 for "徐明") -> AMBIGUOUS_REJECTED
    res_ed1_tie = _call_jsonrpc(srv, "resolve_entity", {"name": "徐明", "club": "广东"})
    assert res_ed1_tie["status"] == "AMBIGUOUS"
    assert res_ed1_tie["matched"] is False
    assert res_ed1_tie["resolution_meta"]["mode"] == "AMBIGUOUS_REJECTED"

    res_nf = _call_jsonrpc(srv, "resolve_entity", {"query": "完全不存在的虚构球员甲乙丙"})
    assert res_nf["status"] == "NOT_FOUND"
    assert res_nf["matched"] is False

    # 100% Active-Roster Recall Gate (including 0-game injured veteran 邹雨宸)
    for row in ds.roster_ledger:
        if row.get("season") == SEASON_2627 and row.get("status") == "ACTIVE":
            r_act = _call_jsonrpc(
                srv,
                "resolve_entity",
                {"name": row["player_name"], "club": row["organization_id"], "season": SEASON_2627},
            )
            assert r_act["status"] == "RESOLVED", f"Active player failed recall: {row}"
            assert r_act["entity_id"] == row["person_uid"]


# ==============================================================================
# T291-04: ENG-291-E3 Per-Game Quarantine & INV-01..18 Conservation
# ==============================================================================
def test_t291_04_per_game_quarantine_preserves_conservation_and_diagnostics(tmp_path: Path) -> None:
    snap = _write_synthetic_snapshot(
        tmp_path / "approved" / "batch-291e3",
        observed_until="2026-12-18",
        source_health={
            "last_status": "SUCCEEDED",
            "consecutive_failures": 0,
            "collector_version": "1.3.2",
            "domain_freshness": _make_domain_freshness(observed_until="2026-12-18", batch_id="batch-291e3"),
        },
        include_quarantined_games=True,
    )
    out_dir = tmp_path / "out_e3"
    receipt = instance_refresh.refresh_instance_shards(
        snap,
        out_dir,
        reference_year=2026,
        reject_synthetic_stubs=False,
    )
    assert receipt["semantic_invariants_passed"] is True
    assert receipt["semantic_invariant_violations"] == 0
    assert int(receipt.get("quarantined_games_count") or 0) == 2

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    active_gids = {str(m.get("game_id")) for m in ds.match_results}
    active_log_gids = {str(g.get("game_id")) for g in ds.game_logs}
    # Normal games preserved; quarantined games completely absent from both active tables (no split!)
    assert "G-291-OK-01" in active_gids
    assert "G-291-OK-02" in active_gids
    assert "G-291-QUAR-SIDECAR" not in active_gids
    assert "G-291-QUAR-UNANCHORED" not in active_gids
    assert "G-291-QUAR-SIDECAR" not in active_log_gids
    assert "G-291-QUAR-UNANCHORED" not in active_log_gids

    # Read-only diagnostic metadata exposed in kb_status & daily_slate & SQLite runtime_meta
    status = ds.call_tool("kb_status", {}, auth_context=PUBLIC_AUTH)
    q_list = status.get("quarantined_games") or []
    assert status.get("quarantined_games_count") == 2
    q_by_gid = {q["game_id"]: q for q in q_list}
    assert set(q_by_gid.keys()) == {"G-291-QUAR-SIDECAR", "G-291-QUAR-UNANCHORED"}
    for q in q_by_gid.values():
        for req_k in ("game_id", "game_date", "home_org_id", "away_org_id", "quarantine_reason", "source_provider"):
            assert req_k in q and q[req_k], f"Missing {req_k} in quarantined_games entry: {q}"

    slate = ds.call_tool(
        "query_stats_and_games",
        {"mode": "daily_slate", "active_on_date": "2026-12-18", "season": SEASON_2627},
        auth_context=PUBLIC_AUTH,
    )
    assert slate.get("quarantined_games_count") == 2
    assert {q["game_id"] for q in (slate.get("quarantined_games") or [])} == {
        "G-291-QUAR-SIDECAR",
        "G-291-QUAR-UNANCHORED",
    }

    conn = sqlite3.connect(f"file:{out_dir / 'runtime_index.sqlite3'}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT value_json FROM runtime_meta WHERE key = 'quarantined_games'").fetchone()
        assert row is not None
        sq_q = json.loads(row[0])
        assert {q["game_id"] for q in sq_q} == {"G-291-QUAR-SIDECAR", "G-291-QUAR-UNANCHORED"}
    finally:
        conn.close()


# ==============================================================================
# T291-05: ENG-291-E4 8-Domain domain_freshness Tri-Surface Parity & v3.5 Compat
# ==============================================================================
def test_t291_05_domain_freshness_tri_surface_parity_and_v35_compat(tmp_path: Path) -> None:
    degraded_df = _make_domain_freshness(
        observed_until="2026-12-18",
        batch_id="batch-291e4-deg",
        degraded_domains={
            "match_results": {
                "status": "DEGRADED_STALE",
                "observed_until": "2026-12-17",
                "last_succeeded_batch_id": "batch-291e4-prev",
                "source_provider": "cbaleague_official",
                "degraded_reason": "HTTP_503_UPSTREAM",
            }
        },
    )
    degraded_source_health = {
        "last_status": "SUCCEEDED",
        "consecutive_failures": 0,
        "collector_version": "1.3.2",
        "domain_freshness": degraded_df,
    }
    snap_deg = _write_synthetic_snapshot(
        tmp_path / "approved" / "batch-291e4-deg",
        observed_until="2026-12-18",
        source_health=degraded_source_health,
    )
    out_deg = tmp_path / "out_e4_deg"
    instance_refresh.refresh_instance_shards(
        snap_deg,
        out_deg,
        reference_year=2026,
        reject_synthetic_stubs=False,
    )

    ds_sharded = KnowledgeDataset.from_sharded_dir(out_deg / "shards")
    srv_sharded = TieredKnowledgeMCPServer(ds_sharded)

    # Surface 1: MCP kb_status
    kb_st = _call_jsonrpc(srv_sharded, "kb_status", {})
    assert kb_st.get("has_partial_domain_degradation") is True
    assert kb_st["upstream_collector_health"]["is_degraded"] is True
    df_mcp = kb_st.get("domain_freshness")
    assert isinstance(df_mcp, dict)
    assert tuple(sorted(df_mcp.keys())) == tuple(sorted(REQUIRED_8_DOMAINS))
    for dom in REQUIRED_8_DOMAINS:
        for ek in REQUIRED_DOMAIN_ENTRY_KEYS:
            assert ek in df_mcp[dom], f"Missing {ek} in domain_freshness[{dom}]"
    assert df_mcp["match_results"]["status"] == "DEGRADED_STALE"
    assert df_mcp["match_results"]["degraded_reason"] == "HTTP_503_UPSTREAM"

    # Surface 2: HTTP GET /healthz
    http_code, _, http_body = handle_mcp_http_request("GET", "/healthz", {}, b"", server=srv_sharded)
    assert http_code == 200
    hz = json.loads(http_body.decode("utf-8"))
    assert hz.get("has_partial_domain_degradation") is True
    assert hz["upstream_collector_health"]["is_degraded"] is True
    assert hz.get("domain_freshness") == df_mcp

    # Surface 3: SQLite runtime_index.sqlite3 runtime_meta
    conn = sqlite3.connect(f"file:{out_deg / 'runtime_index.sqlite3'}?mode=ro", uri=True)
    try:
        df_row = conn.execute("SELECT value_json FROM runtime_meta WHERE key = 'domain_freshness'").fetchone()
        hp_row = conn.execute("SELECT value_json FROM runtime_meta WHERE key = 'has_partial_domain_degradation'").fetchone()
        assert df_row is not None and hp_row is not None
        assert json.loads(df_row[0]) == df_mcp
        assert json.loads(hp_row[0]) is True
    finally:
        conn.close()

    # Surface 4: Pure in-memory KnowledgeDataset
    ds_mem = _build_in_memory_dataset(source_health=degraded_source_health)
    srv_mem = TieredKnowledgeMCPServer(ds_mem)
    kb_mem = _call_jsonrpc(srv_mem, "kb_status", {})
    _, _, hz_mem_body = handle_mcp_http_request("GET", "/healthz", {}, b"", server=srv_mem)
    hz_mem = json.loads(hz_mem_body.decode("utf-8"))
    assert kb_mem.get("has_partial_domain_degradation") is True
    assert kb_mem.get("domain_freshness") == df_mcp
    assert hz_mem.get("has_partial_domain_degradation") is True
    assert hz_mem.get("domain_freshness") == df_mcp

    # Backward compatibility: v3.5 snapshot without domain_freshness synthesizes valid 8 domains
    ds_v35 = _build_in_memory_dataset(
        source_health={"last_status": "SUCCEEDED", "consecutive_failures": 0, "collector_version": "1.3.0"}
    )
    kb_v35 = ds_v35.call_tool("kb_status", {}, auth_context=PUBLIC_AUTH)
    assert kb_v35.get("has_partial_domain_degradation") is False
    df_v35 = kb_v35.get("domain_freshness")
    assert isinstance(df_v35, dict)
    assert set(df_v35.keys()) == set(REQUIRED_8_DOMAINS)
    for dom in REQUIRED_8_DOMAINS:
        assert df_v35[dom]["status"] == "HEALTHY"
        for ek in REQUIRED_DOMAIN_ENTRY_KEYS:
            assert ek in df_v35[dom]
