"""REQ-281 (v2.8.1 · Phase 3 Stage 3.5 · Wire Contract v3.3.0) Stage A frozen acceptance tests.

Covers all five REQ-281 acceptance groups end-to-end using 100% synthetic clean-room fixtures:
- T281-01 (Pre-split & E3 Hygiene): Pre-split extraction of mcp_domains/availability_and_injuries.py
  and mcp_domains/dataset_optional_domains.py with full symbol re-exports, strict line ceilings
  (refresh_stages/*.py <= 1,500, mcp_domains/*.py <= 1,200, thin facades <= 250), T2 filename ban,
  15-tool lock, 100% stdlib dependencies, version 2.8.1 consistency, dynamic MCP serverInfo.version,
  release_id fallback to f"v{cba_kb.__version__}", runtime_gc.py engine_gen_* & v*_refresh_out
  support, out-of-place blue-green cba-kb-engine-refresh.service, and CLI --attestation-key-file.
- T281-02 (ENG-281-E1): Deterministic availability & consecutive absence fact audit (11 required
  Wire v3.3.0 keys in availability_status, integer 0 preservation for days_since_last_game == 0,
  mid-season join date filtering, LONG_ABSENCE_WARNING >= 3 with verifiable claims[], RECENT_DNP
  1..2, NONE 0, and SUPERSEDED_BY_APPEARANCE auto-clearance on RETURNED_TO_PLAY or post-injury
  FINAL game with minutes > 0).
- T281-03 (ENG-281-E2): 3-way homologous ingestion of injury_availability_events.jsonl fused with
  official_events.jsonl (OFFICIAL_INJURY_REPORT / DISCIPLINARY_SUSPENSION, deterministic event_id
  deduplication, safe row.get("person_uid") on orphan rows), read-only SQLite table
  injury_availability_events (DELETE journal + VACUUM, zero -wal/-shm, zero in *.tar.gz),
  pure-memory fallback strict identity, dual-path exposure in get_research_pack &
  get_person_dossier, claims_whitelist OFFICIAL_AVAILABILITY_AUDIT, mutates_registration_status
  False, < 18 youth YYYY-MM-DD equality, and INV-01..18 == 0 / INV-17 zero combine leakage.
- T281-04 (Dirty Cache): Per-person dirty_cache fingerprint inclusion of injury events so Pass 2
  reuses unchanged persons while Pass 3 injury addition/update forces targeted rebuild across
  HTML, PPV, SQLite, and sharded MCP.
- T281-05 (Wire Contract v3.3.0 & Frozen Locks): Byte-exact cross_repo_contract_v3_3.json
  (SHA-256 f564db00...), validate_cross_repo_contract_v3_3 positive/negative checks, v3.3
  collector_version 1.1.5 inference, and 0-byte SHA-256 lock on v3/v3_1/v3_2 contracts,
  drive*.py, and snowball*.py.
"""
from __future__ import annotations

import gzip
import hashlib
import importlib
import io
import json
import os
import sqlite3
import tarfile
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

import cba_kb
from cba_kb import cli, instance_refresh, mcp_tools, runtime_gc
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.game_analytics import compute_player_form
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains import dataset as dataset_mod
from cba_kb.mcp_domains import rulesets_and_slo
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import TIERED_TOOL_DEFINITIONS, KnowledgeDataset

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
LN_ORG = "ORG-CBA-LIAONING"

SEASON_2627 = "2026-2027"
SEASON_2526 = "2025-2026"

PUBLIC_AUTH = AuthContext("public", "test-req281-pub", "test:public", True)
MEDIA_AUTH = AuthContext("club_media", "test-req281-media", "test:media", True)
SCOUT_AUTH = AuthContext("club_scout", "test-req281-scout", "test:scout", True)

_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

AVAILABILITY_REQUIRED_KEYS = (
    "team_completed_games",
    "player_games_played",
    "last_played_game_id",
    "last_played_game_date",
    "days_since_last_game",
    "consecutive_team_games_missed",
    "rolling_window_start_date",
    "rolling_window_end_date",
    "absence_flag",
    "active_injury_status",
    "active_injury_epistemic_basis",
)

EXPECTED_CONTRACT_V3_3_SHA256 = "f564db00bd22c894dace5ceaed9285585ed59d8f2796b5d15dc10c8a037506f9"

EXPECTED_CONTRACT_V3_3: Dict[str, Any] = {
    "schema": "cba-kb.cross-repo-contract.v3.3",
    "contract_version": "3.3.0",
    "backward_compatible_with": ["3.2.0", "3.1.0", "3.0.0"],
    "transport": "immutable_snapshot_and_one_way_jsonl",
    "min_versions": {
        "cba-kb-collector": "1.1.5",
        "cba-kb-engine": "2.8.1",
        "cba-kb-research-agent": "0.5.0",
    },
    "official_pbp_status": "UNAVAILABLE_404_SEALED",
    "activated_snapshot_extensions_v3_3": [
        "injury_availability_events.jsonl",
        "external_entity_ids.jsonl",
        "game_logs_by_season/<season>.jsonl",
        "roster_change_events.jsonl",
    ],
    "injury_availability_event_v3_3_schema": {
        "primary_key": ["event_id"],
        "availability_codes": [
            "SEASON_ENDING_OUT",
            "OUT_INDEFINITE",
            "OUT_WEEKS",
            "DAY_TO_DAY",
            "RETURNED_TO_PLAY",
        ],
        "epistemic_bases": [
            "OFFICIAL_MEDICAL_NOTICE",
            "CLUB_OFFICIAL_ANNOUNCEMENT",
            "COACH_OR_PRESS_STATEMENT",
            "TIER_AB_MEDIA_REPORT",
        ],
        "authority_tiers": ["A", "B"],
        "mutates_registration_status": False,
    },
    "engine_mcp_contract_v3_3": {
        "mcp_tools_count": 15,
        "server_info_matches_package_version": True,
        "runtime_sqlite_filename": "runtime_index.sqlite3",
        "runtime_sqlite_zero_wal_shm": True,
        "runtime_sqlite_forbidden_in_tarballs": ["*.sqlite3", "*-wal", "*-shm"],
        "research_pack_v3_3_additions": [
            "availability_status",
            "injury_events",
            "career_seasons_summary",
            "shot_zone_profile",
            "external_ids",
        ],
        "availability_status_required_keys": list(AVAILABILITY_REQUIRED_KEYS),
    },
    "agent_mcp_contract_v1_1": {
        "agent_mcp_tools_count": 5,
        "supported_audiences": ["club_scout", "club_media"],
        "entrypoints": ["cli", "agent_mcp", "dingtalk_stream"],
        "sre_alert_tiers": ["P0", "P1", "P2", "P3"],
        "injury_top_banner_and_assertion_circuit_breaker": True,
        "anti_self_ingestion_markers": [
            "DERIVED_BRIEFING_DO_NOT_INGEST",
            "cba_kb_generated_briefing",
        ],
    },
}

FROZEN_SHA256_LOCKS: Dict[str, str] = {
    "docs/contracts/cross_repo_contract_v3.json": "43d0697ea682ddab70cc6c8495a0422e942b3198faaed00cf5c9c16176e1a935",
    "docs/contracts/cross_repo_contract_v3_1.json": "0e82523046d7e17cea83be9ecf94b5e02c9b83a2409605f7c68bbc407ba22fdb",
    "docs/contracts/cross_repo_contract_v3_2.json": "a93295c9ac041cdc047fd69659b1c7b8e20d8f9601ed35897b59ae8f494285d6",
    "src/cba_kb/drive.py": "226a22d72798b6358b210124181029f1ce9fc85dbe2e387368318b6de7f99e83",
    "src/cba_kb/drive_adapter.py": "64a55deaf9c498559684f6ea5b8a1a8d48d37603d672112fa98f56dea6664f3c",
    "src/cba_kb/drive_discovery.py": "80a3a243595fb28ebab5b0df931b4eb1d19dfbffcff7f8b29b4a461dfeb7b42f",
    "src/cba_kb/drive_http.py": "4dfa6078e5bfd9267ce23f480775f289b217d0170af9e19ea40c18993bf8fb14",
    "src/cba_kb/drive_identity.py": "4d07b3126083e6dbef0a3bf1439c6c0a3be9861396667d0f58b55c61738643d7",
    "src/cba_kb/drive_move_plan.py": "cee8b77e44341b6d61ee29ef1ae6cc0fbd80788e219d78feadfb140c82ab316a",
    "src/cba_kb/drive_plan.py": "20ee4d73b31ddbfe4dd7bb153e815922d657072d705f0c5276da47e368ed3878",
    "src/cba_kb/drive_poll.py": "41768d88bcd94957d57a6fbdeb2ea5bc12aa7e2e996d48d5228ddecc55a3b025",
    "src/cba_kb/drive_resilience.py": "7041ace6ab6eafd4b8f3270f395e27e24d7acc7694dea01f26252824e12540fc",
    "src/cba_kb/drive_search.py": "53a730f50ac9bc205912ac735fdda6e8f2a37892cebd7899e8bfdd421a3d64d4",
    "src/cba_kb/drive_search_index.py": "cf4967606ffa98a0c93cba53e058732a84d8e8fa08c6ad9bb38d163ba922e1c7",
    "src/cba_kb/snowball_gateway.py": "c1a24cae72e2e1a6130beccb0e5a35c3a3db4f34048feeb7363e44a9426f875e",
    "src/cba_kb/snowball_orchestrator.py": "9294cd6de8a9b9bc67514d2dbfb27c20a887c3267ce94a496c6d3c4b1ee53dd2",
}


