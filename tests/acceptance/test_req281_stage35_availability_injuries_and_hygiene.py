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


# ===========================================================================
# Round 2 Stage A Frozen Adversarial Counterexample Suite (P0-01..03, P1-01..06)
# ===========================================================================
import re as _r2_re
import shutil as _r2_shutil
import subprocess as _r2_subprocess


def _parse_html_availability_status(html_text: str) -> Optional[Dict[str, Any]]:
    sec_m = _r2_re.search(
        r'<section[^>]*class="[^"]*\bavailability-status\b[^"]*"[^>]*>(.*?)</section>',
        html_text,
        flags=_r2_re.DOTALL,
    )
    if not sec_m:
        return None
    sec_body = sec_m.group(1)
    parsed: Dict[str, Any] = {}
    int_keys = {
        "team_completed_games",
        "player_games_played",
        "days_since_last_game",
        "consecutive_team_games_missed",
    }
    zh_to_wire = {
        "absence_flag": {
            "正常出勤": "NONE",
            "近期缺阵（1–2场）": "RECENT_DNP",
            "连续缺阵预警（≥3场）": "LONG_ABSENCE_WARNING",
        },
        "active_injury_status": {
            "赛季报销": "SEASON_ENDING_OUT",
            "无限期伤停": "OUT_INDEFINITE",
            "阶段伤停": "OUT_WEEKS",
            "每日观察": "DAY_TO_DAY",
            "伤愈复出": "RETURNED_TO_PLAY",
        },
        "active_injury_epistemic_basis": {
            "联赛官方伤情通报": "OFFICIAL_MEDICAL_NOTICE",
            "俱乐部官方通报": "CLUB_OFFICIAL_ANNOUNCEMENT",
            "主帅/发布会声明": "COACH_OR_PRESS_STATEMENT",
            "权威媒体报道": "TIER_AB_MEDIA_REPORT",
        },
    }
    for m in _r2_re.finditer(
        r'data-field="([a-z_]+)"\s+data-is-null="(true|false)"\s+data-value="([^"]*)"',
        sec_body,
    ):
        fk, is_null, raw_v = m.group(1), m.group(2), m.group(3)
        if is_null == "true":
            parsed[fk] = None
        elif fk in int_keys:
            parsed[fk] = int(raw_v)
        elif fk in zh_to_wire:
            parsed[fk] = zh_to_wire[fk].get(raw_v, raw_v)
        else:
            parsed[fk] = raw_v
    return parsed if parsed else None