def _ver_tuple(ver: str) -> tuple[int, ...]:
    return tuple(int(x) for x in ver.split(".")[:3])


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
                "seasons": [SEASON_2627] if spec.status != "HISTORICAL_DISSOLVED" else [SEASON_2526],
            }
        )
    return orgs


def _domain_coverage_payload(ts: str, *, injury_count: Optional[int] = None) -> Dict[str, Any]:
    sources = {
        k: {"status": "SUCCEEDED", "stale": False, "last_attempt_at": ts, "last_success_at": ts}
        for k in ("domestic", "coaches", "notices", "national_games", "fiba_reports")
    }
    payload: Dict[str, Any] = {
        "schema": "cba-kb.domain-coverage.v1",
        "freshness": {"last_attempt_at": ts, "last_success_at": ts, "stale": False, "sources": sources},
    }
    if injury_count is not None:
        payload["domains"] = {"injury_availability_events": {"record_count": injury_count, "status": "SUCCEEDED"}}
    return payload


def _init_seed(seed_dir: Path) -> Path:
    seed_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        seed_dir / "organization_profiles.json",
        {"schema": "cba-kb.organization-profiles.v1", "organizations": _all_21_orgs()},
    )
    _write_manifest(seed_dir)
    return seed_dir


def _call_jsonrpc(
    server: TieredKnowledgeMCPServer,
    tool_name: str,
    arguments: Dict[str, Any],
    *,
    auth_context: AuthContext = PUBLIC_AUTH,
) -> Dict[str, Any]:
    resp = server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        auth_context=auth_context,
    )
    assert resp is not None
    assert "result" in resp, f"Expected JSON-RPC result, got {resp}"
    res = resp["result"]
    assert res.get("isError") is False, f"Tool {tool_name} failed: {res}"
    return json.loads(res["content"][0]["text"])


def _make_game_log(
    game_id: str,
    game_date: str,
    person_uid: str,
    player_name: str,
    *,
    home_away: str = "HOME",
    opponent: str = "广东东阳光",
    opponent_org_id: str = GD_ORG,
    minutes: int = 32,
    points: int = 22,
) -> Dict[str, Any]:
    return {
        "game_id": game_id,
        "season": SEASON_2627,
        "game_date": game_date,
        "person_uid": person_uid,
        "player_name": player_name,
        "team_id": SZ_ORG,
        "club": "深圳马可波罗",
        "opponent": opponent,
        "opponent_org_id": opponent_org_id,
        "home_away": home_away,
        "status": "FINAL",
        "visibility": "public_safe",
        "metrics": {
            "minutes_played": minutes,
            "points": points,
            "rebounds": 6,
            "assists": 4,
            "steals": 1,
            "blocks": 1,
            "turnovers": 2,
            "field_goals_made": 8,
            "field_goals_attempted": 15,
            "three_point_made": 3,
            "three_point_attempted": 7,
            "free_throws_made": 3,
            "free_throws_attempted": 4,
        },
    }


def _build_req281_batch(
    batch_dir: Path,
    *,
    release_id: Optional[str] = "rel-req281-synth-01",
    collector_version: Optional[str] = "1.1.5",
    extra_injury_events: Optional[List[Dict[str, Any]]] = None,
    include_official_events: bool = True,
) -> Path:
    """Build a 100% synthetic clean-room batch covering all REQ-281 E1/E2/E3 edge cases."""
    batch_dir.mkdir(parents=True, exist_ok=True)
    ev_bytes_1 = "CBA官方医疗伤情与纪律通报合成核验原文-REQ281-01\n".encode("utf-8")
    ev_sha_1 = hashlib.sha256(ev_bytes_1).hexdigest()
    ev_bytes_2 = "深圳俱乐部官微伤情通报合成核验原文-REQ281-02\n".encode("utf-8")
    ev_sha_2 = hashlib.sha256(ev_bytes_2).hexdigest()
    (batch_dir / "evidence").mkdir(parents=True, exist_ok=True)
    (batch_dir / "evidence" / f"{ev_sha_1}.txt").write_bytes(ev_bytes_1)
    (batch_dir / "evidence" / f"{ev_sha_2}.txt").write_bytes(ev_bytes_2)

    cp_payload: Dict[str, Any] = {
        "schema": "cba-kb.operational-checkpoint.v1",
        "observed_until": "2026-12-14T22:00:00+08:00",
        "coverage_status": "OBSERVED_UNTIL_HORIZON",
    }
    if release_id is not None:
        cp_payload["release_id"] = release_id
    if collector_version is not None:
        cp_payload["collector_version"] = collector_version
    _write_json(batch_dir / "operational_checkpoint.json", cp_payload)

    _write_json(
        batch_dir / "organization_profiles.json",
        {"schema": "cba-kb.organization-profiles.v1", "organizations": _all_21_orgs()},
    )

    # 5 players in ORG-CBA-SHENZHEN:
    # P1 (PERS-281000000001): Played G1..G3, missed G4..G6 (3 missed), active SEASON_ENDING_OUT
    # P2 (PERS-281000000002): Injured 12-07 (OUT_WEEKS), missed G4..G5, returned G6 on 12-14 (minutes=26 > 0 -> SUPERSEDED_BY_APPEARANCE, days_since_last_game == 0)
    # P3 (PERS-281000000003): DAY_TO_DAY 12-08 -> RETURNED_TO_PLAY 12-11, played G5 12-12, DNP G6 12-14 (1 missed -> RECENT_DNP, active_injury_status == None)
    # P4 (PERS-281000000004): Mid-season joiner on 2026-12-10 (pre-join G1..G4 ignored; played G5 & G6 -> team_completed_games=2, missed=0)
    # P5 (PERS-281000000005): < 18 youth player (birth_date 2009-05-19), 0 games played across 6 club games -> consecutive_team_games_missed=6, LONG_ABSENCE_WARNING
    persons = [
        {
            "person_uid": "PERS-281000000001",
            "canonical_name": "合成鹏城锋线甲",
            "aliases": ["锋线甲"],
            "organization_id": SZ_ORG,
            "primary_organization_id": SZ_ORG,
            "role": "player",
            "career_coverage_mode": "FULL_CBA_CAREER",
            "role_tenures": [{"organization_id": SZ_ORG, "season": SEASON_2627, "role": "player", "status": "ACTIVE"}],
        },
        {
            "person_uid": "PERS-281000000002",
            "canonical_name": "合成鹏城后卫乙",
            "aliases": ["后卫乙"],
            "organization_id": SZ_ORG,
            "primary_organization_id": SZ_ORG,
            "role": "player",
            "role_tenures": [{"organization_id": SZ_ORG, "season": SEASON_2627, "role": "player", "status": "ACTIVE"}],
        },
        {
            "person_uid": "PERS-281000000003",
            "canonical_name": "合成鹏城内线丙",
            "aliases": ["内线丙"],
            "organization_id": SZ_ORG,
            "primary_organization_id": SZ_ORG,
            "role": "player",
            "role_tenures": [{"organization_id": SZ_ORG, "season": SEASON_2627, "role": "player", "status": "ACTIVE"}],
        },
        {
            "person_uid": "PERS-281000000004",
            "canonical_name": "合成中途加盟丁",
            "aliases": ["加盟丁"],
            "organization_id": SZ_ORG,
            "primary_organization_id": SZ_ORG,
            "role": "player",
            "role_tenures": [
                {
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "role": "player",
                    "status": "ACTIVE",
                    "start_date": "2026-12-10",
                }
            ],
        },
        {
            "person_uid": "PERS-281000000005",
            "canonical_name": "合成鹏城青年戊",
            "aliases": ["青年戊"],
            "organization_id": SZ_ORG,
            "primary_organization_id": SZ_ORG,
            "role": "player",
            "role_tenures": [{"organization_id": SZ_ORG, "season": SEASON_2627, "role": "youth_player", "status": "ACTIVE"}],
        },
    ]
    _write_json(batch_dir / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})

    _write_json(
        batch_dir / "person_bio_profiles.json",
        {
            "schema": "cba-kb.person-bio-profiles.v1",
            "profiles": [
                {
                    "person_uid": "PERS-281000000001",
                    "canonical_name": "合成鹏城锋线甲",
                    "birth_date": "1996-04-11",
                    "height_cm": 201,
                    "weight_kg": 96,
                    "native_place": "广东省深圳市",
                    "rights": {"public_export_allowed": True},
                    "visibility": "public_safe",
                },
                {
                    "person_uid": "PERS-281000000002",
                    "canonical_name": "合成鹏城后卫乙",
                    "birth_date": "1999-08-22",
                    "height_cm": 191,
                    "weight_kg": 86,
                    "native_place": "广东省广州市",
                    "rights": {"public_export_allowed": True},
                    "visibility": "public_safe",
                },
                {
                    "person_uid": "PERS-281000000003",
                    "canonical_name": "合成鹏城内线丙",
                    "birth_date": "1998-02-14",
                    "height_cm": 208,
                    "weight_kg": 108,
                    "native_place": "辽宁省沈阳市",
                    "rights": {"public_export_allowed": True},
                    "visibility": "public_safe",
                },
                {
                    "person_uid": "PERS-281000000004",
                    "canonical_name": "合成中途加盟丁",
                    "birth_date": "1997-10-05",
                    "height_cm": 198,
                    "weight_kg": 93,
                    "native_place": "江苏省南京市",
                    "rights": {"public_export_allowed": True},
                    "visibility": "public_safe",
                },
                {
                    "person_uid": "PERS-281000000005",
                    "canonical_name": "合成鹏城青年戊",
                    "birth_date": "2009-05-19",  # < 18 youth player: exact YYYY-MM-DD preserved
                    "height_cm": 195,
                    "weight_kg": 83,
                    "native_place": "广东省东莞市",
                    "rights": {"public_export_allowed": True},
                    "visibility": "public_safe",
                },
            ],
        },
    )

    _write_jsonl(
        batch_dir / "master_rows.jsonl",
        [
            {
                "record_key": "VERIFIED-281-001",
                "person_uid": "PERS-281000000001",
                "player": "合成鹏城锋线甲",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "identity_track": "VERIFIED",
                "birth_date": "1996-04-11",
                "height_cm": 201,
                "registration_status_raw": "注册完成",
                "contract_category": "D类",
            },
            {
                "record_key": "VERIFIED-281-002",
                "person_uid": "PERS-281000000002",
                "player": "合成鹏城后卫乙",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "identity_track": "VERIFIED",
                "birth_date": "1999-08-22",
                "height_cm": 191,
                "registration_status_raw": "注册完成",
                "contract_category": "B类",
            },
            {
                "record_key": "VERIFIED-281-003",
                "person_uid": "PERS-281000000003",
                "player": "合成鹏城内线丙",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "identity_track": "VERIFIED",
                "birth_date": "1998-02-14",
                "height_cm": 208,
                "registration_status_raw": "注册完成",
                "contract_category": "C类",
            },
            {
                "record_key": "VERIFIED-281-004",
                "person_uid": "PERS-281000000004",
                "player": "合成中途加盟丁",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "identity_track": "VERIFIED",
                "birth_date": "1997-10-05",
                "height_cm": 198,
                "registration_status_raw": "注册完成",
                "effective_at": "2026-12-10",
                "contract_category": "C类",
            },
            {
                "record_key": "VERIFIED-281-005",
                "person_uid": "PERS-281000000005",
                "player": "合成鹏城青年戊",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "identity_track": "VERIFIED",
                "birth_date": "2009-05-19",
                "height_cm": 195,
                "registration_status_raw": "注册完成",
                "contract_category": "A1类",
            },
        ],
    )
    _write_jsonl(batch_dir / "foreign_rows.jsonl", [])

    _write_json(
        batch_dir / "club_season_roster_ledger.json",
        {
            "schema": "cba-kb.club-season-roster-ledger.v1",
            "records": [
                {
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "person_uid": "PERS-281000000001",
                    "player_name": "合成鹏城锋线甲",
                    "status": "ACTIVE",
                    "registration_status_raw": "注册完成",
                    "contract_category": "D类",
                },
                {
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "person_uid": "PERS-281000000002",
                    "player_name": "合成鹏城后卫乙",
                    "status": "ACTIVE",
                    "registration_status_raw": "注册完成",
                    "contract_category": "B类",
                },
                {
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "person_uid": "PERS-281000000003",
                    "player_name": "合成鹏城内线丙",
                    "status": "ACTIVE",
                    "registration_status_raw": "注册完成",
                    "contract_category": "C类",
                },
                {
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "person_uid": "PERS-281000000004",
                    "player_name": "合成中途加盟丁",
                    "status": "ACTIVE",
                    "registration_status_raw": "注册完成",
                    "effective_at": "2026-12-10",
                    "contract_category": "C类",
                },
                {
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "person_uid": "PERS-281000000005",
                    "player_name": "合成鹏城青年戊",
                    "status": "ACTIVE",
                    "registration_status_raw": "注册完成",
                    "contract_category": "A1类",
                },
            ],
        },
    )

    _write_jsonl(
        batch_dir / "external_entity_ids.jsonl",
        [
            {
                "person_uid": "PERS-281000000001",
                "wikidata_qid": "Q99281001",
                "nationality": "CHN",
                "birth_place": "广东省深圳市",
                "fiba_id": "FIBA-281001",
                "source_url": "https://www.wikidata.org/wiki/Q99281001",
            }
        ],
    )

    _write_jsonl(
        batch_dir / "roster_change_events.jsonl",
        [
            {
                "event_id": "RCE-281-MIDJOIN-04",
                "person_uid": "PERS-281000000004",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_type": "MID_SEASON_SIGNING",
                "event_date": "2026-12-10",
                "effective_date": "2026-12-10",
                "summary": "合成中途加盟丁于窗口期完成加盟注册",
                "source_url": "https://www.cbaleague.com/notice/rce-281-04",
                "is_historical_backfill": False,
            }
        ],
    )

    # 6 completed FINAL games + 1 SCHEDULED future game for ORG-CBA-SHENZHEN in 2026-2027
    matches = [
        {
            "game_id": "G281-SZ-01",
            "season": SEASON_2627,
            "game_date": "2026-12-01",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team": "深圳马可波罗",
            "away_team": "广东东阳光",
            "home_score": 105,
            "away_score": 99,
            "status": "FINAL",
            "visibility": "public_safe",
        },
        {
            "game_id": "G281-SZ-02",
            "season": SEASON_2627,
            "game_date": "2026-12-03",
            "home_org_id": GD_ORG,
            "away_org_id": SZ_ORG,
            "home_team": "广东东阳光",
            "away_team": "深圳马可波罗",
            "home_score": 102,
            "away_score": 108,
            "status": "FINAL",
            "visibility": "public_safe",
        },
        {
            "game_id": "G281-SZ-03",
            "season": SEASON_2627,
            "game_date": "2026-12-06",
            "home_org_id": SZ_ORG,
            "away_org_id": LN_ORG,
            "home_team": "深圳马可波罗",
            "away_team": "辽宁本钢",
            "home_score": 98,
            "away_score": 95,
            "status": "FINAL",
            "visibility": "public_safe",
        },
        {
            "game_id": "G281-SZ-04",
            "season": SEASON_2627,
            "game_date": "2026-12-09",
            "home_org_id": LN_ORG,
            "away_org_id": SZ_ORG,
            "home_team": "辽宁本钢",
            "away_team": "深圳马可波罗",
            "home_score": 110,
            "away_score": 101,
            "status": "FINAL",
            "visibility": "public_safe",
        },
        {
            "game_id": "G281-SZ-05",
            "season": SEASON_2627,
            "game_date": "2026-12-12",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team": "深圳马可波罗",
            "away_team": "广东东阳光",
            "home_score": 112,
            "away_score": 106,
            "status": "FINAL",
            "visibility": "public_safe",
        },
        {
            "game_id": "G281-SZ-06",
            "season": SEASON_2627,
            "game_date": "2026-12-14",
            "home_org_id": GD_ORG,
            "away_org_id": SZ_ORG,
            "home_team": "广东东阳光",
            "away_team": "深圳马可波罗",
            "home_score": 97,
            "away_score": 104,
            "status": "FINAL",
            "visibility": "public_safe",
        },
        {
            "game_id": "G281-SZ-07",
            "season": SEASON_2627,
            "game_date": "2026-12-18",
            "home_org_id": SZ_ORG,
            "away_org_id": LN_ORG,
            "home_team": "深圳马可波罗",
            "away_team": "辽宁本钢",
            "home_score": None,
            "away_score": None,
            "status": "SCHEDULED",
            "visibility": "public_safe",
        },
    ]
    _write_jsonl(batch_dir / "match_results.jsonl", matches)

    game_logs = [
        # P1 plays G1, G2, G3 then misses G4, G5, G6 (3 consecutive missed games)
        _make_game_log("G281-SZ-01", "2026-12-01", "PERS-281000000001", "合成鹏城锋线甲", points=24),
        _make_game_log("G281-SZ-02", "2026-12-03", "PERS-281000000001", "合成鹏城锋线甲", home_away="AWAY", points=21),
        _make_game_log("G281-SZ-03", "2026-12-06", "PERS-281000000001", "合成鹏城锋线甲", opponent="辽宁本钢", opponent_org_id=LN_ORG, points=27),
        # P2 plays G1, G2, G3, misses G4, G5 due to 12-07 injury, returns G6 on 2026-12-14 with minutes=26 > 0!
        _make_game_log("G281-SZ-01", "2026-12-01", "PERS-281000000002", "合成鹏城后卫乙", points=16),
        _make_game_log("G281-SZ-02", "2026-12-03", "PERS-281000000002", "合成鹏城后卫乙", home_away="AWAY", points=18),
        _make_game_log("G281-SZ-03", "2026-12-06", "PERS-281000000002", "合成鹏城后卫乙", opponent="辽宁本钢", opponent_org_id=LN_ORG, points=15),
        _make_game_log("G281-SZ-06", "2026-12-14", "PERS-281000000002", "合成鹏城后卫乙", home_away="AWAY", minutes=26, points=19),
        # P3 plays G1..G3, misses G4 (12-09), RETURNED_TO_PLAY 12-11, plays G5 (12-12), DNP G6 (12-14, 1 missed game)
        _make_game_log("G281-SZ-01", "2026-12-01", "PERS-281000000003", "合成鹏城内线丙", points=14),
        _make_game_log("G281-SZ-02", "2026-12-03", "PERS-281000000003", "合成鹏城内线丙", home_away="AWAY", points=12),
        _make_game_log("G281-SZ-03", "2026-12-06", "PERS-281000000003", "合成鹏城内线丙", opponent="辽宁本钢", opponent_org_id=LN_ORG, points=16),
        _make_game_log("G281-SZ-05", "2026-12-12", "PERS-281000000003", "合成鹏城内线丙", minutes=28, points=15),
        # P4 joins 2026-12-10, plays G5 (12-12) and G6 (12-14)
        _make_game_log("G281-SZ-05", "2026-12-12", "PERS-281000000004", "合成中途加盟丁", minutes=24, points=13),
        _make_game_log("G281-SZ-06", "2026-12-14", "PERS-281000000004", "合成中途加盟丁", home_away="AWAY", minutes=29, points=17),
        # P5 (<18 youth) has 0 games played
    ]
    _write_jsonl(batch_dir / "game_logs" / "game_logs.jsonl", game_logs)

    season_stats = [
        {
            "person_uid": "PERS-281000000001",
            "player_name": "合成鹏城锋线甲",
            "club": "深圳马可波罗",
            "organization_id": SZ_ORG,
            "team_id": SZ_ORG,
            "competition": "CBA",
            "season": SEASON_2627,
            "competition_phase": "REGULAR",
            "scope": "WHOLE_SEASON",
            "games_played": 3,
            "games_started": 3,
            "points_per_game": 24.0,
            "rebounds_per_game": 6.0,
            "assists_per_game": 4.0,
            "points_total": 72,
            "field_goals_made": 24,
            "field_goals_attempted": 45,
            "three_point_made": 9,
            "three_point_attempted": 21,
            "rim_fgm": 10,
            "rim_fga": 14,
            "mid_fgm": 5,
            "mid_fga": 10,
            "career_coverage_mode": "FULL_CBA_CAREER",
            "visibility": "public_safe",
        },
        {
            "person_uid": "PERS-281000000002",
            "player_name": "合成鹏城后卫乙",
            "club": "深圳马可波罗",
            "organization_id": SZ_ORG,
            "team_id": SZ_ORG,
            "competition": "CBA",
            "season": SEASON_2627,
            "competition_phase": "REGULAR",
            "scope": "WHOLE_SEASON",
            "games_played": 4,
            "games_started": 4,
            "points_per_game": 17.0,
            "rebounds_per_game": 6.0,
            "assists_per_game": 4.0,
            "points_total": 68,
            "field_goals_made": 32,
            "field_goals_attempted": 60,
            "three_point_made": 12,
            "three_point_attempted": 28,
            "rim_fgm": 12,
            "rim_fga": 18,
            "mid_fgm": 8,
            "mid_fga": 14,
            "visibility": "public_safe",
        },
    ]
    _write_json(batch_dir / "career_stats.json", {"schema": "cba-kb.career-stats.v1", "season_stats": season_stats})

    # Snapshot extension: injury_availability_events.jsonl (includes unbound orphan row WITHOUT person_uid!)
    injury_rows: List[Dict[str, Any]] = [
        {
            "event_id": "INJ-281-P1-SEASON-OUT",
            "person_uid": "PERS-281000000001",
            "player_name": "合成鹏城锋线甲",
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-07",
            "availability_code": "SEASON_ENDING_OUT",
            "epistemic_basis": "CLUB_OFFICIAL_ANNOUNCEMENT",
            "authority_tier": "A",
            "source_url": "https://weibo.com/shenzhenclub/inj281p1",
            "raw_sha256": ev_sha_2,
            "summary_zh": "深圳俱乐部官方通报：合成鹏城锋线甲因韧带手术本赛季报销。",
        },
        {
            "event_id": "INJ-281-P2-OUT-WEEKS",
            "person_uid": "PERS-281000000002",
            "player_name": "合成鹏城后卫乙",
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-07",
            "availability_code": "OUT_WEEKS",
            "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
            "authority_tier": "A",
            "source_url": "https://www.cbaleague.com/injury/inj281p2",
            "raw_sha256": ev_sha_1,
            "summary_zh": "CBA官方伤情报告：合成鹏城后卫乙脚踝扭伤预计康复两周。",
        },
        {
            "event_id": "INJ-281-P3-D2D",
            "person_uid": "PERS-281000000003",
            "player_name": "合成鹏城内线丙",
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-08",
            "availability_code": "DAY_TO_DAY",
            "epistemic_basis": "COACH_OR_PRESS_STATEMENT",
            "authority_tier": "B",
            "source_url": "https://sports.req281.test/press/inj281p3-d2d",
            "raw_sha256": ev_sha_2,
            "summary_zh": "赛后发布会主帅表示合成鹏城内线丙膝部不适进入每日观察。",
        },
        {
            "event_id": "INJ-281-P3-RTP",
            "person_uid": "PERS-281000000003",
            "player_name": "合成鹏城内线丙",
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-11",
            "availability_code": "RETURNED_TO_PLAY",
            "epistemic_basis": "TIER_AB_MEDIA_REPORT",
            "authority_tier": "B",
            "source_url": "https://sports.req281.test/news/inj281p3-rtp",
            "raw_sha256": ev_sha_2,
            "summary_zh": "权威媒体报道合成鹏城内线丙已跟队合练迎来伤愈复出。",
        },
        # Orphan row omitting person_uid completely (must NEVER raise KeyError!)
        {
            "event_id": "INJ-281-ORPHAN-UNBOUND",
            "player_name": "未建档历史测试球员",
            "organization_id": GD_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-05",
            "availability_code": "DAY_TO_DAY",
            "epistemic_basis": "TIER_AB_MEDIA_REPORT",
            "authority_tier": "B",
            "source_url": "https://sports.req281.test/news/orphan",
            "raw_sha256": ev_sha_2,
            "summary_zh": "未绑定人物ID的伤情记录不得触发KeyError崩溃。",
        },
    ]
    if extra_injury_events:
        injury_rows.extend(extra_injury_events)
    _write_jsonl(batch_dir / "injury_availability_events.jsonl", injury_rows)

    if include_official_events:
        # Fuse OFFICIAL_INJURY_REPORT + DISCIPLINARY_SUSPENSION from official_events.jsonl,
        # including duplicate event_id INJ-281-P2-OUT-WEEKS to prove deterministic deduplication by event_id!
        _write_jsonl(
            batch_dir / "official_events.jsonl",
            [
                {
                    "schema": "cba-kb.official-event.v1",
                    "event_id": "INJ-281-P2-OUT-WEEKS",
                    "revision_id": "rev-1",
                    "event_domain": "OFFICIAL_INJURY_REPORT",
                    "season": SEASON_2627,
                    "occurred_date": "2026-12-07",
                    "known_time": "2026-12-07T12:00:00Z",
                    "title": "CBA联赛官方伤情报告（第15轮）",
                    "summary": "CBA官方伤情报告：合成鹏城后卫乙脚踝扭伤预计康复两周。",
                    "source_url": "https://www.cbaleague.com/injury/inj281p2",
                    "raw_sha256": ev_sha_1,
                    "person_uids": ["PERS-281000000002"],
                    "organization_ids": [SZ_ORG],
                    "status": "ACTIVE",
                    "visibility": "public_safe",
                    "rights": {"public_export_allowed": True},
                },
                {
                    "schema": "cba-kb.official-event.v1",
                    "event_id": "OFF-281-P1-EARLIER-SUSP",
                    "revision_id": "rev-1",
                    "event_domain": "DISCIPLINARY_SUSPENSION",
                    "season": SEASON_2627,
                    "occurred_date": "2026-11-25",
                    "known_time": "2026-11-25T12:00:00Z",
                    "title": "CBA联赛纪律处罚函",
                    "summary": "合成鹏城锋线甲因技术犯规累计停赛1场（已于12月1日前执行完毕）。",
                    "source_url": "https://www.cbaleague.com/discipline/off281p1",
                    "raw_sha256": ev_sha_1,
                    "person_uids": ["PERS-281000000001"],
                    "organization_ids": [SZ_ORG],
                    "status": "ACTIVE",
                    "visibility": "public_safe",
                    "rights": {"public_export_allowed": True},
                },
            ],
        )

    _write_jsonl(
        batch_dir / "physical_combine_metrics.jsonl",
        [
            {
                "person_uid": "PERS-281000000001",
                "season": SEASON_2627,
                "wingspan_cm": 212.5,
                "standing_reach_cm": 266.0,
                "vertical_jump_cm": 87.0,
                "visibility": "internal_full",
                "source_url": "https://internal.req281.test/combine/001",
            }
        ],
    )

    _write_jsonl(
        batch_dir / "ruleset_versions.jsonl",
        [
            {
                "ruleset_id": "RS-CBA_5V5-2627",
                "ruleset_version": "CBA_5V5_2026_2027_v1",
                "season": SEASON_2627,
                "is_primary_cba_ruleset": True,
                "known_time": "2026-09-01T00:00:00Z",
                "effective_from": "2026-09-01",
                "raw_sha256": ev_sha_1,
                "title": "2026-2027赛季CBA联赛竞赛规程",
                "applicable_domains": ["CBA_5V5"],
            }
        ],
    )

    _write_json(
        batch_dir / "source_health.json",
        {
            "schema": "cba-kb.source-health.v1",
            "observed_until": "2026-12-14T22:00:00+08:00",
            **({"collector_version": collector_version} if collector_version is not None else {}),
            "domain_slo": {
                "domains": {
                    "games": {"row_count": 6, "row_delta": 1, "zero_growth_days": 0},
                    "injury_availability_events": {"row_count": len(injury_rows), "row_delta": len(injury_rows), "zero_growth_days": 0},
                },
                "shenzhen_orthogonal_net_7d": 4,
                "media_orthogonal_net_7d": 15,
                "distinct_media_sources_7d": 6,
                "slo_warnings": [],
            },
        },
    )
    _write_json(
        batch_dir / "domain_coverage.json",
        _domain_coverage_payload("2026-12-14T22:00:00+08:00", injury_count=len(injury_rows)),
    )
    _write_manifest(batch_dir)
    return batch_dir