def test_req281_r2_p0_01_restricted_revoked_and_deleted_injury_zero_leak_across_html_ppv_sqlite_and_public_mcp(
    tmp_path: Path,
) -> None:
    """P0-01: Restricted visibility, per-event revoked, and deleted injury/official events MUST NOT leak to HTML, PPV, SQLite, or Public MCP."""
    seed_dir = _init_seed(tmp_path / "seed")
    key_file = tmp_path / "r2_p001_attest.key"
    key_file.write_bytes(b"k" * 32)
    os.chmod(key_file, 0o600)

    batch_dir = _build_req281_batch(tmp_path / "batch")
    ev_files = sorted((batch_dir / "evidence").glob("*.txt"))
    ev_sha_1 = ev_files[0].stem
    ev_sha_2 = ev_files[-1].stem

    canary_restricted = "CANARY_RESTRICTED_INTERNAL_MEDICAL_DETAIL_281"
    canary_meta_only = "CANARY_METADATA_LINK_ONLY_SUMMARY_281"
    canary_revoked_inj = "CANARY_REVOKED_INJURY_SUMMARY_281"
    canary_revoked_off = "CANARY_REVOKED_OFFICIAL_NOTICE_281"
    canary_deleted_inj = "CANARY_DELETED_INJURY_SUMMARY_281"
    canary_deleted_off = "CANARY_DELETED_OFFICIAL_NOTICE_281"
    all_public_forbidden_canaries = (
        canary_restricted,
        canary_meta_only,
        canary_revoked_inj,
        canary_revoked_off,
        canary_deleted_inj,
        canary_deleted_off,
    )

    existing_inj = [
        json.loads(ln)
        for ln in (batch_dir / "injury_availability_events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    existing_inj.extend(
        [
            {
                "event_id": "INJ-281-R2-RESTRICTED",
                "person_uid": "PERS-281000000004",
                "player_name": "合成中途加盟丁",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_date": "2026-12-14",
                "availability_code": "OUT_INDEFINITE",
                "epistemic_basis": "CLUB_OFFICIAL_ANNOUNCEMENT",
                "authority_tier": "A",
                "visibility": "internal_full",
                "rights": {"public_export_allowed": False},
                "usage_rights_stage": "INTERNAL_MODEL_ALLOWED",
                "source_url": "https://sports.req281.test/internal/inj-r2-rest",
                "raw_sha256": ev_sha_2,
                "summary_zh": canary_restricted,
            },
            {
                "event_id": "INJ-281-R2-META-ONLY",
                "person_uid": "PERS-281000000004",
                "player_name": "合成中途加盟丁",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_date": "2026-12-13",
                "availability_code": "DAY_TO_DAY",
                "epistemic_basis": "TIER_AB_MEDIA_REPORT",
                "authority_tier": "B",
                "visibility": "public_safe",
                "usage_rights_stage": "METADATA_LINK_ONLY",
                "source_url": "https://sports.req281.test/meta/inj-r2-meta",
                "raw_sha256": ev_sha_2,
                "summary_zh": canary_meta_only,
            },
            {
                "event_id": "INJ-281-R2-REVOKED",
                "person_uid": "PERS-281000000004",
                "player_name": "合成中途加盟丁",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_date": "2026-12-14",
                "availability_code": "SEASON_ENDING_OUT",
                "epistemic_basis": "CLUB_OFFICIAL_ANNOUNCEMENT",
                "authority_tier": "A",
                "visibility": "public_safe",
                "source_url": "https://sports.req281.test/revoked/inj-r2-rev",
                "raw_sha256": ev_sha_2,
                "summary_zh": canary_revoked_inj,
            },
            {
                "event_id": "INJ-281-R2-DELETED",
                "person_uid": "PERS-281000000004",
                "player_name": "合成中途加盟丁",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_date": "2026-12-14",
                "availability_code": "SEASON_ENDING_OUT",
                "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                "authority_tier": "A",
                "visibility": "public_safe",
                "source_url": "https://www.cbaleague.com/deleted/inj-r2-del",
                "raw_sha256": ev_sha_1,
                "summary_zh": canary_deleted_inj,
            },
        ]
    )
    _write_jsonl(batch_dir / "injury_availability_events.jsonl", existing_inj)

    existing_off = [
        json.loads(ln)
        for ln in (batch_dir / "official_events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    existing_off.extend(
        [
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R2-REVOKED",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-14",
                "known_time": "2026-12-14T10:00:00Z",
                "title": canary_revoked_off,
                "summary": canary_revoked_off,
                "source_url": "https://www.cbaleague.com/injury/off-r2-rev",
                "raw_sha256": ev_sha_1,
                "person_uids": ["PERS-281000000004"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R2-DELETED",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-14",
                "known_time": "2026-12-14T11:00:00Z",
                "title": canary_deleted_off,
                "summary": canary_deleted_off,
                "source_url": "https://www.cbaleague.com/injury/off-r2-del",
                "raw_sha256": ev_sha_1,
                "person_uids": ["PERS-281000000004"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
        ]
    )
    _write_jsonl(batch_dir / "official_events.jsonl", existing_off)

    ctrl_proof_bytes = b"REQ-281 R2 control authority proof\n"
    ctrl_proof_sha = hashlib.sha256(ctrl_proof_bytes).hexdigest()
    (batch_dir / "evidence" / f"{ctrl_proof_sha}.txt").write_bytes(ctrl_proof_bytes)
    _write_jsonl(
        batch_dir / "public_rights_revocations.jsonl",
        [
            {
                "schema": "cba-kb.public-rights-revocation.v1",
                "operation_id": "OP-REV-INJ-281-01",
                "domain": "injury_availability_events",
                "record_id": "INJ-281-R2-REVOKED",
                "organization_id": SZ_ORG,
                "channels": ["public_site", "mcp_public"],
                "operated_at": "2026-12-14T12:00:00Z",
                "source_url": "https://records.req281.test/controls/rev-inj-01",
                "raw_sha256": ctrl_proof_sha,
            },
            {
                "schema": "cba-kb.public-rights-revocation.v1",
                "operation_id": "OP-REV-OFF-281-02",
                "domain": "official_event",
                "record_id": "OFF-281-R2-REVOKED",
                "organization_id": SZ_ORG,
                "channels": ["public_site", "mcp_public"],
                "operated_at": "2026-12-14T12:00:00Z",
                "source_url": "https://records.req281.test/controls/rev-off-02",
                "raw_sha256": ctrl_proof_sha,
            },
        ],
    )
    _write_jsonl(
        batch_dir / "source_deletions.jsonl",
        [
            {
                "schema": "cba-kb.source-deletion.v1",
                "operation_id": "OP-DEL-INJ-281-01",
                "domain": "injury_availability_events",
                "record_id": "INJ-281-R2-DELETED",
                "organization_id": SZ_ORG,
                "operated_at": "2026-12-14T12:05:00Z",
                "source_url": "https://records.req281.test/controls/del-inj-01",
                "raw_sha256": ctrl_proof_sha,
            },
            {
                "schema": "cba-kb.source-deletion.v1",
                "operation_id": "OP-DEL-OFF-281-02",
                "domain": "official_event",
                "record_id": "OFF-281-R2-DELETED",
                "organization_id": SZ_ORG,
                "operated_at": "2026-12-14T12:05:00Z",
                "source_url": "https://records.req281.test/controls/del-off-02",
                "raw_sha256": ctrl_proof_sha,
            },
        ],
    )
    _write_manifest(batch_dir)

    out_dir = tmp_path / "out_p001"
    instance_refresh.refresh_instance_shards(
        batch_dir,
        out_dir,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        build_single_bundle=False,
        attestation_key_file=key_file,
    )

    # 1) Zero leak in ALL HTML files
    for hf in sorted((out_dir / "public_site").rglob("*.html")):
        htxt = hf.read_text(encoding="utf-8")
        for canary in all_public_forbidden_canaries:
            assert canary not in htxt, f"{canary} leaked into HTML {hf.name}"

    # 2) Zero leak in PPV (both root and shards/)
    for ppv_p in (out_dir / "published_projection_view.json", out_dir / "shards" / "public_projection_view.json"):
        ptxt = ppv_p.read_text(encoding="utf-8")
        for canary in all_public_forbidden_canaries:
            assert canary not in ptxt, f"{canary} leaked into PPV {ppv_p}"

    # 3) Zero leak in runtime_index.sqlite3 injury_availability_events AND raw bytes for restricted/revoked/deleted injuries
    sq_path = out_dir / "runtime_index.sqlite3"
    conn = sqlite3.connect(f"file:{sq_path}?mode=ro", uri=True)
    try:
        inj_blob = json.dumps(
            conn.execute("SELECT event_id, summary_zh, row_json FROM injury_availability_events").fetchall(),
            ensure_ascii=False,
        )
        for canary in all_public_forbidden_canaries:
            assert canary not in inj_blob, f"{canary} leaked into SQLite injury_availability_events"
    finally:
        conn.close()
    sq_raw_text = sq_path.read_bytes().decode("utf-8", errors="ignore")
    for deleted_c in (canary_deleted_inj, canary_deleted_off, canary_restricted, canary_meta_only, canary_revoked_inj):
        assert deleted_c not in sq_raw_text, f"{deleted_c} leaked into raw SQLite bytes"

    # 4) Zero leak in Public MCP (both SQLite-backed and pure-memory)
    ds_pub = KnowledgeDataset.from_sharded_dir(out_dir / "shards", attestation_key=b"k" * 32)
    srv_pub = TieredKnowledgeMCPServer(ds_pub)
    for tool_n, t_args in (
        ("get_research_pack", {"subject": "PERS-281000000004", "season": SEASON_2627}),
        ("get_person_dossier", {"person_uid": "PERS-281000000004", "season": SEASON_2627}),
        ("get_player_form", {"person_uid": "PERS-281000000004", "season": SEASON_2627}),
    ):
        resp = _call_jsonrpc(srv_pub, tool_n, t_args, auth_context=PUBLIC_AUTH)
        r_blob = json.dumps(resp, ensure_ascii=False)
        for canary in all_public_forbidden_canaries:
            assert canary not in r_blob, f"{canary} leaked into PUBLIC {tool_n}"
        assert resp["availability_status"]["active_injury_status"] is None

    # 5) Deleted rows remain purged even for SCOUT_AUTH with internal_overlay loaded
    ds_scout = KnowledgeDataset.from_sharded_dir(
        out_dir / "shards", include_internal_overlay=True, attestation_key=b"k" * 32
    )
    srv_scout = TieredKnowledgeMCPServer(ds_scout)
    scout_pack = _call_jsonrpc(
        srv_scout, "get_research_pack", {"subject": "PERS-281000000004", "season": SEASON_2627}, auth_context=SCOUT_AUTH
    )
    scout_blob = json.dumps(scout_pack, ensure_ascii=False)
    assert canary_deleted_inj not in scout_blob
    assert canary_deleted_off not in scout_blob
    assert canary_restricted in scout_blob


def test_req281_r2_p0_02_missing_epistemic_basis_never_elevated_and_disciplinary_within_wire_v33_enums(
    tmp_path: Path,
) -> None:
    """P0-02: Missing epistemic_basis/authority_tier NEVER defaults to OFFICIAL_MEDICAL_NOTICE/A; DISCIPLINARY_SUSPENSION stays inside Wire v3.3 enums."""
    allowed_codes = set(EXPECTED_CONTRACT_V3_3["injury_availability_event_v3_3_schema"]["availability_codes"])
    allowed_bases = set(EXPECTED_CONTRACT_V3_3["injury_availability_event_v3_3_schema"]["epistemic_bases"])
    allowed_tiers = set(EXPECTED_CONTRACT_V3_3["injury_availability_event_v3_3_schema"]["authority_tiers"])

    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req281_batch(
        tmp_path / "batch",
        extra_injury_events=[
            {
                "event_id": "INJ-281-R2-MISSING-BASIS",
                "person_uid": "PERS-281000000005",
                "player_name": "合成青年新星戊",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_date": "2026-12-13",
                "availability_code": "DAY_TO_DAY",
                # epistemic_basis and authority_tier intentionally omitted!
                "source_url": "https://sports.req281.test/blog/unattributed",
                "summary_zh": "媒体传闻年轻球员轻微崴脚。",
            },
            {
                "event_id": "INJ-281-R2-MISMATCHED-TIERB-OFFICIAL",
                "person_uid": "PERS-281000000005",
                "player_name": "合成青年新星戊",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_date": "2026-12-12",
                "availability_code": "OUT_WEEKS",
                "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                "authority_tier": "B",
                "source_url": "https://sports.req281.test/blog/claiming-official",
                "summary_zh": "B级自媒体伪称官方医疗通报。",
            },
        ],
    )
    out_dir = tmp_path / "out_p002"
    instance_refresh.refresh_instance_shards(
        batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False, build_single_bundle=False
    )

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    srv = TieredKnowledgeMCPServer(ds)
    p5_pack = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-281000000005", "season": SEASON_2627})
    by_eid = {e["event_id"]: e for e in p5_pack["injury_events"]}

    missing_ev = by_eid["INJ-281-R2-MISSING-BASIS"]
    assert missing_ev["epistemic_basis"] != "OFFICIAL_MEDICAL_NOTICE"
    assert missing_ev["epistemic_basis"] != "CLUB_OFFICIAL_ANNOUNCEMENT"
    assert missing_ev["epistemic_basis"] == "TIER_AB_MEDIA_REPORT"
    assert missing_ev["authority_tier"] == "B"

    mismatch_ev = by_eid["INJ-281-R2-MISMATCHED-TIERB-OFFICIAL"]
    assert mismatch_ev["epistemic_basis"] == "TIER_AB_MEDIA_REPORT"
    assert mismatch_ev["authority_tier"] == "B"

    # Check ALL injury events (including fused DISCIPLINARY_SUSPENSION OFF-281-P1-EARLIER-SUSP) against Wire v3.3 enums!
    p1_pack = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-281000000001", "season": SEASON_2627})
    p1_by_eid = {e["event_id"]: e for e in p1_pack["injury_events"]}
    assert "OFF-281-P1-EARLIER-SUSP" in p1_by_eid
    for ev in [*ds.injury_availability_events, *p1_pack["injury_events"], *p5_pack["injury_events"]]:
        assert ev["availability_code"] in allowed_codes, f"Out-of-contract availability_code: {ev}"
        assert ev["epistemic_basis"] in allowed_bases, f"Out-of-contract epistemic_basis: {ev}"
        assert ev["authority_tier"] in allowed_tiers, f"Out-of-contract authority_tier: {ev}"


def test_req281_r2_p0_03_inplace_heartbeat_refresh_enforces_production_floors_on_synthetic_5_persons(
    tmp_path: Path,
) -> None:
    """P0-03: In-place heartbeat refresh MUST NOT reuse prior non-production verification when enforce_production_floors=True."""
    seed_dir = _init_seed(tmp_path / "seed")
    batch_1 = _build_req281_batch(tmp_path / "batch_1")
    out_inplace = tmp_path / "out_inplace"
    instance_refresh.refresh_instance_shards(
        batch_1,
        out_inplace,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        build_single_bundle=False,
        enforce_production_floors=False,
    )

    # Pass 2: identical business/control/admission content, ONLY upstream freshness heartbeat advanced
    batch_2 = tmp_path / "batch_2"
    _r2_shutil.copytree(batch_1, batch_2)
    dc = json.loads((batch_2 / "domain_coverage.json").read_text(encoding="utf-8"))
    dc["freshness"]["last_attempt_at"] = "2026-12-15T06:00:00Z"
    dc["freshness"]["last_success_at"] = "2026-12-15T06:00:00Z"
    _write_json(batch_2 / "domain_coverage.json", dc)
    _write_manifest(batch_2)

    with pytest.raises(ValueError, match="SEMANTIC_INVARIANT"):
        instance_refresh.refresh_instance_shards(
            batch_2,
            out_inplace,
            history_dirs=[seed_dir],
            reject_synthetic_stubs=False,
            build_single_bundle=False,
            enforce_production_floors=True,
        )


def test_req281_r2_p1_01_non_final_matches_and_beyond_as_of_game_horizon_never_clear_active_injury(
    tmp_path: Path,
) -> None:
    """P1-01: Non-FINAL match_results and games beyond as_of_game horizon MUST NOT trigger SUPERSEDED_BY_APPEARANCE."""
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req281_batch(tmp_path / "batch")

    # Add a SCHEDULED match on 12-13 + a double-header G06A / G06B on 12-14 for P1 (injured 12-07 SEASON_ENDING_OUT)
    matches = [
        json.loads(ln)
        for ln in (batch_dir / "match_results.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    matches.extend(
        [
            {
                "game_id": "G281-SZ-SCHED",
                "season": SEASON_2627,
                "game_date": "2026-12-13",
                "status": "SCHEDULED",
                "home_org_id": SZ_ORG,
                "home_team": "深圳马可波罗",
                "away_org_id": GD_ORG,
                "away_team": "广东东阳光",
            },
            {
                "game_id": "G281-SZ-07B",
                "season": SEASON_2627,
                "game_date": "2026-12-14",
                "status": "FINAL",
                "home_org_id": SZ_ORG,
                "home_team": "深圳马可波罗",
                "away_org_id": LN_ORG,
                "away_team": "辽宁本钢",
                "home_score": 101,
                "away_score": 99,
            },
        ]
    )
    _write_jsonl(batch_dir / "match_results.jsonl", matches)

    glogs = [
        json.loads(ln)
        for ln in (batch_dir / "game_logs" / "game_logs.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    # Stray pre-populated log on SCHEDULED game WITHOUT status field on log row, plus return in G281-SZ-07B
    sched_log = _make_game_log("G281-SZ-SCHED", "2026-12-13", "PERS-281000000001", "合成鹏城锋线甲", minutes=22, points=10)
    sched_log.pop("status", None)
    ret_log = _make_game_log("G281-SZ-07B", "2026-12-14", "PERS-281000000001", "合成鹏城锋线甲", minutes=18, points=11)
    glogs.extend([sched_log, ret_log])
    _write_jsonl(batch_dir / "game_logs" / "game_logs.jsonl", glogs)
    _write_manifest(batch_dir)

    out_dir = tmp_path / "out_p101"
    instance_refresh.refresh_instance_shards(
        batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False, build_single_bundle=False
    )
    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    srv = TieredKnowledgeMCPServer(ds)

    # (a) At as_of="2026-12-13", G281-SZ-SCHED is SCHEDULED (non-FINAL) -> MUST NOT clear P1's 12-07 injury!
    pack_at_1213 = _call_jsonrpc(
        srv,
        "get_research_pack",
        {"subject": "PERS-281000000001", "season": SEASON_2627, "as_of": "2026-12-13"},
    )
    assert pack_at_1213["availability_status"]["active_injury_status"] == "SEASON_ENDING_OUT"
    p1_ev_at_1213 = next(e for e in pack_at_1213["injury_events"] if e["event_id"] == "INJ-281-P1-SEASON-OUT")
    assert p1_ev_at_1213["resolution_status"] == "ACTIVE"

    # (b) At causal game horizon as_of_game="G281-SZ-06" (same date 2026-12-14, BEFORE G281-SZ-07B):
    # Neither G281-SZ-SCHED (non-FINAL) nor G281-SZ-07B (beyond as_of_game) may clear P1's 12-07 injury!
    form_at_06 = _call_jsonrpc(
        srv,
        "get_player_form",
        {"person_uid": "PERS-281000000001", "season": SEASON_2627, "as_of_game": "G281-SZ-06"},
    )
    assert form_at_06["availability_status"]["active_injury_status"] == "SEASON_ENDING_OUT"
    assert form_at_06["availability_status"]["player_games_played"] == 3
    assert "injury_events" in form_at_06
    p1_form_ev_06 = next(e for e in form_at_06["injury_events"] if e["event_id"] == "INJ-281-P1-SEASON-OUT")
    assert p1_form_ev_06["resolution_status"] == "ACTIVE"

    # (c) At G281-SZ-07B (FINAL, minutes=18 > 0), P1's injury IS cleared!
    form_at_07b = _call_jsonrpc(
        srv,
        "get_player_form",
        {"person_uid": "PERS-281000000001", "season": SEASON_2627, "as_of_game": "G281-SZ-07B"},
    )
    assert form_at_07b["availability_status"]["active_injury_status"] is None
    assert form_at_07b["availability_status"]["player_games_played"] == 4


def test_req281_r2_p1_02_zero_minutes_missing_minutes_and_duplicate_logs_do_not_skew_availability() -> None:
    """P1-02: 0-minute logs, missing-minute logs, and duplicate game_id logs MUST NOT inflate games played or rolling window."""
    matches = [
        {"game_id": "GM-01", "season": SEASON_2627, "game_date": "2026-12-01", "status": "FINAL", "home_org_id": SZ_ORG, "away_org_id": GD_ORG, "home_score": 100, "away_score": 95},
        {"game_id": "GM-02", "season": SEASON_2627, "game_date": "2026-12-04", "status": "FINAL", "home_org_id": SZ_ORG, "away_org_id": GD_ORG, "home_score": 102, "away_score": 98},
        {"game_id": "GM-03", "season": SEASON_2627, "game_date": "2026-12-08", "status": "FINAL", "home_org_id": SZ_ORG, "away_org_id": GD_ORG, "home_score": 99, "away_score": 104},
        {"game_id": "GM-04", "season": SEASON_2627, "game_date": "2026-12-12", "status": "FINAL", "home_org_id": SZ_ORG, "away_org_id": GD_ORG, "home_score": 108, "away_score": 101},
    ]
    dup_1a = _make_game_log("GM-01", "2026-12-01", "PERS-DUP-01", "测试去重甲", minutes=30, points=20)
    dup_1b = _make_game_log("GM-01", "2026-12-01", "PERS-DUP-01", "测试去重甲", minutes=30, points=20)
    zero_min = _make_game_log("GM-02", "2026-12-04", "PERS-DUP-01", "测试去重甲", minutes=0, points=0)
    missing_min = _make_game_log("GM-03", "2026-12-08", "PERS-DUP-01", "测试去重甲", minutes=0, points=0)
    missing_min.pop("minutes_played", None)
    missing_min.pop("minutes", None)
    if isinstance(missing_min.get("metrics"), dict):
        missing_min["metrics"].pop("minutes_played", None)
        missing_min["metrics"].pop("minutes", None)

    res = compute_player_form(
        "PERS-DUP-01",
        game_logs=[dup_1a, dup_1b, zero_min, missing_min],
        match_results=matches,
        season=SEASON_2627,
        as_of="2026-12-14",
        club_id=SZ_ORG,
    )
    av = res["availability_status"]
    assert av["team_completed_games"] == 4
    assert av["player_games_played"] == 1
    assert res["season_averages"]["games_played"] == 1
    assert av["last_played_game_id"] == "GM-01"
    assert av["last_played_game_date"] == "2026-12-01"
    assert av["days_since_last_game"] == 13
    assert av["consecutive_team_games_missed"] == 3
    assert av["rolling_window_start_date"] == "2026-12-01"
    assert av["rolling_window_end_date"] == "2026-12-01"
    assert av["absence_flag"] == "LONG_ABSENCE_WARNING"


def test_req281_r2_p1_03_multi_stint_tenure_excludes_off_roster_games_between_stints(tmp_path: Path) -> None:
    """P1-03: Multi-segment tenures in one season MUST exclude club games played while the player was off-roster."""
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req281_batch(tmp_path / "batch")

    # Reconfigure P4 (PERS-281000000004) as two separate stints at SZ_ORG:
    # Stint 1: 2026-12-01..2026-12-04 (played G1 on 12-01 & G2 on 12-03; waived on 2026-12-05)
    # Off-roster: 2026-12-05..2026-12-11 (SZ played G3 on 12-06 & G4 on 12-09 while P4 was off-roster!)
    # Stint 2: Re-signed 2026-12-12..present (missed G5 on 12-12 & G6 on 12-14 -> 2 missed games, NOT 4!)
    reg = json.loads((batch_dir / "person_registry.json").read_text(encoding="utf-8"))
    for p in reg["persons"]:
        if p.get("person_uid") == "PERS-281000000004":
            p["role_tenures"] = [
                {
                    "organization_id": SZ_ORG,
                    "club_name": "深圳马可波罗",
                    "role": "PLAYER",
                    "season": SEASON_2627,
                    "season_start": SEASON_2627,
                    "season_end": SEASON_2627,
                    "start_date": "2026-12-01",
                    "end_date": "2026-12-04",
                },
                {
                    "organization_id": SZ_ORG,
                    "club_name": "深圳马可波罗",
                    "role": "PLAYER",
                    "season": SEASON_2627,
                    "season_start": SEASON_2627,
                    "season_end": SEASON_2627,
                    "start_date": "2026-12-12",
                },
            ]
    _write_json(batch_dir / "person_registry.json", reg)

    _write_jsonl(
        batch_dir / "roster_change_events.jsonl",
        [
            {
                "event_id": "RCE-281-P4-SIGN1",
                "person_uid": "PERS-281000000004",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_type": "SIGNING",
                "effective_date": "2026-12-01",
                "event_date": "2026-12-01",
                "summary": "首段签约深圳马可波罗",
            },
            {
                "event_id": "RCE-281-P4-WAIVE1",
                "person_uid": "PERS-281000000004",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_type": "WAIVED",
                "effective_date": "2026-12-05",
                "event_date": "2026-12-05",
                "summary": "首段期满离队取消注册",
            },
            {
                "event_id": "RCE-281-P4-SIGN2",
                "person_uid": "PERS-281000000004",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_type": "RE_SIGNING",
                "effective_date": "2026-12-12",
                "event_date": "2026-12-12",
                "summary": "第二阶段重新签约深圳马可波罗",
            },
        ],
    )

    glogs = [
        json.loads(ln)
        for ln in (batch_dir / "game_logs" / "game_logs.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip() and json.loads(ln).get("person_uid") != "PERS-281000000004"
    ]
    glogs.extend(
        [
            _make_game_log("G281-SZ-01", "2026-12-01", "PERS-281000000004", "合成中途加盟丁", minutes=22, points=12),
            _make_game_log("G281-SZ-02", "2026-12-03", "PERS-281000000004", "合成中途加盟丁", home_away="AWAY", minutes=25, points=14),
        ]
    )
    _write_jsonl(batch_dir / "game_logs" / "game_logs.jsonl", glogs)
    _write_manifest(batch_dir)

    out_dir = tmp_path / "out_p103"
    instance_refresh.refresh_instance_shards(
        batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False, build_single_bundle=False
    )
    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    srv = TieredKnowledgeMCPServer(ds)
    f_p4 = _call_jsonrpc(srv, "get_player_form", {"person_uid": "PERS-281000000004", "season": SEASON_2627})
    av = f_p4["availability_status"]
    assert av["team_completed_games"] == 4  # G1, G2 (Stint 1) + G5, G6 (Stint 2); G3 & G4 excluded!
    assert av["player_games_played"] == 2
    assert av["consecutive_team_games_missed"] == 2  # Only G5 & G6 missed in Stint 2!
    assert av["absence_flag"] == "RECENT_DNP"


def test_req281_r2_p1_04_four_way_strict_equality_across_html_ppv_sqlite_and_memory_mcp(tmp_path: Path) -> None:
    """P1-04: HTML, PPV, SQLite MCP, and Pure-Memory MCP MUST expose strictly identical 11-key availability_status."""
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req281_batch(tmp_path / "batch")
    out_dir = tmp_path / "out_p104"
    instance_refresh.refresh_instance_shards(
        batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False, build_single_bundle=False
    )

    ppv = json.loads((out_dir / "published_projection_view.json").read_text(encoding="utf-8"))
    ppv_by_uid = {p["person_uid"]: p for p in ppv["persons"]}

    ds_sql = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    ds_mem = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    ds_mem._runtime_sqlite_path = None
    srv_sql = TieredKnowledgeMCPServer(ds_sql)
    srv_mem = TieredKnowledgeMCPServer(ds_mem)

    for i in range(1, 6):
        uid = f"PERS-28100000000{i}"
        assert uid in ppv_by_uid
        ppv_avail = ppv_by_uid[uid].get("availability_status")
        assert isinstance(ppv_avail, dict), f"PPV missing availability_status for {uid}"
        assert set(ppv_avail.keys()) == set(AVAILABILITY_REQUIRED_KEYS)

        html_path = out_dir / "public_site" / "persons" / f"{uid.lower()}.html"
        assert html_path.is_file()
        html_avail = _parse_html_availability_status(html_path.read_text(encoding="utf-8"))
        assert isinstance(html_avail, dict), f"HTML missing structured availability-status section for {uid}"
        assert set(html_avail.keys()) == set(AVAILABILITY_REQUIRED_KEYS)

        sql_pack = _call_jsonrpc(srv_sql, "get_research_pack", {"subject": uid, "season": SEASON_2627})
        mem_pack = _call_jsonrpc(srv_mem, "get_research_pack", {"subject": uid, "season": SEASON_2627})
        sql_dos = _call_jsonrpc(srv_sql, "get_person_dossier", {"person_uid": uid, "season": SEASON_2627})
        mem_dos = _call_jsonrpc(srv_mem, "get_person_dossier", {"person_uid": uid, "season": SEASON_2627})

        assert sql_pack["availability_status"] == mem_pack["availability_status"]
        assert sql_dos["availability_status"] == mem_dos["availability_status"]
        assert ppv_avail == sql_pack["availability_status"]
        assert html_avail == sql_pack["availability_status"]
        assert ppv_by_uid[uid]["injury_events"] == sql_pack["injury_events"] == mem_pack["injury_events"]


def test_req281_r2_p1_05_blue_green_service_systemd_escaping_symlink_key_read_and_cutover_rollback(
    tmp_path: Path,
) -> None:
    """P1-05: systemd %% & $$ escaping, symlinked attestation key reading, and automatic engine_current rollback on failed reload/healthz."""
    from cba_kb.club_sharding import find_shard_attestation_key, refresh_attestation_key

    svc_text = (REPO_ROOT / "deploy" / "oracle" / "cba-kb-engine-refresh.service").read_text(encoding="utf-8")
    # 1) systemd specifier safety: no single-% date formatters like +%Y, and shell variables escaped with $$
    assert "+%%Y%%m%%dT%%H%%M%%SZ" in svc_text
    assert _r2_re.search(r"(?<!%)%[YmdHMS]", svc_text) is None, "Unescaped systemd % specifier in refresh.service"
    assert _r2_re.search(r"(?<!\$)\$(?:RUNTIME_DIR|SOURCE_DIR|CURRENT_LINK|NEXT_NAME|NEXT_DIR|PREV_DIR|OLD_TARGET|\{RUNTIME_DIR|\{PREV_ARGS)", svc_text) is None

    # 2) Operator-owned symlinked attestation key reads cleanly while world-readable target still fails closed
    real_key = tmp_path / "real_attest.key"
    real_key.write_bytes(b"s" * 32)
    os.chmod(real_key, 0o600)
    rt_dir = tmp_path / "rt"
    shards_sub = rt_dir / "engine_current" / "shards"
    shards_sub.mkdir(parents=True)
    sym_key = rt_dir / ".engine_current.shard-attestation-key"
    os.symlink(real_key, sym_key)

    assert refresh_attestation_key(rt_dir / "engine_current") == b"s" * 32
    assert refresh_attestation_key(None, key_file=sym_key) == b"s" * 32
    assert find_shard_attestation_key(shards_sub) == b"s" * 32

    unsafe_key = tmp_path / "unsafe_attest.key"
    unsafe_key.write_bytes(b"u" * 32)
    os.chmod(unsafe_key, 0o644)
    unsafe_sym = tmp_path / "unsafe_sym.key"
    os.symlink(unsafe_key, unsafe_sym)
    with pytest.raises(ValueError, match="UNSAFE_SHARD_ATTESTATION_KEY"):
        refresh_attestation_key(None, key_file=unsafe_sym)

    # 3) Cutover rollback verification: extract bash payload from ExecStart, unescape systemd $$ -> $ & %% -> %,
    # mock python (creates NEXT_DIR) and mock curl (fails /healthz), and verify engine_current rolls back to old_gen!
    m_exec = _r2_re.search(r"ExecStart=/bin/bash\s+-euo\s+pipefail\s+-c\s+'(.*)'\s*$", svc_text, flags=_r2_re.DOTALL | _r2_re.MULTILINE)
    assert m_exec is not None, "Could not parse ExecStart bash body"
    raw_unit_cmd = _r2_re.sub(r"\\\n\s*", " ", m_exec.group(1))
    unescaped_bash = raw_unit_cmd.replace("$$", "$").replace("%%", "%")

    mock_root = tmp_path / "mock_opt"
    mock_rt = mock_root / "instance" / "runtime"
    (mock_rt / "approved").mkdir(parents=True)
    (mock_rt / "snapshots_b1").mkdir(parents=True)
    os.symlink("../snapshots_b1", mock_rt / "approved" / "current")
    old_gen = mock_rt / "engine_gen_20261215T000000Z"
    old_gen.mkdir(parents=True)
    os.symlink("engine_gen_20261215T000000Z", mock_rt / "engine_current")
    (mock_root / "instance" / "seed_v260_history").mkdir(parents=True)
    mock_etc = tmp_path / "mock_etc"
    mock_etc.mkdir(parents=True)
    mock_key = mock_etc / "shard_attestation.key"
    mock_key.write_bytes(b"m" * 32)
    os.chmod(mock_key, 0o600)

    mock_bin = tmp_path / "mock_bin"
    mock_bin.mkdir()
    mock_py = mock_root / "cba-kb-engine" / ".venv" / "bin" / "python"
    mock_py.parent.mkdir(parents=True)
    mock_py.write_text(
        "#!/bin/bash\n"
        'if [[ "$*" == *"prune-instance-runtime"* ]]; then touch "' + str(tmp_path / "gc_ran_unexpectedly") + '"; exit 0; fi\n'
        'while [[ $# -gt 0 ]]; do if [[ "$1" == "--output-dir" ]]; then mkdir -p "$2/shards"; shift 2; else shift; fi; done\n'
        "exit 0\n",
        encoding="utf-8",
    )
    os.chmod(mock_py, 0o755)
    mock_curl = mock_bin / "curl"
    mock_curl.write_text(
        "#!/bin/bash\n"
        'if [[ "$*" == *"/healthz"* ]]; then exit 22; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    os.chmod(mock_curl, 0o755)

    adapted_bash = (
        unescaped_bash.replace("/opt/cba-kb", str(mock_root))
        .replace("/etc/cba-kb", str(mock_etc))
    )
    env = dict(os.environ)
    env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
    env["CBA_KB_MCP_ADMIN_CREDENTIAL"] = "test-admin-token"
    env["CBA_KB_SHARD_ATTESTATION_KEY_FILE"] = str(mock_key)

    proc = _r2_subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", adapted_bash], env=env, capture_output=True, text=True)
    assert proc.returncode != 0, "Failed healthz must fail oneshot service"
    assert os.readlink(mock_rt / "engine_current") == "engine_gen_20261215T000000Z", "engine_current MUST roll back on failed healthz!"
    assert not (tmp_path / "gc_ran_unexpectedly").exists(), "GC MUST NOT run when cutover/healthz failed!"


def test_req281_r2_p1_06_six_consecutive_blue_green_refreshes_gc_prunes_stale_generations(tmp_path: Path) -> None:
    """P1-06: Across 6 consecutive blue-green refreshes with --previous-output-dir, GC keep_generations=3 MUST delete 3 old generations."""
    seed_dir = _init_seed(tmp_path / "seed")
    rt_dir = tmp_path / "runtime"
    rt_dir.mkdir(parents=True)

    prev_gen: Optional[Path] = None
    gen_dirs: List[Path] = []
    for idx in range(1, 7):
        b_dir = _build_req281_batch(tmp_path / f"b_{idx}", release_id=f"rel-r2-gc-0{idx}")
        cp_p = b_dir / "operational_checkpoint.json"
        cp_d = json.loads(cp_p.read_text(encoding="utf-8"))
        cp_d["refreshed_at"] = f"2026-12-16T0{idx}:00:00Z"
        _write_json(cp_p, cp_d)
        _write_manifest(b_dir)
        g_dir = rt_dir / f"engine_gen_20261216_0{idx}"
        instance_refresh.refresh_instance_shards(
            b_dir,
            g_dir,
            history_dirs=[seed_dir],
            previous_output_dir=prev_gen,
            reject_synthetic_stubs=False,
            build_single_bundle=False,
        )
        cur_link = rt_dir / "engine_current"
        if cur_link.is_symlink() or cur_link.exists():
            cur_link.unlink()
        os.symlink(g_dir.name, cur_link)
        prev_gen = g_dir
        gen_dirs.append(g_dir)

    gc_res = runtime_gc.prune_instance_runtime(rt_dir, keep_generations=3, keep_backups=0, apply=True)
    assert len(gc_res["deleted"]) == 3, f"Expected 3 stale generations deleted out of 6, got: {gc_res}"
    for old_g in gen_dirs[:3]:
        assert not old_g.exists(), f"Stale generation {old_g.name} should have been pruned"
    for recent_g in gen_dirs[3:]:
        assert recent_g.is_dir(), f"Recent generation {recent_g.name} must be retained"
# ===========================================================================
# Round 3 Stage A Frozen Adversarial Counterexample Suite (R2-P0-01..02, R2-P1-01)
# ===========================================================================
def test_req281_r3_p0_01_shared_core_and_public_shards_strip_restricted_and_revoked_official_events(
    tmp_path: Path,
) -> None:
    """R2-P0-01: Decompressed shared_core.tar.gz & all public club shard tarballs MUST contain 0 bytes of restricted/revoked/withdrawn/deleted official_events or injury_events."""
    seed_dir = _init_seed(tmp_path / "seed")
    key_file = tmp_path / "r3_p001_attest.key"
    key_bytes = b"r" * 32
    key_file.write_bytes(key_bytes)
    os.chmod(key_file, 0o600)

    batch_dir = _build_req281_batch(tmp_path / "batch")
    ev_files = sorted((batch_dir / "evidence").glob("*.txt"))
    ev_sha_1 = ev_files[0].stem

    c_int_off = "CANARY_R3_INTERNAL_OFFICIAL_EVENT_281"
    c_med_off = "CANARY_R3_CLUB_MEDIA_OFFICIAL_EVENT_281"
    c_wdr_off = "CANARY_R3_WITHDRAWN_OFFICIAL_EVENT_281"
    c_rev_off = "CANARY_R3_REVOKED_OFFICIAL_EVENT_281"
    c_del_off = "CANARY_R3_DELETED_OFFICIAL_EVENT_281"
    c_pub_off = "CANARY_R3_PUBLIC_SAFE_OFFICIAL_EVENT_281"
    forbidden_in_public_tars = (c_int_off, c_med_off, c_wdr_off, c_rev_off, c_del_off)

    existing_off = [
        json.loads(ln)
        for ln in (batch_dir / "official_events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    existing_off.extend(
        [
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R3-INTERNAL",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T09:00:00Z",
                "title": c_int_off,
                "summary": c_int_off,
                "source_url": "https://www.cbaleague.com/injury/off-r3-int",
                "raw_sha256": ev_sha_1,
                "person_uids": ["PERS-281000000004"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "internal_full",
                "rights": {"public_export_allowed": False},
            },
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R3-MEDIA",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T09:30:00Z",
                "title": c_med_off,
                "summary": c_med_off,
                "source_url": "https://www.cbaleague.com/injury/off-r3-med",
                "raw_sha256": ev_sha_1,
                "person_uids": ["PERS-281000000004"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "club_media",
                "rights": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R3-WITHDRAWN",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T10:00:00Z",
                "title": c_wdr_off,
                "summary": c_wdr_off,
                "source_url": "https://www.cbaleague.com/injury/off-r3-wdr",
                "raw_sha256": ev_sha_1,
                "person_uids": ["PERS-281000000004"],
                "organization_ids": [SZ_ORG],
                "status": "WITHDRAWN",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R3-REVOKED",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T10:30:00Z",
                "title": c_rev_off,
                "summary": c_rev_off,
                "source_url": "https://www.cbaleague.com/injury/off-r3-rev",
                "raw_sha256": ev_sha_1,
                "person_uids": ["PERS-281000000004"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R3-DELETED",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T11:00:00Z",
                "title": c_del_off,
                "summary": c_del_off,
                "source_url": "https://www.cbaleague.com/injury/off-r3-del",
                "raw_sha256": ev_sha_1,
                "person_uids": ["PERS-281000000004"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R3-PUBSAFE",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T11:30:00Z",
                "title": c_pub_off,
                "summary": c_pub_off,
                "source_url": "https://www.cbaleague.com/injury/off-r3-pub",
                "raw_sha256": ev_sha_1,
                "person_uids": ["PERS-281000000002"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
        ]
    )
    _write_jsonl(batch_dir / "official_events.jsonl", existing_off)

    ctrl_bytes = b"REQ-281 R3 control proof\n"
    ctrl_sha = hashlib.sha256(ctrl_bytes).hexdigest()
    (batch_dir / "evidence" / f"{ctrl_sha}.txt").write_bytes(ctrl_bytes)
    _write_jsonl(
        batch_dir / "public_rights_revocations.jsonl",
        [
            {
                "schema": "cba-kb.public-rights-revocation.v1",
                "operation_id": "OP-R3-REV-OFF-01",
                "domain": "official_event",
                "record_id": "OFF-281-R3-REVOKED",
                "organization_id": SZ_ORG,
                "channels": ["public_site", "mcp_public"],
                "operated_at": "2026-12-14T12:00:00Z",
                "source_url": "https://records.req281.test/controls/r3-rev-off",
                "raw_sha256": ctrl_sha,
            }
        ],
    )
    _write_jsonl(
        batch_dir / "source_deletions.jsonl",
        [
            {
                "schema": "cba-kb.source-deletion.v1",
                "operation_id": "OP-R3-DEL-OFF-01",
                "domain": "official_event",
                "record_id": "OFF-281-R3-DELETED",
                "organization_id": SZ_ORG,
                "operated_at": "2026-12-14T12:05:00Z",
                "source_url": "https://records.req281.test/controls/r3-del-off",
                "raw_sha256": ctrl_sha,
            }
        ],
    )
    _write_manifest(batch_dir)

    out_dir = tmp_path / "out_r3_p001"
    instance_refresh.refresh_instance_shards(
        batch_dir,
        out_dir,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        build_single_bundle=False,
        attestation_key_file=key_file,
    )

    # Decompress EVERY non-overlay tar.gz archive under shards/ and scan EVERY member byte-for-byte
    public_tars = [
        p for p in sorted((out_dir / "shards").rglob("*.tar.gz"))
        if p.name != "internal_overlay.tar.gz"
    ]
    assert any(p.name == "shared_core.tar.gz" for p in public_tars)
    saw_pub_canary_in_shared_core = False
    for tgz in public_tars:
        with gzip.GzipFile(fileobj=io.BytesIO(tgz.read_bytes()), mode="rb") as gz:
            with tarfile.open(fileobj=gz, mode="r|") as tf:
                for member in tf:
                    if not member.isfile():
                        continue
                    fobj = tf.extractfile(member)
                    assert fobj is not None
                    m_txt = fobj.read().decode("utf-8", errors="ignore")
                    if tgz.name == "shared_core.tar.gz" and c_pub_off in m_txt:
                        saw_pub_canary_in_shared_core = True
                    for bad in forbidden_in_public_tars:
                        assert bad not in m_txt, f"{bad} leaked into public shard archive {tgz.name}:{member.name}"
    assert saw_pub_canary_in_shared_core, "Legitimate public_safe official_event must remain in shared_core.tar.gz"

    # Public-only load (load_internal_overlay=False) works cleanly & sees zero restricted rows,
    # while SCOUT_AUTH with internal_overlay=True sees internal/revoked rows and NEVER deleted rows
    ds_no_ov = KnowledgeDataset.from_sharded_dir(out_dir / "shards", load_internal_overlay=False)
    srv_no_ov = TieredKnowledgeMCPServer(ds_no_ov)
    pack_pub = _call_jsonrpc(srv_no_ov, "get_research_pack", {"subject": "PERS-281000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    for bad in forbidden_in_public_tars:
        assert bad not in json.dumps(pack_pub, ensure_ascii=False)

    ds_ov = KnowledgeDataset.from_sharded_dir(out_dir / "shards", load_internal_overlay=True, attestation_key=key_bytes)
    scout_notices, _ = ds_ov.official_events.select({}, "club_scout")
    scout_ids = {n["event_id"] for n in scout_notices}
    assert "OFF-281-R3-INTERNAL" in scout_ids
    assert "OFF-281-R3-REVOKED" in scout_ids
    assert "OFF-281-R3-DELETED" not in scout_ids


def test_req281_r3_p0_02_official_events_missing_basis_or_forged_tier_never_elevated_to_official_medical_a(
    tmp_path: Path,
) -> None:
    """R2-P0-02: official_events missing epistemic_basis (whether unofficial self-reported A or official domain missing basis/tier) MUST NEVER elevate to OFFICIAL_MEDICAL_NOTICE or A."""
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req281_batch(tmp_path / "batch")
    ev_files = sorted((batch_dir / "evidence").glob("*.txt"))
    ev_sha_1 = ev_files[0].stem
    ev_sha_2 = ev_files[-1].stem

    existing_off = [
        json.loads(ln)
        for ln in (batch_dir / "official_events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    existing_off.extend(
        [
            # Variant A: Non-official domain + self-reported authority_tier="A" + missing epistemic_basis
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R3-UNOFFICIAL-SELF-A",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-14",
                "known_time": "2026-12-14T10:00:00Z",
                "title": "非官方测试域缺依据伤情",
                "summary": "合成中途加盟丁膝部不适每日观察",
                "authority_tier": "A",
                "source_url": "https://unofficial.req281.test/injury/self-a-no-basis",
                "raw_sha256": ev_sha_2,
                "person_uids": ["PERS-281000000004"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            # Variant B: Official domain + missing BOTH epistemic_basis and authority_tier
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R3-OFFICIAL-NO-BASIS-NO-TIER",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-14",
                "known_time": "2026-12-14T11:00:00Z",
                "title": "官方域但未标注认识论依据与等级的融合样本",
                "summary": "合成鹏城青年戊踝部不适每日观察",
                "source_url": "https://www.cbaleague.com/injury/no-basis-no-tier",
                "raw_sha256": ev_sha_1,
                "person_uids": ["PERS-281000000005"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
        ]
    )
    _write_jsonl(batch_dir / "official_events.jsonl", existing_off)

    # Variant C: injury_availability_events claiming OFFICIAL_MEDICAL_NOTICE + A on non-official domain
    existing_inj = [
        json.loads(ln)
        for ln in (batch_dir / "injury_availability_events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    existing_inj.append(
        {
            "event_id": "INJ-281-R3-FORGED-LEAGUE-MEDICAL",
            "person_uid": "PERS-281000000004",
            "player_name": "合成中途加盟丁",
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-13",
            "availability_code": "DAY_TO_DAY",
            "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
            "authority_tier": "A",
            "source_url": "https://unofficial.req281.test/forged-medical",
            "raw_sha256": ev_sha_2,
            "summary_zh": "非官方域名伪造联赛官方医疗通报。",
        }
    )
    _write_jsonl(batch_dir / "injury_availability_events.jsonl", existing_inj)
    _write_manifest(batch_dir)

    out_dir = tmp_path / "out_r3_p002"
    instance_refresh.refresh_instance_shards(
        batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False, build_single_bundle=False
    )

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    srv = TieredKnowledgeMCPServer(ds)

    pack_p4 = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-281000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    by_eid_p4 = {e["event_id"]: e for e in pack_p4["injury_events"]}
    assert by_eid_p4["OFF-281-R3-UNOFFICIAL-SELF-A"]["epistemic_basis"] == "TIER_AB_MEDIA_REPORT"
    assert by_eid_p4["OFF-281-R3-UNOFFICIAL-SELF-A"]["authority_tier"] == "B"
    assert by_eid_p4["INJ-281-R3-FORGED-LEAGUE-MEDICAL"]["epistemic_basis"] == "TIER_AB_MEDIA_REPORT"
    assert by_eid_p4["INJ-281-R3-FORGED-LEAGUE-MEDICAL"]["authority_tier"] == "B"
    assert pack_p4["availability_status"]["active_injury_epistemic_basis"] == "TIER_AB_MEDIA_REPORT"

    pack_p5 = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-281000000005", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    by_eid_p5 = {e["event_id"]: e for e in pack_p5["injury_events"]}
    assert by_eid_p5["OFF-281-R3-OFFICIAL-NO-BASIS-NO-TIER"]["epistemic_basis"] == "TIER_AB_MEDIA_REPORT"
    assert by_eid_p5["OFF-281-R3-OFFICIAL-NO-BASIS-NO-TIER"]["authority_tier"] == "B"
    assert pack_p5["availability_status"]["active_injury_epistemic_basis"] == "TIER_AB_MEDIA_REPORT"


def test_req281_r3_p1_01_empty_match_results_orphan_final_game_log_never_clears_active_injury(
    tmp_path: Path,
) -> None:
    """R2-P1-01: When match_results.jsonl is empty, an orphan row-level FINAL game_log MUST NEVER clear active injury or inflate completed games."""
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req281_batch(tmp_path / "batch")

    # Empty match_results.jsonl completely + single 2026-12-12 orphan FINAL game_log (32 mins) after 2026-12-07 SEASON_ENDING_OUT
    _write_jsonl(batch_dir / "match_results.jsonl", [])
    orphan_log = _make_game_log("G281-ORPHAN-1212", "2026-12-12", "PERS-281000000001", "合成鹏城锋线甲", minutes=32, points=20)
    orphan_log["status"] = "FINAL"
    _write_jsonl(batch_dir / "game_logs" / "game_logs.jsonl", [orphan_log])
    if (batch_dir / "game_logs_by_season").is_dir():
        _r2_shutil.rmtree(batch_dir / "game_logs_by_season")
    _write_manifest(batch_dir)

    out_dir = tmp_path / "out_r3_p101"
    instance_refresh.refresh_instance_shards(
        batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False, build_single_bundle=False
    )

    # 1) PPV retains SEASON_ENDING_OUT & 0 completed/played official games
    ppv = json.loads((out_dir / "published_projection_view.json").read_text(encoding="utf-8"))
    ppv_p1 = {p["person_uid"]: p for p in ppv["persons"]}["PERS-281000000001"]
    assert ppv_p1["availability_status"]["active_injury_status"] == "SEASON_ENDING_OUT"
    assert ppv_p1["availability_status"]["team_completed_games"] == 0
    assert ppv_p1["availability_status"]["player_games_played"] == 0
    assert ppv_p1["injury_events"][0]["resolution_status"] == "ACTIVE"

    # 2) HTML retains SEASON_ENDING_OUT
    html_p1 = _parse_html_availability_status(
        (out_dir / "public_site" / "persons" / "pers-281000000001.html").read_text(encoding="utf-8")
    )
    assert html_p1 == ppv_p1["availability_status"]

    # 3) SQLite MCP & Pure-Memory MCP across all 3 tools retain ACTIVE & SEASON_ENDING_OUT
    ds_sql = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    ds_mem = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    ds_mem._runtime_sqlite_path = None
    for srv in (TieredKnowledgeMCPServer(ds_sql), TieredKnowledgeMCPServer(ds_mem)):
        f_res = _call_jsonrpc(srv, "get_player_form", {"person_uid": "PERS-281000000001", "season": SEASON_2627})
        p_res = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-281000000001", "season": SEASON_2627})
        d_res = _call_jsonrpc(srv, "get_person_dossier", {"person_uid": "PERS-281000000001", "season": SEASON_2627})
        for payload in (f_res, p_res, d_res):
            assert payload["availability_status"]["active_injury_status"] == "SEASON_ENDING_OUT"
            assert payload["availability_status"]["team_completed_games"] == 0
            assert payload["availability_status"]["player_games_played"] == 0
        assert p_res["injury_events"][0]["resolution_status"] == "ACTIVE"
        assert d_res["injury_events"][0]["resolution_status"] == "ACTIVE"
def test_req281_r4_p0_01_five_column_row_and_channel_revocation_matrix(tmp_path: Path) -> None:
    """R2-P0-01 (Round 4 5-column closure): Row-level public_site_revoked / public_rights_revoked and channel-scoped public_site / mcp_public revocations MUST purge all public derived artifacts & PUBLIC_AUTH MCP while preserving public control and non-public club tiers."""
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req281_batch(tmp_path / "batch_r4_m5")

    c_col1 = "CANARY_R4_COL1_PUBLIC_CONTROL_281"
    c_col2 = "CANARY_R4_COL2_ROW_PUBLIC_SITE_REVOKED_281"
    c_col3 = "CANARY_R4_COL3_ROW_PUBLIC_RIGHTS_REVOKED_281"
    c_col4 = "CANARY_R4_COL4_CHANNEL_PUBLIC_SITE_ONLY_281"
    c_col5 = "CANARY_R4_COL5_CHANNEL_MCP_PUBLIC_ONLY_281"

    def _mk_ev(label: str) -> str:
        raw_b = f"REQ-281 Round 4 5-column proof: {label}\n".encode("utf-8")
        sha = hashlib.sha256(raw_b).hexdigest()
        (batch_dir / "evidence" / f"{sha}.txt").write_bytes(raw_b)
        return sha

    s1, s2, s3, s4, s5 = _mk_ev(c_col1), _mk_ev(c_col2), _mk_ev(c_col3), _mk_ev(c_col4), _mk_ev(c_col5)
    s_ctrl = _mk_ev("REQ-281 Round 4 signed channel control proof")

    off_rows = [
        json.loads(ln)
        for ln in (batch_dir / "official_events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    off_rows.extend(
        [
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R4-COL1-CTRL",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T10:00:00Z",
                "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                "authority_tier": "A",
                "title": f"公开对照伤情通告 {c_col1}",
                "summary": f"公开对照伤情摘要 每日观察 {c_col1}",
                "source_url": "https://www.cbaleague.com/injury/r4-col1",
                "raw_sha256": s1,
                "person_uids": ["PERS-281000000002"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R4-COL2-ROW-SITE",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T10:10:00Z",
                "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                "authority_tier": "A",
                "title": f"行级站点撤权通告 {c_col2}",
                "summary": f"行级站点撤权摘要 每日观察 {c_col2}",
                "source_url": "https://www.cbaleague.com/injury/r4-col2",
                "raw_sha256": s2,
                "person_uids": ["PERS-281000000002"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "public_site_revoked": True,
                "rights": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R4-COL3-ROW-RIGHTS",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T10:20:00Z",
                "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                "authority_tier": "A",
                "title": f"行级公开撤权通告 {c_col3}",
                "summary": f"行级公开撤权摘要 每日观察 {c_col3}",
                "source_url": "https://www.cbaleague.com/injury/r4-col3",
                "raw_sha256": s3,
                "person_uids": ["PERS-281000000004"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "public_rights_revoked": True,
                "rights": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R4-COL4-CH-SITE",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T10:30:00Z",
                "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                "authority_tier": "A",
                "title": f"单渠道站点撤权通告 {c_col4}",
                "summary": f"单渠道站点撤权摘要 每日观察 {c_col4}",
                "source_url": "https://www.cbaleague.com/injury/r4-col4",
                "raw_sha256": s4,
                "person_uids": ["PERS-281000000002"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "OFF-281-R4-COL5-CH-MCP",
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": "2026-12-13T10:40:00Z",
                "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                "authority_tier": "A",
                "title": f"单渠道MCP撤权通告 {c_col5}",
                "summary": f"单渠道MCP撤权摘要 每日观察 {c_col5}",
                "source_url": "https://www.cbaleague.com/injury/r4-col5",
                "raw_sha256": s5,
                "person_uids": ["PERS-281000000004"],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
        ]
    )
    _write_jsonl(batch_dir / "official_events.jsonl", off_rows)
    _write_jsonl(
        batch_dir / "public_rights_revocations.jsonl",
        [
            {
                "schema": "cba-kb.public-rights-revocation.v1",
                "operation_id": "OP-R4-COL4-SITE-ONLY",
                "domain": "official_event",
                "record_id": "OFF-281-R4-COL4-CH-SITE",
                "organization_id": SZ_ORG,
                "channels": ["public_site"],
                "operated_at": "2026-12-14T11:00:00Z",
                "source_url": "https://records.req281.test/controls/r4-col4",
                "raw_sha256": s_ctrl,
            },
            {
                "schema": "cba-kb.public-rights-revocation.v1",
                "operation_id": "OP-R4-COL5-MCP-ONLY",
                "domain": "official_event",
                "record_id": "OFF-281-R4-COL5-CH-MCP",
                "organization_id": SZ_ORG,
                "channels": ["mcp_public"],
                "operated_at": "2026-12-14T11:05:00Z",
                "source_url": "https://records.req281.test/controls/r4-col5",
                "raw_sha256": s_ctrl,
            },
        ],
    )
    _write_manifest(batch_dir)

    out_dir = tmp_path / "out_r4_m5"
    key_file = tmp_path / "r4_m5_attest.key"
    key_file.write_bytes(b"m" * 32)
    os.chmod(key_file, 0o600)
    rcpt = instance_refresh.refresh_instance_shards(
        batch_dir,
        out_dir,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        build_single_bundle=False,
        attestation_key_file=key_file,
    )
    assert rcpt.get("semantic_invariant_violations", 0) == 0
    staged_revs = [
        json.loads(ln)
        for ln in (out_dir / "staging" / "public_rights_revocations.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(staged_revs) == 2

    forbidden_public_core = (c_col2, c_col3, c_col4, c_col5)
    forbidden_eids_in_records = (
        "OFF-281-R4-COL2-ROW-SITE",
        "OFF-281-R4-COL3-ROW-RIGHTS",
        "OFF-281-R4-COL4-CH-SITE",
        "OFF-281-R4-COL5-CH-MCP",
    )

    # 1) Decompress ALL non-internal_overlay.tar.gz shard archives & inspect every member
    core_members: dict[str, str] = {}
    for tgz in sorted((out_dir / "shards").rglob("*.tar.gz")):
        if tgz.name == "internal_overlay.tar.gz":
            continue
        with gzip.GzipFile(fileobj=io.BytesIO(tgz.read_bytes()), mode="rb") as gz:
            with tarfile.open(fileobj=gz, mode="r|") as tf:
                for member in tf:
                    if not member.isfile():
                        continue
                    fobj = tf.extractfile(member)
                    assert fobj is not None
                    m_text = fobj.read().decode("utf-8", errors="ignore")
                    if tgz.name == "shared_core.tar.gz":
                        core_members[member.name] = m_text
                    for bad in forbidden_public_core:
                        assert bad not in m_text, f"{bad} leaked in public shard {tgz.name}:{member.name}"
                    if member.name != "public_rights_revocations.jsonl":
                        for bad_eid in forbidden_eids_in_records:
                            assert bad_eid not in m_text, f"{bad_eid} leaked in public shard {tgz.name}:{member.name}"

    for req_member in (
        "official_events.jsonl",
        "injury_availability_events.jsonl",
        "evidence_corpus.jsonl",
        "published_projection_view.json",
    ):
        assert req_member in core_members, f"Missing {req_member} in shared_core.tar.gz"
        assert c_col1 in core_members[req_member], f"Public control {c_col1} missing from {req_member}"

    for ppv_path in (out_dir / "published_projection_view.json", out_dir / "shards" / "public_projection_view.json"):
        if ppv_path.is_file():
            ppv_txt = ppv_path.read_text(encoding="utf-8")
            assert c_col1 in ppv_txt
            for bad in (*forbidden_public_core, *forbidden_eids_in_records):
                assert bad not in ppv_txt, f"{bad} leaked in {ppv_path.name}"

    # 2) Public HTML pages: Col1 present, Col2/Col3/Col4 strictly 0 pages, Col5 (mcp_public-only) retained on site HTML
    html_files = sorted((out_dir / "public_site").rglob("*.html"))
    assert html_files
    col1_pages = 0
    col5_pages = 0
    for hp in html_files:
        ht = hp.read_text(encoding="utf-8")
        if c_col1 in ht:
            col1_pages += 1
        if c_col5 in ht:
            col5_pages += 1
        for bad_site in (c_col2, c_col3, c_col4):
            assert bad_site not in ht, f"{bad_site} leaked in HTML page {hp}"
    assert col1_pages >= 2, f"Expected Col1 public control on >=2 HTML pages, got {col1_pages}"
    assert col5_pages >= 1, f"Expected Col5 (mcp_public-only revocation) retained on public_site HTML, got {col5_pages}"

    # 3) PUBLIC_AUTH MCP across SQLite+overlay, pure-memory+overlay, and public-only shard loads
    ds_ov_sql = KnowledgeDataset.from_sharded_dir(out_dir / "shards", load_internal_overlay=True, attestation_key=b"m" * 32)
    ds_ov_mem = KnowledgeDataset.from_sharded_dir(out_dir / "shards", load_internal_overlay=True, attestation_key=b"m" * 32)
    ds_ov_mem._runtime_sqlite_path = None
    ds_pub_only = KnowledgeDataset.from_sharded_dir(out_dir / "shards", load_internal_overlay=False, attestation_key=b"m" * 32)

    for mode_name, ds in (("ov_sql", ds_ov_sql), ("ov_mem", ds_ov_mem), ("pub_only", ds_pub_only)):
        srv = TieredKnowledgeMCPServer(ds)
        p2_pack = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-281000000002", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
        p2_doss = _call_jsonrpc(srv, "get_person_dossier", {"person_uid": "PERS-281000000002", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
        p4_pack = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-281000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
        p4_doss = _call_jsonrpc(srv, "get_person_dossier", {"person_uid": "PERS-281000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
        sz_pack = _call_jsonrpc(srv, "get_research_pack", {"subject": SZ_ORG, "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
        ev_ctrl = _call_jsonrpc(srv, "search_evidence", {"query": c_col1}, auth_context=PUBLIC_AUTH)
        off_res = _call_jsonrpc(srv, "query_official_events", {"organization_id": SZ_ORG}, auth_context=PUBLIC_AUTH)
        rost_res = _call_jsonrpc(srv, "get_club_roster", {"club": SZ_ORG, "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
        chg_res = _call_jsonrpc(srv, "list_changes", {"limit": 100}, auth_context=PUBLIC_AUTH)

        assert c_col1 in json.dumps(p2_pack, ensure_ascii=False), f"Col1 missing in {mode_name} get_research_pack"
        assert c_col1 in json.dumps(p2_doss, ensure_ascii=False), f"Col1 missing in {mode_name} get_person_dossier"
        assert c_col1 in json.dumps(ev_ctrl, ensure_ascii=False), f"Col1 missing in {mode_name} search_evidence"
        assert c_col1 in json.dumps(off_res, ensure_ascii=False), f"Col1 missing in {mode_name} query_official_events"

        combined_pub_mcp = json.dumps(
            [p2_pack, p2_doss, p4_pack, p4_doss, sz_pack, ev_ctrl, off_res, rost_res, chg_res],
            ensure_ascii=False,
        )
        for bad in (*forbidden_public_core, *forbidden_eids_in_records):
            assert bad not in combined_pub_mcp, f"{bad} leaked in PUBLIC_AUTH MCP ({mode_name})"
        for bad_q in forbidden_public_core:
            se_bad = _call_jsonrpc(srv, "search_evidence", {"query": bad_q}, auth_context=PUBLIC_AUTH)
            assert se_bad.get("total_matches") == 0 and bad_q not in json.dumps([se_bad.get("matches"), se_bad.get("results")], ensure_ascii=False), f"{bad_q} leaked in PUBLIC_AUTH search_evidence ({mode_name})"

    # 4) Authorized non-public tiers (MEDIA_AUTH / SCOUT_AUTH) with internal_overlay retain public-only-revoked notices
    srv_ov = TieredKnowledgeMCPServer(ds_ov_sql)
    for non_pub_auth in (MEDIA_AUTH, SCOUT_AUTH):
        np_off = _call_jsonrpc(srv_ov, "query_official_events", {"organization_id": SZ_ORG}, auth_context=non_pub_auth)
        np_txt = json.dumps(np_off, ensure_ascii=False)
        for expected_eid in ("OFF-281-R4-COL1-CTRL", *forbidden_eids_in_records):
            assert expected_eid in np_txt, f"{expected_eid} should remain accessible to {non_pub_auth.effective_tier}"


def test_req281_r4_p0_01_pass2_dirty_cache_and_reload_shards_purge_newly_revoked_notices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-P0-01 (Pass 2 dirty_cache & /internal/reload-shards): Newly applied row-level and external revocations on Pass 2 MUST invalidate dirty person/club cards and purge hot-reloaded PUBLIC_AUTH MCP."""
    from cba_kb.club_sharding import ShardedHotReloadManager
    from cba_kb.mcp_http import handle_mcp_http_request

    seed_dir = _init_seed(tmp_path / "seed")
    key_file = tmp_path / "r4_pass_attest.key"
    key_file.write_bytes(b"p" * 32)
    os.chmod(key_file, 0o600)
    monkeypatch.setenv("CBA_KB_SHARD_ATTESTATION_KEY_FILE", str(key_file))
    rt_dir = tmp_path / "runtime"
    rt_dir.mkdir(parents=True)

    c_keep = "CANARY_R4_PASS1_KEEP_PUBLIC_281"
    c_row_rev = "CANARY_R4_PASS1_TO_ROW_REVOKE_281"
    c_ext_site = "CANARY_R4_PASS1_TO_EXT_SITE_REVOKE_281"
    c_ext_mcp = "CANARY_R4_PASS1_TO_EXT_MCP_REVOKE_281"

    def _prepare_batch(dest: Path, *, pass_no: int) -> Path:
        b_dir = _build_req281_batch(dest, release_id=f"rel-r4-pass-{pass_no}")
        cp_p = b_dir / "operational_checkpoint.json"
        cp_d = json.loads(cp_p.read_text(encoding="utf-8"))
        cp_d["refreshed_at"] = f"2026-12-16T1{pass_no}:00:00Z"
        _write_json(cp_p, cp_d)

        def _ev(lbl: str) -> str:
            raw_b = f"REQ-281 R4 hot-reload proof: {lbl}\n".encode("utf-8")
            sha = hashlib.sha256(raw_b).hexdigest()
            (b_dir / "evidence" / f"{sha}.txt").write_bytes(raw_b)
            return sha

        s_keep = _ev(c_keep)
        s_row = _ev(c_row_rev)
        s_site = _ev(c_ext_site)
        s_mcp = _ev(c_ext_mcp)
        s_ctrl = _ev("REQ-281 R4 pass2 revocation order")

        off_rows = [
            json.loads(ln)
            for ln in (b_dir / "official_events.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        off_rows.extend(
            [
                {
                    "schema": "cba-kb.official-event.v1",
                    "event_id": "OFF-281-R4-P2-KEEP",
                    "revision_id": "rev-1",
                    "event_domain": "OFFICIAL_INJURY_REPORT",
                    "season": SEASON_2627,
                    "occurred_date": "2026-12-13",
                    "known_time": "2026-12-13T14:00:00Z",
                    "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                    "authority_tier": "A",
                    "title": f"保留公开通告 {c_keep}",
                    "summary": f"保留公开摘要 {c_keep}",
                    "source_url": "https://www.cbaleague.com/injury/r4-p2-keep",
                    "raw_sha256": s_keep,
                    "person_uids": ["PERS-281000000001"],
                    "organization_ids": [SZ_ORG],
                    "status": "ACTIVE",
                    "visibility": "public_safe",
                    "rights": {"public_export_allowed": True},
                },
                {
                    "schema": "cba-kb.official-event.v1",
                    "event_id": "OFF-281-R4-P2-ROW",
                    "revision_id": "rev-2" if pass_no == 2 else "rev-1",
                    "event_domain": "OFFICIAL_INJURY_REPORT",
                    "season": SEASON_2627,
                    "occurred_date": "2026-12-13",
                    "known_time": "2026-12-13T14:10:00Z",
                    "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                    "authority_tier": "A",
                    "title": f"待行级撤权通告 {c_row_rev}",
                    "summary": f"待行级撤权摘要 {c_row_rev}",
                    "source_url": "https://www.cbaleague.com/injury/r4-p2-row",
                    "raw_sha256": s_row,
                    "person_uids": ["PERS-281000000004"],
                    "organization_ids": [SZ_ORG],
                    "status": "ACTIVE",
                    "visibility": "public_safe",
                    **({"public_site_revoked": True} if pass_no == 2 else {}),
                    "rights": {"public_export_allowed": True},
                },
                {
                    "schema": "cba-kb.official-event.v1",
                    "event_id": "OFF-281-R4-P2-EXT-SITE",
                    "revision_id": "rev-1",
                    "event_domain": "OFFICIAL_INJURY_REPORT",
                    "season": SEASON_2627,
                    "occurred_date": "2026-12-13",
                    "known_time": "2026-12-13T14:20:00Z",
                    "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                    "authority_tier": "A",
                    "title": f"待外部站点撤权通告 {c_ext_site}",
                    "summary": f"待外部站点撤权摘要 {c_ext_site}",
                    "source_url": "https://www.cbaleague.com/injury/r4-p2-ext-site",
                    "raw_sha256": s_site,
                    "person_uids": ["PERS-281000000002"],
                    "organization_ids": [SZ_ORG],
                    "status": "ACTIVE",
                    "visibility": "public_safe",
                    "rights": {"public_export_allowed": True},
                },
                {
                    "schema": "cba-kb.official-event.v1",
                    "event_id": "OFF-281-R4-P2-EXT-MCP",
                    "revision_id": "rev-1",
                    "event_domain": "OFFICIAL_INJURY_REPORT",
                    "season": SEASON_2627,
                    "occurred_date": "2026-12-13",
                    "known_time": "2026-12-13T14:30:00Z",
                    "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                    "authority_tier": "A",
                    "title": f"待外部MCP撤权通告 {c_ext_mcp}",
                    "summary": f"待外部MCP撤权摘要 {c_ext_mcp}",
                    "source_url": "https://www.cbaleague.com/injury/r4-p2-ext-mcp",
                    "raw_sha256": s_mcp,
                    "person_uids": ["PERS-281000000002"],
                    "organization_ids": [SZ_ORG],
                    "status": "ACTIVE",
                    "visibility": "public_safe",
                    "rights": {"public_export_allowed": True},
                },
            ]
        )
        _write_jsonl(b_dir / "official_events.jsonl", off_rows)

        if pass_no == 2:
            _write_jsonl(
                b_dir / "public_rights_revocations.jsonl",
                [
                    {
                        "schema": "cba-kb.public-rights-revocation.v1",
                        "operation_id": "OP-R4-PASS2-SITE",
                        "domain": "official_event",
                        "record_id": "OFF-281-R4-P2-EXT-SITE",
                        "organization_id": SZ_ORG,
                        "channels": ["public_site"],
                        "operated_at": "2026-12-14T15:00:00Z",
                        "source_url": "https://records.req281.test/controls/r4-p2-site",
                        "raw_sha256": s_ctrl,
                    },
                    {
                        "schema": "cba-kb.public-rights-revocation.v1",
                        "operation_id": "OP-R4-PASS2-MCP",
                        "domain": "official_event",
                        "record_id": "OFF-281-R4-P2-EXT-MCP",
                        "organization_id": SZ_ORG,
                        "channels": ["mcp_public"],
                        "operated_at": "2026-12-14T15:05:00Z",
                        "source_url": "https://records.req281.test/controls/r4-p2-mcp",
                        "raw_sha256": s_ctrl,
                    },
                ],
            )
        _write_manifest(b_dir)
        return b_dir

    # Pass 1: all 4 notices are active & public
    b1 = _prepare_batch(tmp_path / "b_pass1", pass_no=1)
    out1 = rt_dir / "engine_gen_pass1"
    instance_refresh.refresh_instance_shards(
        b1,
        out1,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        build_single_bundle=False,
        attestation_key_file=key_file,
    )
    cur_link = rt_dir / "engine_current"
    os.symlink(out1.name, cur_link)

    reload_mgr = ShardedHotReloadManager(
        shard_dir=cur_link / "shards",
        reload_ttl_seconds=3600.0,
        reject_synthetic_stubs=False,
    )
    live_srv = TieredKnowledgeMCPServer(reload_mgr.initial_load(), reload_manager=reload_mgr)
    p1_p4 = _call_jsonrpc(live_srv, "get_research_pack", {"subject": "PERS-281000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    p1_p2 = _call_jsonrpc(live_srv, "get_research_pack", {"subject": "PERS-281000000002", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    assert c_row_rev in json.dumps(p1_p4, ensure_ascii=False)
    assert c_ext_site in json.dumps(p1_p2, ensure_ascii=False)
    assert c_ext_mcp in json.dumps(p1_p2, ensure_ascii=False)

    # Pass 2: revoke OFF-281-R4-P2-ROW (row-level), OFF-281-R4-P2-EXT-SITE (public_site), OFF-281-R4-P2-EXT-MCP (mcp_public)
    b2 = _prepare_batch(tmp_path / "b_pass2", pass_no=2)
    out2 = rt_dir / "engine_gen_pass2"
    rcpt2 = instance_refresh.refresh_instance_shards(
        b2,
        out2,
        history_dirs=[seed_dir],
        previous_output_dir=out1,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
        attestation_key_file=key_file,
    )
    assert rcpt2.get("dirty_cache_reused_persons", 0) >= 1

    hashes_1 = json.loads((out1 / "person_dirty_hashes.json").read_text(encoding="utf-8"))["hashes"]
    hashes_2 = json.loads((out2 / "person_dirty_hashes.json").read_text(encoding="utf-8"))["hashes"]
    assert hashes_1["PERS-281000000004"] != hashes_2["PERS-281000000004"], "Row-level revocation MUST invalidate person dirty hash"
    assert hashes_1["PERS-281000000002"] != hashes_2["PERS-281000000002"], "External revocation MUST invalidate person dirty hash"
    assert hashes_1["PERS-281000000003"] == hashes_2["PERS-281000000003"], "Untouched player MUST retain dirty hash"

    # Pass 2 HTML: 0 hits for row-level public_site_revoked & external channels=["public_site"]
    for hp in sorted((out2 / "public_site").rglob("*.html")):
        ht = hp.read_text(encoding="utf-8")
        assert c_row_rev not in ht, f"Pass 2 stale row-revoked notice remained in HTML {hp.name}"
        assert c_ext_site not in ht, f"Pass 2 stale site-revoked notice remained in HTML {hp.name}"

    # Pass 2 public tarballs (including changes_ledger.json & PPV): 0 hits for ALL 3 revoked canaries
    for tgz in sorted((out2 / "shards").rglob("*.tar.gz")):
        if tgz.name == "internal_overlay.tar.gz":
            continue
        with gzip.GzipFile(fileobj=io.BytesIO(tgz.read_bytes()), mode="rb") as gz:
            with tarfile.open(fileobj=gz, mode="r|") as tf:
                for member in tf:
                    if not member.isfile():
                        continue
                    fobj = tf.extractfile(member)
                    assert fobj is not None
                    mt = fobj.read().decode("utf-8", errors="ignore")
                    for bad in (c_row_rev, c_ext_site, c_ext_mcp):
                        assert bad not in mt, f"Pass 2 {bad} leaked in public shard {tgz.name}:{member.name}"

    # Flip engine_current symlink & trigger POST /internal/reload-shards
    tmp_link = rt_dir / "engine_current.next"
    os.symlink(out2.name, tmp_link)
    os.replace(tmp_link, cur_link)

    status_code, _, body_b = handle_mcp_http_request(
        "POST",
        "/internal/reload-shards",
        {"Authorization": "Bearer <ADMIN_RELOAD_CREDENTIAL>"},
        b"{}",
        server=live_srv,
        reload_manager=reload_mgr,
        admin_credential="<ADMIN_RELOAD_CREDENTIAL>",
    )
    assert status_code == 200
    reload_payload = json.loads(body_b.decode("utf-8"))
    assert reload_payload.get("reloaded") is True

    # Live server after reload-shards MUST return 0 hits for all 3 revoked notices & retain c_keep
    p2_p1 = _call_jsonrpc(live_srv, "get_research_pack", {"subject": "PERS-281000000001", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    p2_p2 = _call_jsonrpc(live_srv, "get_research_pack", {"subject": "PERS-281000000002", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    p2_p4 = _call_jsonrpc(live_srv, "get_research_pack", {"subject": "PERS-281000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    p2_d4 = _call_jsonrpc(live_srv, "get_person_dossier", {"person_uid": "PERS-281000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    p2_d2 = _call_jsonrpc(live_srv, "get_person_dossier", {"person_uid": "PERS-281000000002", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    p2_off = _call_jsonrpc(live_srv, "query_official_events", {"organization_id": SZ_ORG}, auth_context=PUBLIC_AUTH)
    p2_chg = _call_jsonrpc(live_srv, "list_changes", {"limit": 100}, auth_context=PUBLIC_AUTH)

    assert c_keep in json.dumps(p2_p1, ensure_ascii=False)
    after_blob = json.dumps([p2_p1, p2_p2, p2_p4, p2_d4, p2_d2, p2_off, p2_chg], ensure_ascii=False)
    for bad in (c_row_rev, c_ext_site, c_ext_mcp):
        assert bad not in after_blob, f"{bad} leaked on hot-reloaded PUBLIC_AUTH MCP"
        se_after = _call_jsonrpc(live_srv, "search_evidence", {"query": bad}, auth_context=PUBLIC_AUTH)
        assert se_after.get("total_matches") == 0 and bad not in json.dumps([se_after.get("matches"), se_after.get("results")], ensure_ascii=False)


@pytest.mark.parametrize("reverse_revisions", [False, True], ids=["forward_rev1_rev2", "reverse_rev2_rev1"])
def test_req281_r5_p0_01_dual_revision_and_supersedes_pass2_hot_reload_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reverse_revisions: bool,
) -> None:
    """R2-P0-01 (Round 5 multi-revision & supersedes closure): Retaining rev-1 when rev-2 revokes/withdraws (forward or reverse input order) MUST yield 10000 across all 22 non-overlay shard archives, PUBLIC_AUTH MCP, and overlay-disabled loads after Pass 2 hot-reload."""
    from cba_kb.club_sharding import ShardedHotReloadManager
    from cba_kb.mcp_http import handle_mcp_http_request

    seed_dir = _init_seed(tmp_path / "seed")
    key_file = tmp_path / "r5_attest.key"
    key_file.write_bytes(b"r" * 32)
    os.chmod(key_file, 0o600)
    monkeypatch.setenv("CBA_KB_SHARD_ATTESTATION_KEY_FILE", str(key_file))
    rt_dir = tmp_path / "runtime"
    rt_dir.mkdir(parents=True)

    c1 = "CANARY_R5_COL1_PUBLIC_CONTROL_281"
    c2 = "CANARY_R5_COL2_DUAL_REV_SITE_REVOKED_281"
    c3 = "CANARY_R5_COL3_DUAL_REV_RIGHTS_REVOKED_281"
    c4 = "CANARY_R5_COL4_DUAL_REV_CTRL_SITE_281"
    c5 = "CANARY_R5_COL5_DUAL_REV_CTRL_MCP_281"
    c6_sup = "CANARY_R5_COL6_SUPERSEDED_BY_WITHDRAWN_281"
    cols5 = (c1, c2, c3, c4, c5)

    def _prepare_batch(dest: Path, *, pass_no: int) -> Path:
        b_dir = _build_req281_batch(dest, release_id=f"rel-r5-ord{int(reverse_revisions)}-p{pass_no}")
        cp_p = b_dir / "operational_checkpoint.json"
        cp_d = json.loads(cp_p.read_text(encoding="utf-8"))
        cp_d["refreshed_at"] = f"2026-12-16T1{pass_no}:30:00Z"
        _write_json(cp_p, cp_d)

        def _ev(lbl: str) -> str:
            raw_b = f"REQ-281 Round 5 dual-revision proof: {lbl}\n".encode("utf-8")
            sha = hashlib.sha256(raw_b).hexdigest()
            (b_dir / "evidence" / f"{sha}.txt").write_bytes(raw_b)
            return sha

        s1, s2, s3, s4, s5, s6 = _ev(c1), _ev(c2), _ev(c3), _ev(c4), _ev(c5), _ev(c6_sup)
        s6_new = _ev("REQ-281 Round 5 superseding withdrawal notice")
        s_ctrl = _ev("REQ-281 Round 5 signed revocation control")

        base_off = [
            json.loads(ln)
            for ln in (b_dir / "official_events.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]

        def _base_row(eid: str, marker: str, sha: str, uid: str, kt: str = "2026-12-13T10:00:00Z") -> Dict[str, Any]:
            return {
                "schema": "cba-kb.official-event.v1",
                "event_id": eid,
                "revision_id": "rev-1",
                "event_domain": "OFFICIAL_INJURY_REPORT",
                "season": SEASON_2627,
                "occurred_date": "2026-12-13",
                "known_time": kt,
                "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
                "authority_tier": "A",
                "title": f"双修订伤情通告 {marker}",
                "summary": f"双修订伤情摘要 每日观察 {marker}",
                "source_url": f"https://www.cbaleague.com/injury/{eid.lower()}",
                "raw_sha256": sha,
                "person_uids": [uid],
                "organization_ids": [SZ_ORG],
                "status": "ACTIVE",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            }

        r1_col1 = _base_row("OFF-281-R5-COL1", c1, s1, "PERS-281000000001", "2026-12-13T10:00:00Z")
        r1_col2 = _base_row("OFF-281-R5-COL2", c2, s2, "PERS-281000000002", "2026-12-13T10:10:00Z")
        r1_col3 = _base_row("OFF-281-R5-COL3", c3, s3, "PERS-281000000004", "2026-12-13T10:20:00Z")
        r1_col4 = _base_row("OFF-281-R5-COL4", c4, s4, "PERS-281000000002", "2026-12-13T10:30:00Z")
        r1_col5 = _base_row("OFF-281-R5-COL5", c5, s5, "PERS-281000000004", "2026-12-13T10:40:00Z")
        r1_col6 = _base_row("OFF-281-R5-COL6-OLD", c6_sup, s6, "PERS-281000000002", "2026-12-13T10:50:00Z")

        added: List[Dict[str, Any]] = [r1_col1, r1_col2, r1_col3, r1_col4, r1_col5, r1_col6]
        if pass_no == 2:
            r2_col2 = {**r1_col2, "revision_id": "rev-2", "known_time": "2026-12-14T16:10:00Z", "public_site_revoked": True, "rights": {"public_export_allowed": True}}
            r2_col3 = {**r1_col3, "revision_id": "rev-2", "known_time": "2026-12-14T16:20:00Z", "public_rights_revoked": True, "rights": {"public_export_allowed": True}}
            r2_col4 = {**r1_col4, "revision_id": "rev-2", "known_time": "2026-12-14T16:30:00Z", "rights": {"public_export_allowed": True}}
            r2_col5 = {**r1_col5, "revision_id": "rev-2", "known_time": "2026-12-14T16:40:00Z", "rights": {"public_export_allowed": True}}
            r_col6_sup = {
                **r1_col6,
                "event_id": "OFF-281-R5-COL6-NEW",
                "supersedes_event_id": "OFF-281-R5-COL6-OLD",
                "revision_id": "rev-1",
                "known_time": "2026-12-14T16:50:00Z",
                "title": "取代撤稿公告",
                "summary": "原伤情通告经核实予以撤回",
                "raw_sha256": s6_new,
                "status": "WITHDRAWN",
                "rights": {"public_export_allowed": True},
            }
            added.extend([r2_col2, r2_col3, r2_col4, r2_col5, r_col6_sup])
            if reverse_revisions:
                added = list(reversed(added))

            _write_jsonl(
                b_dir / "public_rights_revocations.jsonl",
                [
                    {
                        "schema": "cba-kb.public-rights-revocation.v1",
                        "operation_id": "OP-R5-COL4-SITE",
                        "domain": "official_event",
                        "record_id": "OFF-281-R5-COL4",
                        "organization_id": SZ_ORG,
                        "channels": ["public_site"],
                        "operated_at": "2026-12-14T17:00:00Z",
                        "source_url": "https://records.req281.test/controls/r5-col4",
                        "raw_sha256": s_ctrl,
                    },
                    {
                        "schema": "cba-kb.public-rights-revocation.v1",
                        "operation_id": "OP-R5-COL5-MCP",
                        "domain": "official_event",
                        "record_id": "OFF-281-R5-COL5",
                        "organization_id": SZ_ORG,
                        "channels": ["mcp_public"],
                        "operated_at": "2026-12-14T17:05:00Z",
                        "source_url": "https://records.req281.test/controls/r5-col5",
                        "raw_sha256": s_ctrl,
                    },
                ],
            )

        _write_jsonl(b_dir / "official_events.jsonl", [*base_off, *added])
        _write_manifest(b_dir)
        return b_dir

    # Pass 1: all 5 columns + Col 6 are public (11111)
    b1 = _prepare_batch(tmp_path / "b1", pass_no=1)
    out1 = rt_dir / "engine_gen_r5_p1"
    instance_refresh.refresh_instance_shards(
        b1,
        out1,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        build_single_bundle=False,
        attestation_key_file=key_file,
    )
    cur_link = rt_dir / "engine_current"
    os.symlink(out1.name, cur_link)

    reload_mgr = ShardedHotReloadManager(
        shard_dir=cur_link / "shards",
        reload_ttl_seconds=3600.0,
        reject_synthetic_stubs=False,
    )
    live_srv = TieredKnowledgeMCPServer(reload_mgr.initial_load(), reload_manager=reload_mgr)
    p1_blob = json.dumps(
        [
            _call_jsonrpc(live_srv, "get_research_pack", {"subject": uid, "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
            for uid in ("PERS-281000000001", "PERS-281000000002", "PERS-281000000004")
        ],
        ensure_ascii=False,
    )
    assert [int(m in p1_blob) for m in cols5] == [1, 1, 1, 1, 1]
    assert c6_sup in p1_blob

    # Pass 2: retain rev-1 & append rev-2 revocations / superseding withdrawal -> hot-reload
    b2 = _prepare_batch(tmp_path / "b2", pass_no=2)
    out2 = rt_dir / "engine_gen_r5_p2"
    rcpt2 = instance_refresh.refresh_instance_shards(
        b2,
        out2,
        history_dirs=[seed_dir],
        previous_output_dir=out1,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
        attestation_key_file=key_file,
    )
    assert rcpt2.get("semantic_invariant_violations", 0) == 0
    assert rcpt2.get("dirty_cache_reused_persons", 0) >= 1

    tmp_link = rt_dir / "engine_current.next"
    os.symlink(out2.name, tmp_link)
    os.replace(tmp_link, cur_link)

    st_code, _, body_b = handle_mcp_http_request(
        "POST",
        "/internal/reload-shards",
        {"Authorization": "Bearer <ADMIN_RELOAD_CREDENTIAL>"},
        b"{}",
        server=live_srv,
        reload_manager=reload_mgr,
        admin_credential="<ADMIN_RELOAD_CREDENTIAL>",
    )
    assert st_code == 200 and json.loads(body_b.decode("utf-8")).get("reloaded") is True

    # 1) Unpack ALL 22 non-overlay .tar.gz archives & assert exact 10000 (and 0 for superseded c6_sup)
    non_overlay_tgzs = [p for p in sorted((out2 / "shards").rglob("*.tar.gz")) if p.name != "internal_overlay.tar.gz"]
    assert len(non_overlay_tgzs) == 22
    core_members: Dict[str, str] = {}
    all_pub_shard_chunks: List[str] = []
    for tgz in non_overlay_tgzs:
        with gzip.GzipFile(fileobj=io.BytesIO(tgz.read_bytes()), mode="rb") as gz:
            with tarfile.open(fileobj=gz, mode="r|") as tf:
                for member in tf:
                    if not member.isfile():
                        continue
                    fobj = tf.extractfile(member)
                    assert fobj is not None
                    mt = fobj.read().decode("utf-8", errors="ignore")
                    all_pub_shard_chunks.append(mt)
                    if tgz.name == "shared_core.tar.gz":
                        core_members[member.name] = mt
                    for bad in (c2, c3, c4, c5, c6_sup):
                        assert bad not in mt, f"Stale old revision {bad} leaked in {tgz.name}:{member.name}"

    assert [int(m in core_members.get("official_events.jsonl", "")) for m in cols5] == [1, 0, 0, 0, 0]
    assert [int(m in core_members.get("evidence_corpus.jsonl", "")) for m in cols5] == [1, 0, 0, 0, 0]
    pub_shards_joined = "\n".join(all_pub_shard_chunks)
    assert [int(m in pub_shards_joined) for m in cols5] == [1, 0, 0, 0, 0]

    # 2) Hot-reloaded PUBLIC_AUTH MCP: get_research_pack, search_evidence, dossier, query_official_events, list_changes -> 10000
    p2_packs_blob = json.dumps(
        [
            _call_jsonrpc(live_srv, "get_research_pack", {"subject": uid, "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
            for uid in ("PERS-281000000001", "PERS-281000000002", "PERS-281000000004", SZ_ORG)
        ],
        ensure_ascii=False,
    )
    assert [int(m in p2_packs_blob) for m in cols5] == [1, 0, 0, 0, 0]
    assert c6_sup not in p2_packs_blob

    se_hits = [
        int(_call_jsonrpc(live_srv, "search_evidence", {"query": m}, auth_context=PUBLIC_AUTH).get("total_matches") or 0)
        for m in cols5
    ]
    assert [1 if h > 0 else 0 for h in se_hits] == [1, 0, 0, 0, 0]
    assert (_call_jsonrpc(live_srv, "search_evidence", {"query": c6_sup}, auth_context=PUBLIC_AUTH).get("total_matches") or 0) == 0

    p2_doss_off_blob = json.dumps(
        [
            _call_jsonrpc(live_srv, "get_person_dossier", {"person_uid": "PERS-281000000001", "season": SEASON_2627}, auth_context=PUBLIC_AUTH),
            _call_jsonrpc(live_srv, "get_person_dossier", {"person_uid": "PERS-281000000002", "season": SEASON_2627}, auth_context=PUBLIC_AUTH),
            _call_jsonrpc(live_srv, "get_person_dossier", {"person_uid": "PERS-281000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH),
            _call_jsonrpc(live_srv, "query_official_events", {"organization_id": SZ_ORG}, auth_context=PUBLIC_AUTH),
            _call_jsonrpc(live_srv, "list_changes", {"limit": 100}, auth_context=PUBLIC_AUTH),
        ],
        ensure_ascii=False,
    )
    assert [int(m in p2_doss_off_blob) for m in cols5] == [1, 0, 0, 0, 0]
    assert c6_sup not in p2_doss_off_blob

    # 3) Overlay-disabled load (load_internal_overlay=False): dossier / query_official_events / pack / search MUST ALSO be 10000!
    ds_no_ov = KnowledgeDataset.from_sharded_dir(out2 / "shards", load_internal_overlay=False, attestation_key=b"r" * 32)
    srv_no_ov = TieredKnowledgeMCPServer(ds_no_ov)
    no_ov_blob = json.dumps(
        [
            _call_jsonrpc(srv_no_ov, "get_person_dossier", {"person_uid": "PERS-281000000001", "season": SEASON_2627}, auth_context=PUBLIC_AUTH),
            _call_jsonrpc(srv_no_ov, "get_person_dossier", {"person_uid": "PERS-281000000002", "season": SEASON_2627}, auth_context=PUBLIC_AUTH),
            _call_jsonrpc(srv_no_ov, "get_person_dossier", {"person_uid": "PERS-281000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH),
            _call_jsonrpc(srv_no_ov, "query_official_events", {"organization_id": SZ_ORG}, auth_context=PUBLIC_AUTH),
            _call_jsonrpc(srv_no_ov, "get_research_pack", {"subject": "PERS-281000000002", "season": SEASON_2627}, auth_context=PUBLIC_AUTH),
            _call_jsonrpc(srv_no_ov, "get_research_pack", {"subject": "PERS-281000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH),
        ],
        ensure_ascii=False,
    )
    assert [int(m in no_ov_blob) for m in cols5] == [1, 0, 0, 0, 0]
    assert c6_sup not in no_ov_blob

    # 4) Public site HTML: Col 1 present, Col 2/3/4 & Col 6 == 0 pages, Col 5 (mcp_public-only) retained
    html_pages = [hp.read_text(encoding="utf-8") for hp in sorted((out2 / "public_site").rglob("*.html"))]
    assert sum(c1 in h for h in html_pages) >= 2
    assert sum(c5 in h for h in html_pages) >= 1
    for bad_html in (c2, c3, c4, c6_sup):
        assert sum(bad_html in h for h in html_pages) == 0, f"{bad_html} leaked in Pass 2 HTML"

    # 5) Authorized internal tier (SCOUT_AUTH with overlay) retains rev-1 historical query at as_of before rev-2
    scout_hist = _call_jsonrpc(
        live_srv,
        "query_official_events",
        {"organization_id": SZ_ORG, "as_of": "2026-12-13T12:00:00Z"},
        auth_context=SCOUT_AUTH,
    )
    scout_hist_eids = {e.get("event_id") for e in (scout_hist.get("events") or [])}
    assert {"OFF-281-R5-COL1", "OFF-281-R5-COL2", "OFF-281-R5-COL3", "OFF-281-R5-COL4", "OFF-281-R5-COL5", "OFF-281-R5-COL6-OLD"}.issubset(scout_hist_eids)


def test_req281_r5_p0_01_direct_build_evidence_corpus_propagates_latest_revocation() -> None:
    """R2-P0-01 (Direct evidence_search unit-bypass guard): Calling build_evidence_corpus_records directly without pipeline.py MUST propagate rev-2 revocation/withdrawal onto rev-1 regardless of row order."""
    from cba_kb.evidence_search import build_evidence_corpus_records, tier_can_access_doc

    def _ev_pair(label: str) -> Tuple[str, bytes]:
        b = f"Direct corpus proof {label}\n".encode("utf-8")
        return hashlib.sha256(b).hexdigest(), b

    s_ctrl, b_ctrl = _ev_pair("CTRL_PUBLIC_OK")
    s_rev, b_rev = _ev_pair("REV2_SITE_REVOKED")
    s_wdr, b_wdr = _ev_pair("REV2_WITHDRAWN")
    ev_files = {f"evidence/{s_ctrl}.txt": b_ctrl, f"evidence/{s_rev}.txt": b_rev, f"evidence/{s_wdr}.txt": b_wdr}

    ctrl_r1 = {
        "schema": "cba-kb.official-event.v1",
        "event_id": "OFF-DIR-CTRL",
        "revision_id": "rev-1",
        "event_domain": "OFFICIAL_INJURY_REPORT",
        "occurred_date": "2026-12-13",
        "known_time": "2026-12-13T10:00:00Z",
        "title": "直调对照 CANARY_DIR_CTRL",
        "summary": "直调对照摘要 CANARY_DIR_CTRL",
        "source_url": "https://www.cbaleague.com/injury/dir-ctrl",
        "raw_sha256": s_ctrl,
        "organization_ids": [SZ_ORG],
        "person_uids": ["PERS-281000000001"],
        "status": "ACTIVE",
        "visibility": "public_safe",
        "rights": {"public_export_allowed": True},
    }
    rev_r1 = {
        **ctrl_r1,
        "event_id": "OFF-DIR-REV",
        "raw_sha256": s_rev,
        "title": "直调旧版 CANARY_DIR_REVOKED",
        "summary": "直调旧版摘要 CANARY_DIR_REVOKED",
    }
    rev_r2 = {**rev_r1, "revision_id": "rev-2", "known_time": "2026-12-14T10:00:00Z", "public_site_revoked": True}
    wdr_r1 = {
        **ctrl_r1,
        "event_id": "OFF-DIR-WDR",
        "raw_sha256": s_wdr,
        "title": "直调撤稿旧版 CANARY_DIR_WITHDRAWN",
        "summary": "直调撤稿旧版摘要 CANARY_DIR_WITHDRAWN",
    }
    wdr_r2 = {**wdr_r1, "revision_id": "rev-2", "known_time": "2026-12-14T11:00:00Z", "status": "WITHDRAWN"}

    for rows in (
        [ctrl_r1, rev_r1, rev_r2, wdr_r1, wdr_r2],
        [wdr_r2, wdr_r1, rev_r2, rev_r1, ctrl_r1],
    ):
        docs = build_evidence_corpus_records(official_events_rows=rows, evidence_files=ev_files)
        pub_docs = [d for d in docs if d.get("public_export_allowed") is True or tier_can_access_doc(d, "public")]
        pub_blob = json.dumps(pub_docs, ensure_ascii=False)
        assert "CANARY_DIR_CTRL" in pub_blob
        assert "CANARY_DIR_REVOKED" not in pub_blob
        assert "CANARY_DIR_WITHDRAWN" not in pub_blob