# ---------------------------------------------------------------------------
# T281-01: Pre-split modules, ceilings, version/MCP/GC/blue-green hygiene (E3)
# ---------------------------------------------------------------------------
def test_req281_t01_presplit_ceilings_version_mcp_gc_and_bluegreen_hygiene(tmp_path: Path) -> None:
    # 1) Mandatory pre-split modules exist, import cleanly, and keep parent modules slimmed
    avail_path = SRC_PKG / "mcp_domains" / "availability_and_injuries.py"
    opt_dom_path = SRC_PKG / "mcp_domains" / "dataset_optional_domains.py"
    assert avail_path.is_file(), "Must pre-split src/cba_kb/mcp_domains/availability_and_injuries.py"
    assert opt_dom_path.is_file(), "Must pre-split src/cba_kb/mcp_domains/dataset_optional_domains.py"

    avail_mod = importlib.import_module("cba_kb.mcp_domains.availability_and_injuries")
    opt_mod = importlib.import_module("cba_kb.mcp_domains.dataset_optional_domains")
    assert hasattr(avail_mod, "fuse_injury_and_official_events")
    assert hasattr(opt_mod, "extract_optional_domain_rows")

    # Line ceilings & T2 forbidden filename checks
    for p in sorted((SRC_PKG / "refresh_stages").glob("*.py")):
        lines = len(p.read_text(encoding="utf-8").splitlines())
        assert lines <= 1500, f"{p.name} exceeds 1,500-line ceiling ({lines})"
        assert not p.name.startswith("drive"), f"Forbidden drive* filename: {p.name}"
        assert not any(sub in p.name for sub in _T2_FORBIDDEN_SUBSTRINGS), f"Forbidden substring in {p.name}"

    for p in sorted((SRC_PKG / "mcp_domains").glob("*.py")):
        lines = len(p.read_text(encoding="utf-8").splitlines())
        assert lines <= 1200, f"{p.name} exceeds 1,200-line ceiling ({lines})"
        assert not p.name.startswith("drive"), f"Forbidden drive* filename: {p.name}"
        assert not any(sub in p.name for sub in _T2_FORBIDDEN_SUBSTRINGS), f"Forbidden substring in {p.name}"

    assert len((SRC_PKG / "mcp_domains" / "analytics_and_packs.py").read_text(encoding="utf-8").splitlines()) <= 1020
    assert len((SRC_PKG / "mcp_domains" / "dataset.py").read_text(encoding="utf-8").splitlines()) <= 1000
    assert len((SRC_PKG / "instance_refresh.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "mcp_tools.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert mcp_tools.KnowledgeDataset is dataset_mod.KnowledgeDataset
    assert len(TIERED_TOOL_DEFINITIONS) == 15

    # 2) Version 2.8.1 consistency, 100% stdlib, and dynamic MCP initialize serverInfo.version
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"].get("dependencies", []) == []
    assert pyproject["project"]["version"] == cba_kb.__version__
    assert _ver_tuple(cba_kb.__version__) >= (2, 8, 1)

    seed_dir = _init_seed(tmp_path / "seed")
    batch_no_rel = _build_req281_batch(tmp_path / "batch_no_rel", release_id="", collector_version=None)
    key_file = tmp_path / "shard_attestation.key"
    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(b"k" * 32)

    out_gen1 = tmp_path / "runtime" / "engine_gen_20261216_01"
    (tmp_path / "runtime").mkdir(parents=True, exist_ok=True)
    rc = cli.main(
        [
            "refresh-instance-shards",
            "--instance-dir",
            str(batch_no_rel),
            "--history-dir",
            str(seed_dir),
            "--output-dir",
            str(out_gen1),
            "--allow-synthetic-stubs",
            "--no-single-bundle",
            "--attestation-key-file",
            str(key_file),
        ]
    )
    assert rc == 0
    rec1 = json.loads((out_gen1 / "refresh_receipt.json").read_text(encoding="utf-8"))
    assert rec1["release_id"] == f"v{cba_kb.__version__}", f"Expected release_id fallback v{cba_kb.__version__}, got {rec1['release_id']}"

    # Pass 2 no-op short-circuit also preserves release_id fallback (never 'unknown')
    out_gen2 = tmp_path / "runtime" / "engine_gen_20261216_02"
    res2 = instance_refresh.refresh_instance_shards(
        batch_no_rel,
        out_gen2,
        history_dirs=[seed_dir],
        previous_output_dir=out_gen1,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
        attestation_key_file=key_file,
    )
    assert res2["release_id"] == f"v{cba_kb.__version__}"

    # Verify shard attestation key binding & MCP initialize serverInfo.version
    os.environ["CBA_KB_SHARD_ATTESTATION_KEY_FILE"] = str(key_file)
    try:
        ds = KnowledgeDataset.from_sharded_dir(out_gen1 / "shards")
    finally:
        os.environ.pop("CBA_KB_SHARD_ATTESTATION_KEY_FILE", None)
    assert ds.instance_attested is True

    server = TieredKnowledgeMCPServer(ds)
    assert server.server_version == cba_kb.__version__
    init_resp = server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "agt-probe", "version": "0.5.0"},
            },
        }
    )
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["version"] == cba_kb.__version__

    # 3) runtime_gc.py recognizes both engine_gen_* and v*_refresh_out (plus .bak_*), protecting engine_current symlink
    rt_dir = tmp_path / "gc_runtime"
    rt_dir.mkdir(parents=True, exist_ok=True)
    (rt_dir / "approved").mkdir()
    for idx_g, gname in enumerate(
        (
            "v280_legacy_refresh_out",
            "engine_gen_20261216_01",
            "engine_gen_20261216_02",
            "engine_gen_20261216_03",
        )
    ):
        gdir = rt_dir / gname
        (gdir / "staging").mkdir(parents=True)
        ts_val = f"2026-12-16T0{idx_g + 1}:00:00Z"
        _write_json(gdir / "refresh_receipt.json", {"generated_at": ts_val, "release_id": f"v{cba_kb.__version__}"})
        _write_json(
            gdir / "staging" / "operational_checkpoint.json",
            {"refreshed_at": ts_val, "observed_until": ts_val, "freshness": {"checked_at": ts_val}},
        )
        _write_json(gdir / "changes_ledger.json", {"generation_id": f"gen-{idx_g}"})
    bak_dir = rt_dir / "engine_gen_20261215_00.bak_old"
    bak_dir.mkdir()
    os.symlink("engine_gen_20261216_03", rt_dir / "engine_current")

    gc_report = runtime_gc.prune_instance_runtime(
        rt_dir,
        keep_generations=2,
        keep_backups=0,
        apply=True,
    )
    by_name = {e["name"]: e for e in gc_report["entries"]}
    assert by_name["engine_current"]["action"] == "PROTECTED"
    assert by_name["engine_gen_20261216_03"]["action"] == "PROTECTED"
    assert (rt_dir / "engine_gen_20261216_03").is_dir()
    # Of the remaining 3 non-symlinked valid generations (02, 01, v280_legacy), keep_generations=2 keeps 02 & 01 (or ledger predecessor) and prunes oldest
    assert by_name["v280_legacy_refresh_out"]["action"] == "DELETED"
    assert not (rt_dir / "v280_legacy_refresh_out").exists()
    assert by_name["engine_gen_20261215_00.bak_old"]["action"] == "DELETED"
    assert not bak_dir.exists()

    # 4) deploy/oracle/cba-kb-engine-refresh.service out-of-place blue-green cutover + key + GC
    svc_text = (REPO_ROOT / "deploy" / "oracle" / "cba-kb-engine-refresh.service").read_text(encoding="utf-8")
    assert "--attestation-key-file /etc/cba-kb/shard_attestation.key" in svc_text
    assert "ln -sfn" in svc_text
    assert "/opt/cba-kb/instance/runtime/engine_current" in svc_text
    assert "/internal/reload-shards" in svc_text
    assert "/healthz" in svc_text
    assert "prune-instance-runtime" in svc_text
    assert "--keep-generations 3" in svc_text
    assert "--apply" in svc_text
    # Ensure it does NOT write in-place to --output-dir "$OUTPUT_DIR" where OUTPUT_DIR=engine_current
    assert '--previous-output-dir "$OUTPUT_DIR" \\\n    --output-dir "$OUTPUT_DIR"' not in svc_text


# ---------------------------------------------------------------------------
# T281-02: ENG-281-E1 deterministic availability & consecutive absence audit
# ---------------------------------------------------------------------------
def test_req281_t02_deterministic_availability_consecutive_absence_and_superseded_clearance(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req281_batch(tmp_path / "batch")
    out_dir = tmp_path / "out"
    instance_refresh.refresh_instance_shards(
        batch_dir,
        out_dir,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    server = TieredKnowledgeMCPServer(ds)

    # Scenario 1: P1 — played G1..G3 (12-01..12-06), missed G4..G6 (3 games), active SEASON_ENDING_OUT
    f_p1 = _call_jsonrpc(server, "get_player_form", {"person_uid": "PERS-281000000001", "season": SEASON_2627})
    av_p1 = f_p1["availability_status"]
    assert tuple(av_p1.keys()) == AVAILABILITY_REQUIRED_KEYS or set(av_p1.keys()) == set(AVAILABILITY_REQUIRED_KEYS)
    for req_k in AVAILABILITY_REQUIRED_KEYS:
        assert req_k in av_p1, f"Missing required Wire v3.3.0 key {req_k}"
    assert av_p1["team_completed_games"] == 6
    assert av_p1["player_games_played"] == 3
    assert av_p1["last_played_game_id"] == "G281-SZ-03"
    assert av_p1["last_played_game_date"] == "2026-12-06"
    assert av_p1["days_since_last_game"] == 8
    assert av_p1["consecutive_team_games_missed"] == 3
    assert av_p1["rolling_window_start_date"] == "2026-12-01"
    assert av_p1["rolling_window_end_date"] == "2026-12-06"
    assert av_p1["absence_flag"] == "LONG_ABSENCE_WARNING"
    assert av_p1["active_injury_status"] == "SEASON_ENDING_OUT"
    assert av_p1["active_injury_epistemic_basis"] == "CLUB_OFFICIAL_ANNOUNCEMENT"

    long_abs_flags = [fl for fl in f_p1["form_inflection_flags"] if fl.get("flag_type") == "LONG_ABSENCE_WARNING"]
    assert len(long_abs_flags) == 1
    la_claims = {c["metric"]: c["value"] for c in long_abs_flags[0]["claims"]}
    assert la_claims.get("consecutive_team_games_missed") == 3

    # Scenario 2: P2 — injured 12-07 (OUT_WEEKS), returned in G6 on 2026-12-14 (minutes=26 > 0)
    # Must preserve integer 0 for days_since_last_game AND auto-clear injury as SUPERSEDED_BY_APPEARANCE!
    f_p2 = _call_jsonrpc(
        server,
        "get_player_form",
        {"person_uid": "PERS-281000000002", "season": SEASON_2627, "as_of": "2026-12-14"},
    )
    av_p2 = f_p2["availability_status"]
    assert av_p2["team_completed_games"] == 6
    assert av_p2["player_games_played"] == 4
    assert av_p2["last_played_game_id"] == "G281-SZ-06"
    assert av_p2["last_played_game_date"] == "2026-12-14"
    assert av_p2["days_since_last_game"] == 0 and isinstance(av_p2["days_since_last_game"], int)
    assert av_p2["consecutive_team_games_missed"] == 0
    assert av_p2["absence_flag"] == "NONE"
    assert av_p2["active_injury_status"] is None
    assert av_p2["active_injury_epistemic_basis"] is None

    pack_p2 = _call_jsonrpc(server, "get_research_pack", {"subject": "PERS-281000000002", "season": SEASON_2627})
    assert pack_p2["availability_status"]["active_injury_status"] is None
    assert pack_p2["availability_status"]["days_since_last_game"] == 0
    p2_inj_list = pack_p2["injury_events"]
    assert len(p2_inj_list) == 1  # Deduped across injury_availability_events.jsonl & official_events.jsonl!
    assert p2_inj_list[0]["resolution_status"] == "SUPERSEDED_BY_APPEARANCE"

    # Scenario 3: P3 — RETURNED_TO_PLAY on 12-11 clears 12-08 DAY_TO_DAY; DNP in G6 (1 missed) -> RECENT_DNP, None injury
    f_p3 = _call_jsonrpc(server, "get_player_form", {"person_uid": "PERS-281000000003", "season": SEASON_2627})
    av_p3 = f_p3["availability_status"]
    assert av_p3["consecutive_team_games_missed"] == 1
    assert av_p3["days_since_last_game"] == 2
    assert av_p3["absence_flag"] == "RECENT_DNP"
    assert av_p3["active_injury_status"] is None
    assert av_p3["active_injury_epistemic_basis"] is None

    # Scenario 4: P4 — mid-season joiner on 2026-12-10; pre-join G1..G4 NOT counted as missed!
    f_p4 = _call_jsonrpc(server, "get_player_form", {"person_uid": "PERS-281000000004", "season": SEASON_2627})
    av_p4 = f_p4["availability_status"]
    assert av_p4["team_completed_games"] == 2
    assert av_p4["player_games_played"] == 2
    assert av_p4["consecutive_team_games_missed"] == 0
    assert av_p4["absence_flag"] == "NONE"

    # Also check P4 at causal as_of="2026-12-11" (after join 12-10, before G5 12-12): 0 post-join club games!
    f_p4_predebut = _call_jsonrpc(
        server,
        "get_player_form",
        {"person_uid": "PERS-281000000004", "season": SEASON_2627, "as_of": "2026-12-11"},
    )
    assert f_p4_predebut["availability_status"]["team_completed_games"] == 0
    assert f_p4_predebut["availability_status"]["consecutive_team_games_missed"] == 0
    assert f_p4_predebut["availability_status"]["absence_flag"] == "NONE"

    # Scenario 5: P5 — < 18 youth player with 0 appearances all season across 6 club games
    f_p5 = _call_jsonrpc(server, "get_player_form", {"person_uid": "PERS-281000000005", "season": SEASON_2627})
    av_p5 = f_p5["availability_status"]
    assert av_p5["team_completed_games"] == 6
    assert av_p5["player_games_played"] == 0
    assert av_p5["last_played_game_id"] is None
    assert av_p5["last_played_game_date"] is None
    assert av_p5["days_since_last_game"] is None
    assert av_p5["consecutive_team_games_missed"] == 6
    assert av_p5["rolling_window_start_date"] is None
    assert av_p5["rolling_window_end_date"] is None
    assert av_p5["absence_flag"] == "LONG_ABSENCE_WARNING"
    assert av_p5["active_injury_status"] is None
    assert av_p5["active_injury_epistemic_basis"] is None
    assert any(fl.get("flag_type") == "LONG_ABSENCE_WARNING" for fl in f_p5["form_inflection_flags"])

    # Direct unit call to compute_player_form also emits availability_status cleanly
    direct_form = compute_player_form(
        "PERS-281000000001",
        game_logs=ds.game_logs,
        match_results=ds.match_results,
        organizations=ds.organizations,
        season=SEASON_2627,
        as_of="2026-12-14",
    )
    assert "availability_status" in direct_form
    assert set(direct_form["availability_status"].keys()) == set(AVAILABILITY_REQUIRED_KEYS)
    assert direct_form["availability_status"]["consecutive_team_games_missed"] == 3


# ---------------------------------------------------------------------------
# T281-03: ENG-281-E2 3-way homologous timeline, SQLite, memory fallback & guardrails
# ---------------------------------------------------------------------------
def test_req281_t03_three_way_homologous_injury_timeline_sqlite_memory_fallback_and_guardrails(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req281_batch(tmp_path / "batch")
    out_dir = tmp_path / "out"
    receipt = instance_refresh.refresh_instance_shards(
        batch_dir,
        out_dir,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        build_single_bundle=True,
    )
    assert receipt["semantic_invariants_passed"] is True
    assert receipt["semantic_invariant_violations"] == 0
    assert receipt["unsupported_domains"] == []

    # 1) Read-only SQLite table injury_availability_events + zero -wal/-shm + zero in *.tar.gz
    sq_path = out_dir / "runtime_index.sqlite3"
    assert sq_path.is_file()
    for bad_sidecar in list(out_dir.rglob("*-wal")) + list(out_dir.rglob("*-shm")):
        pytest.fail(f"Forbidden SQLite sidecar present: {bad_sidecar}")

    for tgz in list((out_dir / "shards").glob("*.tar.gz")) + [out_dir / "instance_bundle.tar.gz"]:
        assert tgz.is_file()
        with gzip.GzipFile(fileobj=io.BytesIO(tgz.read_bytes()), mode="rb") as gz:
            with tarfile.open(fileobj=gz, mode="r|") as tf:
                for m in tf:
                    low = m.name.lower()
                    assert not low.endswith((".sqlite3", "-wal", "-shm")), f"Forbidden SQLite member in {tgz.name}: {m.name}"

    conn = sqlite3.connect(f"file:{sq_path}?mode=ro", uri=True)
    try:
        jm = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(jm).lower() == "delete"
        rows_p1 = conn.execute(
            "SELECT event_id, availability_code, epistemic_basis FROM injury_availability_events WHERE person_uid = ? ORDER BY event_date DESC, event_id ASC",
            ("PERS-281000000001",),
        ).fetchall()
        # Both INJ-281-P1-SEASON-OUT (from injury_availability_events.jsonl) and OFF-281-P1-EARLIER-SUSP (from official_events.jsonl) fused!
        assert [r[0] for r in rows_p1] == ["INJ-281-P1-SEASON-OUT", "OFF-281-P1-EARLIER-SUSP"]

        # Duplicate event_id INJ-281-P2-OUT-WEEKS across both files is deduplicated to 1 row
        cnt_p2 = conn.execute(
            "SELECT COUNT(*) FROM injury_availability_events WHERE event_id = ?",
            ("INJ-281-P2-OUT-WEEKS",),
        ).fetchone()[0]
        assert cnt_p2 == 1
    finally:
        conn.close()

    # 2) Dual-path exposure & claims_whitelist in SQLite-backed sharded MCP
    ds_sq = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    assert ds_sq._runtime_sqlite_path is not None
    server_sq = TieredKnowledgeMCPServer(ds_sq)

    pack_p1 = _call_jsonrpc(server_sq, "get_research_pack", {"subject": "PERS-281000000001", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    for k in EXPECTED_CONTRACT_V3_3["engine_mcp_contract_v3_3"]["research_pack_v3_3_additions"]:
        assert k in pack_p1, f"Missing top-level research_pack v3.3 key: {k}"
    assert pack_p1["injury_events"] == pack_p1["event_timeline"]["injury_events"]
    assert [e["event_id"] for e in pack_p1["injury_events"]] == ["INJ-281-P1-SEASON-OUT", "OFF-281-P1-EARLIER-SUSP"]
    assert all(e.get("mutates_registration_status") is False for e in pack_p1["injury_events"])

    # Verify claims_whitelist OFFICIAL_AVAILABILITY_AUDIT registration (including days_since_last_game == 0 for P2!)
    avail_claims_p1 = {
        c["metric"]: c["value"]
        for c in pack_p1["claims_whitelist"]
        if c.get("source_kind") == "OFFICIAL_AVAILABILITY_AUDIT"
    }
    assert avail_claims_p1 == {
        "team_completed_games": 6,
        "player_games_played": 3,
        "days_since_last_game": 8,
        "consecutive_team_games_missed": 3,
    }

    pack_p2 = _call_jsonrpc(server_sq, "get_research_pack", {"subject": "PERS-281000000002", "season": SEASON_2627}, auth_context=MEDIA_AUTH)
    avail_claims_p2 = {
        c["metric"]: c["value"]
        for c in pack_p2["claims_whitelist"]
        if c.get("source_kind") == "OFFICIAL_AVAILABILITY_AUDIT"
    }
    assert avail_claims_p2["days_since_last_game"] == 0

    dossier_p1 = _call_jsonrpc(server_sq, "get_person_dossier", {"person_uid": "PERS-281000000001"}, auth_context=PUBLIC_AUTH)
    assert dossier_p1["availability_status"] == pack_p1["availability_status"]
    assert dossier_p1["injury_events"] == pack_p1["injury_events"]
    assert dossier_p1["event_timeline"]["injury_events"] == pack_p1["injury_events"]

    # 3) Pure-memory fallback (no .sqlite3) strictly identical to SQLite-backed sharded MCP
    ds_mem = KnowledgeDataset.from_data_dir(out_dir / "staging")
    assert ds_mem._runtime_sqlite_path is None
    server_mem = TieredKnowledgeMCPServer(ds_mem)
    pack_p1_mem = _call_jsonrpc(server_mem, "get_research_pack", {"subject": "PERS-281000000001", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    dossier_p1_mem = _call_jsonrpc(server_mem, "get_person_dossier", {"person_uid": "PERS-281000000001"}, auth_context=PUBLIC_AUTH)
    assert pack_p1_mem["availability_status"] == pack_p1["availability_status"]
    assert pack_p1_mem["injury_events"] == pack_p1["injury_events"]
    assert dossier_p1_mem["availability_status"] == dossier_p1["availability_status"]
    assert dossier_p1_mem["injury_events"] == dossier_p1["injury_events"]

    # 4) 3-way homology: HTML <-> PPV <-> MCP, mutates_registration_status == False, Youth <18 equality & INV-17
    ppv = json.loads((out_dir / "published_projection_view.json").read_text(encoding="utf-8"))
    ppv_by_uid = {p["person_uid"]: p for p in ppv["persons"]}
    assert [e["event_id"] for e in ppv_by_uid["PERS-281000000001"]["injury_events"]] == [
        "INJ-281-P1-SEASON-OUT",
        "OFF-281-P1-EARLIER-SUSP",
    ]
    p1_html = (out_dir / "public_site" / "persons" / "pers-281000000001.html").read_text(encoding="utf-8")
    assert "赛季报销" in p1_html
    assert "SEASON_ENDING_OUT" not in p1_html  # Zero bare English enum leak in public HTML

    # Registration status NEVER mutated by SEASON_ENDING_OUT
    roster_sz = _call_jsonrpc(server_sq, "get_club_roster", {"club": SZ_ORG, "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    dom_by_uid = {r.get("person_uid"): r for r in roster_sz.get("active_domestic", [])}
    assert "PERS-281000000001" in dom_by_uid
    assert dom_by_uid["PERS-281000000001"].get("registration_status_raw") == "注册完成"

    # Youth < 18 exact YYYY-MM-DD birth_date preserved across PPV, HTML & MCP
    assert ppv_by_uid["PERS-281000000005"]["birth_date"] == "2009-05-19"
    p5_html = (out_dir / "public_site" / "persons" / "pers-281000000005.html").read_text(encoding="utf-8")
    assert "2009-05-19" in p5_html
    pack_p5 = _call_jsonrpc(server_sq, "get_research_pack", {"subject": "PERS-281000000005"}, auth_context=PUBLIC_AUTH)
    assert pack_p5["entity_profile"]["birth_date"] == "2009-05-19"

    # INV-17: 0 combine metrics in public & club_media, available in club_scout
    assert "physical_combine_metrics" not in pack_p1["entity_profile"]
    assert "physical_combine_metrics" not in pack_p2["entity_profile"]
    pack_p1_scout = _call_jsonrpc(server_sq, "get_research_pack", {"subject": "PERS-281000000001"}, auth_context=SCOUT_AUTH)
    assert len(pack_p1_scout["entity_profile"]["physical_combine_metrics"]) == 1


# ---------------------------------------------------------------------------
# T281-04: Per-person dirty_cache rebuild on injury_availability_events delta
# ---------------------------------------------------------------------------
def test_req281_t04_dirty_cache_incremental_rebuild_on_injury_event_change(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed")
    batch_1 = _build_req281_batch(tmp_path / "batch_1")
    out_1 = tmp_path / "out_1"
    instance_refresh.refresh_instance_shards(
        batch_1,
        out_1,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )
    hashes_1 = json.loads((out_1 / "person_dirty_hashes.json").read_text(encoding="utf-8"))["hashes"]

    # Pass 2 with identical inputs + slightly bumped batch_2 copy -> dirty hashes identical, HTML reused
    batch_2 = _build_req281_batch(tmp_path / "batch_2")
    out_2 = tmp_path / "out_2"
    rec_2 = instance_refresh.refresh_instance_shards(
        batch_2,
        out_2,
        history_dirs=[seed_dir],
        previous_output_dir=out_1,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )
    hashes_2 = json.loads((out_2 / "person_dirty_hashes.json").read_text(encoding="utf-8"))["hashes"]
    assert hashes_2 == hashes_1
    assert int(rec_2.get("dirty_cache_reused_persons") or 0) >= 4

    # Pass 3: add a brand-new OUT_WEEKS injury on 2026-12-13 ONLY for P3 (PERS-281000000003)
    ev_sha = next((batch_1 / "evidence").glob("*.txt")).stem
    batch_3 = _build_req281_batch(
        tmp_path / "batch_3",
        extra_injury_events=[
            {
                "event_id": "INJ-281-P3-NEW-RELAPSE",
                "person_uid": "PERS-281000000003",
                "player_name": "合成鹏城内线丙",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_date": "2026-12-13",
                "availability_code": "OUT_WEEKS",
                "epistemic_basis": "CLUB_OFFICIAL_ANNOUNCEMENT",
                "authority_tier": "A",
                "source_url": "https://weibo.com/shenzhenclub/inj281p3new",
                "raw_sha256": ev_sha,
                "summary_zh": "深圳俱乐部通报：合成鹏城内线丙训练拉伤预计休战三周。",
            }
        ],
    )
    out_3 = tmp_path / "out_3"
    rec_3 = instance_refresh.refresh_instance_shards(
        batch_3,
        out_3,
        history_dirs=[seed_dir],
        previous_output_dir=out_2,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )
    hashes_3 = json.loads((out_3 / "person_dirty_hashes.json").read_text(encoding="utf-8"))["hashes"]
    assert hashes_3["PERS-281000000003"] != hashes_2["PERS-281000000003"], "Injury delta MUST change person dirty hash"
    assert hashes_3["PERS-281000000001"] == hashes_2["PERS-281000000001"], "Unaffected persons keep stable dirty hash"
    assert int(rec_3.get("dirty_cache_reused_persons") or 0) >= 3

    # Verify HTML, PPV, and MCP all reflect P3's newly added injury (zero stale cache!)
    p3_html_3 = (out_3 / "public_site" / "persons" / "pers-281000000003.html").read_text(encoding="utf-8")
    assert "训练拉伤预计休战三周" in p3_html_3

    ds_3 = KnowledgeDataset.from_sharded_dir(out_3 / "shards")
    server_3 = TieredKnowledgeMCPServer(ds_3)
    pack_p3_3 = _call_jsonrpc(server_3, "get_research_pack", {"subject": "PERS-281000000003", "season": SEASON_2627})
    assert pack_p3_3["availability_status"]["active_injury_status"] == "OUT_WEEKS"
    assert pack_p3_3["availability_status"]["active_injury_epistemic_basis"] == "CLUB_OFFICIAL_ANNOUNCEMENT"


# ---------------------------------------------------------------------------
# T281-05: Wire Contract v3.3.0 byte-exact lock, validator & frozen SHA-256 locks
# ---------------------------------------------------------------------------
def test_req281_t05_cross_repo_contract_v33_byte_exact_and_frozen_files_lock(tmp_path: Path) -> None:
    # 1) All frozen contracts (v3, v3_1, v3_2) and frozen sources (drive*.py, snowball*.py) 0-byte unchanged
    for rel_path, expected_sha in FROZEN_SHA256_LOCKS.items():
        fp = REPO_ROOT / rel_path
        assert fp.is_file(), f"Frozen file missing: {rel_path}"
        actual_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
        assert actual_sha == expected_sha, f"0-byte lock violated on {rel_path}: {actual_sha} != {expected_sha}"

    # 2) cross_repo_contract_v3_3.json exists, ends with single \n, matches SHA-256 & structure
    c33_path = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_3.json"
    assert c33_path.is_file(), "docs/contracts/cross_repo_contract_v3_3.json must exist"
    raw_bytes = c33_path.read_bytes()
    assert raw_bytes.endswith(b"\n") and not raw_bytes.endswith(b"\n\n")
    assert hashlib.sha256(raw_bytes).hexdigest() == EXPECTED_CONTRACT_V3_3_SHA256
    c33 = json.loads(raw_bytes.decode("utf-8"))
    assert c33 == EXPECTED_CONTRACT_V3_3

    # 3) validate_cross_repo_contract_v3_3 positive & negative checks
    validator = getattr(rulesets_and_slo, "validate_cross_repo_contract_v3_3", None)
    assert callable(validator), "rulesets_and_slo.validate_cross_repo_contract_v3_3 must be implemented"
    assert validator(c33) == []

    bad_ver = json.loads(raw_bytes.decode("utf-8"))
    bad_ver["min_versions"]["cba-kb-engine"] = "2.8.0"
    assert len(validator(bad_ver)) >= 1

    bad_mut = json.loads(raw_bytes.decode("utf-8"))
    bad_mut["injury_availability_event_v3_3_schema"]["mutates_registration_status"] = True
    assert len(validator(bad_mut)) >= 1

    bad_keys = json.loads(raw_bytes.decode("utf-8"))
    bad_keys["engine_mcp_contract_v3_3"]["availability_status_required_keys"] = ["team_completed_games"]
    assert len(validator(bad_keys)) >= 1

    # 4) kb_status infers collector_version == "1.1.5" when v3.3 injury_availability_events present without explicit override
    seed_dir = _init_seed(tmp_path / "seed")
    batch_inferred = _build_req281_batch(tmp_path / "batch_inferred", collector_version=None)
    out_inf = tmp_path / "out_inf"
    instance_refresh.refresh_instance_shards(
        batch_inferred,
        out_inf,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )
    ds_inf = KnowledgeDataset.from_sharded_dir(out_inf / "shards")
    server_inf = TieredKnowledgeMCPServer(ds_inf)
    st_inf = _call_jsonrpc(server_inf, "kb_status", {})
    assert st_inf["engine_version"] == cba_kb.__version__
    assert st_inf["collector_version"] == "1.1.5"
