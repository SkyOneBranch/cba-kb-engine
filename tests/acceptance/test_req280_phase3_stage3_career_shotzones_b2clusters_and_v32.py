"""REQ-280 (v2.8.0 · Phase 3 Stage 3 · Wire Contract v3.2.0) Stage A frozen acceptance tests.

Covers all five REQ-280 acceptance groups end-to-end using 100% synthetic clean-room fixtures:
- T280-01 (E1): Core module slimming (site_and_lineage.py, pipeline.py, entity_and_roster.py, and
  newly extracted helper modules all <= 1,050 lines), static ceilings (refresh_stages/*.py <= 1,500,
  mcp_domains/*.py <= 1,200, instance_refresh.py / mcp_tools.py <= 250), T2 filename ban,
  monkeypatch passthrough, KnowledgeDataset class identity, stdlib-only dependencies, and
  monotonic version >= (2, 8, 0).
- T280-02 (E2): Traceable whitepaper/evidence birth_date injection + B1/B2 dual-track identity
  candidate scorer & cluster exporter v2 (B1_ACTIVE_BRIDGE, B2_RETIRED_SINGLE_CLUB_CLUSTER with
  deterministic PERS-HIST-<16hex>, B2_RETIRED_CROSS_CLUB_REVIEW non-merge guard, --clubs filter,
  .draft.jsonl & overwrite protection, signed_by == "", requires_human_signature=True,
  auto_merged=False, zero person_registry.json mutation).
- T280-03 (E3): Full-career (REGULAR + PLAYOFFS competition_phase coexistence), shot_zone_profile
  (rim / mid_range / three_point with Unknown != 0 and integer 0 preservation via is not None),
  career_seasons_summary, and external_ids projected homologously across HTML portal,
  runtime_index.sqlite3 / sharded MCP get_person_dossier, get_player_form, and get_research_pack
  (retaining 6 v3.1 blocks + v3.2 additions + claims_whitelist registration, INV-17 zero combine
  leakage in public & club_media, < 18 youth YYYY-MM-DD equality, 15-tool lock).
- T280-04 (E4): Per-person dirty_cache input digest closure (Pass 2 cache hit, Pass 3 ancient
  career/shot-zone update forces dirty rebuild with zero stale HTML) and bulk historical career
  first-ingest changes_ledger BULK_HISTORICAL_INGEST anti-spam lock.
- T280-05 (Contract v3.2): docs/contracts/cross_repo_contract_v3_2.json exact schema & values,
  validate_cross_repo_contract_v3_2 validator, and coexistence with v3.json & v3_1.json.
"""
from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any, Dict, List

import pytest

import cba_kb
from cba_kb import instance_refresh, mcp_tools
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.evidence_search import build_changes_ledger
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
BJ_ORG = "ORG-CBA-BEIJING"

SEASON_2627 = "2026-2027"
SEASON_2526 = "2025-2026"
SEASON_1819 = "2018-2019"
SEASON_1617 = "2016-2017"

PUBLIC_AUTH = AuthContext("public", "test-req280-pub", "test:public", True)
MEDIA_AUTH = AuthContext("club_media", "test-req280-media", "test:media", True)
SCOUT_AUTH = AuthContext("club_scout", "test-req280-scout", "test:scout", True)

_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

EXPECTED_CONTRACT_V3_2: Dict[str, Any] = {
    "schema": "cba-kb.cross-repo-contract.v3.2",
    "contract_version": "3.2.0",
    "backward_compatible_with": ["3.1.0", "3.0.0"],
    "transport": "immutable_snapshot_and_one_way_jsonl",
    "min_versions": {
        "cba-kb-collector": "1.1.0",
        "cba-kb-engine": "2.8.0",
        "cba-kb-research-agent": "0.4.0",
    },
    "official_pbp_status": "UNAVAILABLE_404_SEALED",
    "activated_snapshot_extensions_v3_2": [
        "external_entity_ids.jsonl",
        "game_logs_by_season/<season>.jsonl",
        "roster_change_events.jsonl",
    ],
    "career_stats_v3_2_optional_fields": {
        "competition_phase": ["REGULAR", "PLAYOFFS"],
        "rim_fgm": "int | null",
        "rim_fga": "int | null",
        "mid_fgm": "int | null",
        "mid_fga": "int | null",
        "games_started": "int | null",
    },
    "content_envelopes_v3_2_source_kinds": [
        "rss",
        "html_list",
        "json_list",
    ],
    "identity_candidate_draft_v2": {
        "tracks": [
            "B1_ACTIVE_BRIDGE",
            "B2_RETIRED_SINGLE_CLUB_CLUSTER",
            "B2_RETIRED_CROSS_CLUB_REVIEW",
        ],
        "auto_merged": False,
        "requires_human_signature": True,
    },
    "engine_mcp_contract_v3_2": {
        "mcp_tools_count": 15,
        "runtime_sqlite_filename": "runtime_index.sqlite3",
        "runtime_sqlite_zero_wal_shm": True,
        "runtime_sqlite_forbidden_in_tarballs": ["*.sqlite3", "*-wal", "*-shm"],
        "research_pack_v3_2_additions": [
            "career_seasons_summary",
            "shot_zone_profile",
            "external_ids",
        ],
    },
    "agent_mcp_contract_v1": {
        "agent_mcp_tools_count": 5,
        "agent_mcp_tools": [
            "get_briefing_pack",
            "verify_draft",
            "commit_delivery",
            "start_research",
            "get_research_result",
        ],
        "supported_audiences": ["club_scout", "club_media"],
        "entrypoints": ["cli", "agent_mcp", "dingtalk_stream"],
        "anti_self_ingestion_markers": [
            "DERIVED_BRIEFING_DO_NOT_INGEST",
            "cba_kb_generated_briefing",
        ],
    },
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


def _domain_coverage_payload(ts: str) -> Dict[str, Any]:
    sources = {
        k: {"status": "SUCCEEDED", "stale": False, "last_attempt_at": ts, "last_success_at": ts}
        for k in ("domestic", "coaches", "notices", "national_games", "fiba_reports")
    }
    return {
        "schema": "cba-kb.domain-coverage.v1",
        "freshness": {"last_attempt_at": ts, "last_success_at": ts, "stale": False, "sources": sources},
    }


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


def _build_req280_batch(
    batch_dir: Path,
    *,
    extra_career_rows: List[Dict[str, Any]] | None = None,
) -> Path:
    """Build a 100% synthetic clean-room collector batch for REQ-280 E3/E4 testing."""
    batch_dir.mkdir(parents=True, exist_ok=True)
    ev_sha = "c" * 64

    _write_json(
        batch_dir / "operational_checkpoint.json",
        {
            "schema": "cba-kb.operational-checkpoint.v1",
            "release_id": "rel-req280-synth-01",
            "collector_version": "1.1.0",
            "observed_until": "2026-12-14T20:00:00+08:00",
            "coverage_status": "OBSERVED_UNTIL_HORIZON",
        },
    )
    _write_json(
        batch_dir / "organization_profiles.json",
        {"schema": "cba-kb.organization-profiles.v1", "organizations": _all_21_orgs()},
    )

    persons = [
        {
            "person_uid": "PERS-280000000001",
            "canonical_name": "合成鹏城核芯甲",
            "aliases": ["核芯甲"],
            "organization_id": SZ_ORG,
            "primary_organization_id": SZ_ORG,
            "role": "player",
            "career_coverage_mode": "FULL_CBA_CAREER",
            "role_tenures": [
                {"organization_id": SZ_ORG, "season": SEASON_2627, "role": "player", "status": "ACTIVE"}
            ],
        },
        {
            "person_uid": "PERS-280000000002",
            "canonical_name": "合成鹏城梯队新星乙",
            "aliases": ["新星乙"],
            "organization_id": SZ_ORG,
            "primary_organization_id": SZ_ORG,
            "role": "player",
            "role_tenures": [
                {"organization_id": SZ_ORG, "season": SEASON_2627, "role": "youth_player", "status": "ACTIVE"}
            ],
        },
    ]
    _write_json(
        batch_dir / "person_registry.json",
        {"schema": "cba-kb.person-registry.v1", "persons": persons},
    )
    _write_json(
        batch_dir / "person_bio_profiles.json",
        {
            "schema": "cba-kb.person-bio-profiles.v1",
            "profiles": [
                {
                    "person_uid": "PERS-280000000001",
                    "canonical_name": "合成鹏城核芯甲",
                    "birth_date": "1997-05-12",
                    "height_cm": 203,
                    "weight_kg": 98,
                    "native_place": "广东省深圳市",
                    "rights": {"public_export_allowed": True},
                    "visibility": "public_safe",
                },
                {
                    "person_uid": "PERS-280000000002",
                    "canonical_name": "合成鹏城梯队新星乙",
                    "birth_date": "2009-06-18",  # < 18 youth player: 100% equality exact YYYY-MM-DD
                    "height_cm": 196,
                    "weight_kg": 84,
                    "native_place": "广东省惠州市",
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
                "record_key": "VERIFIED-280-001",
                "person_uid": "PERS-280000000001",
                "player": "合成鹏城核芯甲",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "identity_track": "VERIFIED",
                "birth_date": "1997-05-12",
                "height_cm": 203,
            },
            {
                "record_key": "VERIFIED-280-002",
                "person_uid": "PERS-280000000002",
                "player": "合成鹏城梯队新星乙",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "identity_track": "VERIFIED",
                "birth_date": "2009-06-18",
                "height_cm": 196,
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
                    "person_uid": "PERS-280000000001",
                    "player_name": "合成鹏城核芯甲",
                    "status": "ACTIVE",
                },
                {
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "person_uid": "PERS-280000000002",
                    "player_name": "合成鹏城梯队新星乙",
                    "status": "ACTIVE",
                },
            ],
        },
    )

    _write_jsonl(
        batch_dir / "grassroots_registrations_2025.jsonl",
        [
            {
                "person_uid": "PERS-GRASS-280000088",
                "canonical_name": "合成未签字草根戊",
                "birth_date": "2009-11-03",
                "organization_id": SZ_ORG,
                "source_url": "https://official.req280.test/grassroots/88",
            }
        ],
    )

    _write_jsonl(
        batch_dir / "external_entity_ids.jsonl",
        [
            {
                "person_uid": "PERS-280000000001",
                "wikidata_qid": "Q99280001",
                "nationality": "CHN",
                "birth_place": "广东省东莞市",
                "fiba_id": "FIBA-280001",
                "realgm_id": "RGM-280001",
                "proballers_id": "PB-280001",
                "basketball_reference_id": "bref280001",
                "source_url": "https://www.wikidata.org/wiki/Q99280001",
            },
            {
                "person_uid": "PERS-280000000002",
                "wikidata_qid": "Q99280002",
                "nationality": "CHN",
                "birth_place": "广东省惠州市",
                "fiba_id": "FIBA-280002",
                "source_url": "https://www.wikidata.org/wiki/Q99280002",
            },
        ],
    )

    _write_jsonl(
        batch_dir / "roster_change_events.jsonl",
        [
            {
                "event_id": "RCE-280-001",
                "person_uid": "PERS-280000000001",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_type": "CONTRACT_EXTENSION",
                "event_date": "2026-12-01",
                "summary": "合成鹏城核芯甲完成续约注册",
                "source_url": "https://www.cbaleague.com/notice/rce-280-001",
                "is_historical_backfill": False,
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
                "raw_sha256": ev_sha,
                "title": "2026-2027赛季CBA联赛竞赛规程",
                "applicable_domains": ["CBA_5V5"],
            }
        ],
    )

    _write_jsonl(
        batch_dir / "physical_combine_metrics.jsonl",
        [
            {
                "person_uid": "PERS-280000000001",
                "season": SEASON_2627,
                "wingspan_cm": 214.0,
                "standing_reach_cm": 268.5,
                "vertical_jump_cm": 89.0,
                "visibility": "internal_full",
                "source_url": "https://internal.req280.test/combine/001",
            }
        ],
    )

    # Career stats covering:
    # 1) 2018-2019 ancient regular season WITHOUT rim_fgm / mid_fgm (Unknown != 0 -> must stay None!)
    # 2) 2025-2026 REGULAR season WITH normal rim / mid / 3pt shot zones & games_started
    #    total_fga = 200 -> rim 50/80 (0.625, share 0.4), mid 24/60 (0.4, share 0.3), 3pt 24/60 (0.4, share 0.3)
    # 3) 2025-2026 PLAYOFFS season (coexisting in same season 2025-2026!) WITH rim_fgm=0, rim_fga=0
    #    to verify integer 0 is NEVER swallowed by `or` into None!
    # 4) Youth < 18 player 2026-2027 REGULAR season with shot zones
    season_stats: List[Dict[str, Any]] = [
        {
            "person_uid": "PERS-280000000001",
            "player_name": "合成鹏城核芯甲",
            "club": "深圳马可波罗",
            "organization_id": SZ_ORG,
            "team_id": SZ_ORG,
            "competition": "CBA",
            "season": SEASON_1819,
            "competition_phase": "REGULAR",
            "scope": "WHOLE_SEASON",
            "games_played": 30,
            "games_started": None,
            "points_per_game": 10.0,
            "rebounds_per_game": 4.2,
            "assists_per_game": 1.8,
            "points_total": 300,
            "field_goals_made": 110,
            "field_goals_attempted": 240,
            "three_point_made": 30,
            "three_point_attempted": 90,
            "rim_fgm": None,
            "rim_fga": None,
            "mid_fgm": None,
            "mid_fga": None,
            "career_coverage_mode": "FULL_CBA_CAREER",
            "visibility": "public_safe",
        },
        {
            "person_uid": "PERS-280000000001",
            "player_name": "合成鹏城核芯甲",
            "club": "深圳马可波罗",
            "organization_id": SZ_ORG,
            "team_id": SZ_ORG,
            "competition": "CBA",
            "season": SEASON_2526,
            "competition_phase": "REGULAR",
            "scope": "WHOLE_SEASON",
            "games_played": 20,
            "games_started": 18,
            "points_per_game": 13.6,
            "rebounds_per_game": 6.5,
            "assists_per_game": 4.0,
            "points_total": 272,
            "field_goals_made": 98,
            "field_goals_attempted": 200,
            "three_point_made": 24,
            "three_point_attempted": 60,
            "rim_fgm": 50,
            "rim_fga": 80,
            "mid_fgm": 24,
            "mid_fga": 60,
            "career_coverage_mode": "FULL_CBA_CAREER",
            "visibility": "public_safe",
        },
        {
            "person_uid": "PERS-280000000001",
            "player_name": "合成鹏城核芯甲",
            "club": "深圳马可波罗",
            "organization_id": SZ_ORG,
            "team_id": SZ_ORG,
            "competition": "CBA",
            "season": SEASON_2526,
            "competition_phase": "PLAYOFFS",
            "scope": "WHOLE_SEASON",
            "games_played": 4,
            "games_started": 4,
            "points_per_game": 12.0,
            "rebounds_per_game": 5.0,
            "assists_per_game": 3.5,
            "points_total": 48,
            "field_goals_made": 16,
            "field_goals_attempted": 40,
            "three_point_made": 8,
            "three_point_attempted": 20,
            "rim_fgm": 0,
            "rim_fga": 0,
            "mid_fgm": 8,
            "mid_fga": 20,
            "career_coverage_mode": "FULL_CBA_CAREER",
            "visibility": "public_safe",
        },
        {
            "person_uid": "PERS-280000000002",
            "player_name": "合成鹏城梯队新星乙",
            "club": "深圳马可波罗",
            "organization_id": SZ_ORG,
            "team_id": SZ_ORG,
            "competition": "CBA",
            "season": SEASON_2627,
            "competition_phase": "REGULAR",
            "scope": "WHOLE_SEASON",
            "games_played": 5,
            "games_started": 0,
            "points_per_game": 8.0,
            "rebounds_per_game": 3.0,
            "assists_per_game": 1.4,
            "points_total": 40,
            "field_goals_made": 15,
            "field_goals_attempted": 30,
            "three_point_made": 5,
            "three_point_attempted": 10,
            "rim_fgm": 6,
            "rim_fga": 10,
            "mid_fgm": 4,
            "mid_fga": 10,
            "career_coverage_mode": "FULL_CBA_CAREER",
            "visibility": "public_safe",
        },
    ]
    if extra_career_rows:
        season_stats.extend(extra_career_rows)

    _write_json(
        batch_dir / "career_stats.json",
        {"schema": "cba-kb.career-stats.v1", "season_stats": season_stats},
    )

    matches = [
        {
            "game_id": "G-280-01",
            "season": SEASON_2526,
            "game_date": "2026-03-10",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team": "深圳马可波罗",
            "away_team": "广东东阳光",
            "home_score": 108,
            "away_score": 101,
            "status": "FINAL",
            "visibility": "public_safe",
        },
        {
            "game_id": "G-280-02",
            "season": SEASON_2526,
            "game_date": "2026-03-14",
            "home_org_id": GD_ORG,
            "away_org_id": SZ_ORG,
            "home_team": "广东东阳光",
            "away_team": "深圳马可波罗",
            "home_score": 99,
            "away_score": 105,
            "status": "FINAL",
            "visibility": "public_safe",
        },
    ]
    _write_jsonl(batch_dir / "match_results.jsonl", matches)

    game_logs = [
        {
            "game_id": "G-280-01",
            "season": SEASON_2526,
            "game_date": "2026-03-10",
            "person_uid": "PERS-280000000001",
            "player_name": "合成鹏城核芯甲",
            "team_id": SZ_ORG,
            "club": "深圳马可波罗",
            "opponent": "广东东阳光",
            "opponent_org_id": GD_ORG,
            "home_away": "HOME",
            "visibility": "public_safe",
            "metrics": {
                "minutes_played": 34,
                "points": 24,
                "rebounds": 8,
                "assists": 5,
                "turnovers": 2,
                "field_goals_made": 9,
                "field_goals_attempted": 16,
                "three_point_made": 3,
                "three_point_attempted": 6,
                "free_throws_made": 3,
                "free_throws_attempted": 4,
            },
        },
        {
            "game_id": "G-280-02",
            "season": SEASON_2526,
            "game_date": "2026-03-14",
            "person_uid": "PERS-280000000001",
            "player_name": "合成鹏城核芯甲",
            "team_id": SZ_ORG,
            "club": "深圳马可波罗",
            "opponent": "广东东阳光",
            "opponent_org_id": GD_ORG,
            "home_away": "AWAY",
            "visibility": "public_safe",
            "metrics": {
                "minutes_played": 35,
                "points": 26,
                "rebounds": 7,
                "assists": 6,
                "turnovers": 1,
                "field_goals_made": 10,
                "field_goals_attempted": 18,
                "three_point_made": 2,
                "three_point_attempted": 6,
                "free_throws_made": 4,
                "free_throws_attempted": 4,
            },
        },
    ]
    _write_jsonl(batch_dir / "game_logs_by_season" / "2025-2026.jsonl", game_logs)

    _write_jsonl(
        batch_dir / "evidence_chunks.jsonl",
        [
            {
                "chunk_id": "CHK-280-PUB-1",
                "source_id": "SRC-280-PUB-1",
                "origin_source_key": "ORIGIN-280-PUB-1",
                "title": "深圳马可波罗赛季技术总结",
                "text": "合成鹏城核芯甲在篮下与外线展现高效空间构成，成为球队攻防支点。",
                "source_url": "https://www.cbaleague.com/news/280-pub-1",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "public_export_allowed": True,
                "authority_tier": "OFFICIAL_CBA",
                "organization_ids": [SZ_ORG],
                "person_uids": ["PERS-280000000001"],
                "published_at": "2026-12-10T10:00:00+08:00",
            },
            {
                "chunk_id": "CHK-280-INT-1",
                "source_id": "SRC-280-INT-1",
                "origin_source_key": "ORIGIN-280-INT-1",
                "title": "内部球探单人体测机密",
                "text": "INTERNAL_SECRET_COMBINE_280 臂展 214.0cm 站立摸高 268.5cm 仅供球探。",
                "source_url": "https://internal.req280.test/scout/280",
                "visibility": "internal_full",
                "usage_rights_stage": "INTERNAL_MODEL_ALLOWED",
                "public_export_allowed": False,
                "authority_tier": "INTERNAL_SCOUT",
                "organization_ids": [SZ_ORG],
                "person_uids": ["PERS-280000000001"],
                "published_at": "2026-12-11T10:00:00+08:00",
            },
        ],
    )
    _write_json(
        batch_dir / "source_health.json",
        {
            "schema": "cba-kb.source-health.v1",
            "collector_version": "1.1.0",
            "observed_until": "2026-12-14T20:00:00+08:00",
            "domain_slo": {
                "domains": {"games": {"row_count": 2, "row_delta": 2, "zero_growth_days": 0}},
                "shenzhen_orthogonal_net_7d": 3,
                "media_orthogonal_net_7d": 12,
                "distinct_media_sources_7d": 5,
                "slo_warnings": [],
            },
        },
    )
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-14T20:00:00+08:00"))
    _write_manifest(batch_dir)
    return batch_dir


# ---------------------------------------------------------------------------
# T280-01 (E1): Core Module Slimming (<= 1,050 lines) & Static Guardrails
# ---------------------------------------------------------------------------
def test_req280_t01_module_slimming_and_static_guardrails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 1) Three slimmed target modules + newly extracted helper modules MUST exist and be <= 1,050 lines
    slimmed_targets = [
        SRC_PKG / "refresh_stages" / "site_and_lineage.py",
        SRC_PKG / "refresh_stages" / "pipeline.py",
        SRC_PKG / "mcp_domains" / "entity_and_roster.py",
        SRC_PKG / "refresh_stages" / "lineage_receipts.py",
        SRC_PKG / "refresh_stages" / "pipeline_io.py",
        SRC_PKG / "mcp_domains" / "entity_dossier_helpers.py",
    ]
    for mod_path in slimmed_targets:
        assert mod_path.is_file(), f"Required slimmed/helper module missing: {mod_path.name}"
        line_cnt = len(mod_path.read_text(encoding="utf-8").splitlines())
        assert line_cnt <= 1050, f"{mod_path.name} exceeds 1,050-line slimming target ({line_cnt})"

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"].get("dependencies", []) == []
    assert _ver_tuple(pyproject["project"]["version"]) >= (2, 8, 0)
    assert _ver_tuple(cba_kb.__version__) >= (2, 8, 0)

    # 2) Global ceilings & T2 filename bans
    for p in sorted((SRC_PKG / "refresh_stages").glob("*.py")):
        lines = len(p.read_text(encoding="utf-8").splitlines())
        assert lines <= 1500, f"{p.name} exceeds 1,500-line ceiling ({lines})"
        assert not p.name.startswith("drive"), f"Forbidden drive* prefix: {p.name}"
        assert not any(sub in p.name for sub in _T2_FORBIDDEN_SUBSTRINGS), f"Forbidden substring in {p.name}"

    for p in sorted((SRC_PKG / "mcp_domains").glob("*.py")):
        lines = len(p.read_text(encoding="utf-8").splitlines())
        assert lines <= 1200, f"{p.name} exceeds 1,200-line ceiling ({lines})"
        assert not p.name.startswith("drive"), f"Forbidden drive* prefix: {p.name}"
        assert not any(sub in p.name for sub in _T2_FORBIDDEN_SUBSTRINGS), f"Forbidden substring in {p.name}"

    assert len((SRC_PKG / "instance_refresh.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "mcp_tools.py").read_text(encoding="utf-8").splitlines()) <= 250

    # 3) Facade class identity & monkeypatch passthrough
    assert mcp_tools.KnowledgeDataset is dataset_mod.KnowledgeDataset

    intercepted: Dict[str, Any] = {}

    def _fake_build_output(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        intercepted["called"] = True
        out_dir = Path(args[2]) if len(args) > 2 else Path(kwargs["out"])
        out_dir.mkdir(parents=True, exist_ok=True)
        return {"intercepted_by_monkeypatch": True}

    monkeypatch.setattr(instance_refresh, "_build_refresh_output", _fake_build_output)
    seed_dir = _init_seed(tmp_path / "seed_mp")
    batch_dir = _build_req280_batch(tmp_path / "batch_mp")
    mp_res = instance_refresh.refresh_instance_shards(
        batch_dir,
        tmp_path / "out_mp",
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
    )
    assert intercepted.get("called") is True
    assert mp_res.get("intercepted_by_monkeypatch") is True


# ---------------------------------------------------------------------------
# T280-02 (E2): Whitepaper Birth-Date Injection + B1/B2 Dual-Track Scorer v2
# ---------------------------------------------------------------------------
def test_req280_t02_whitepaper_bday_injection_and_b1_b2_identity_clusters(tmp_path: Path) -> None:
    from cba_kb.cli import main as cli_main
    from cba_kb.identity_candidate_scorer import export_scored_identity_candidates_file

    in_dir = tmp_path / "id_input"
    in_dir.mkdir(parents=True, exist_ok=True)

    # 1) Active player PERS-280000000101 in person_registry + bio_profiles (birth_date="1997-05-12")
    _write_json(
        in_dir / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": "PERS-280000000101",
                    "canonical_name": "合成粤锋现役甲",
                    "organization_id": GD_ORG,
                    "primary_organization_id": GD_ORG,
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "player"}],
                }
            ],
        },
    )
    _write_json(
        in_dir / "person_bio_profiles.json",
        {
            "schema": "cba-kb.person-bio-profiles.v1",
            "profiles": [
                {
                    "person_uid": "PERS-280000000101",
                    "canonical_name": "合成粤锋现役甲",
                    "birth_date": "1997-05-12",
                    "height_cm": 202,
                }
            ],
        },
    )

    # Whitepaper evidence chunk mentioning 合成粤锋现役甲 + 1997-05-12, AND another player's different bday
    # to ensure proximity window does NOT cross-contaminate!
    wp_sha = "d" * 64
    _write_jsonl(
        in_dir / "evidence_chunks.jsonl",
        [
            {
                "chunk_id": "CHK-WP-280-01",
                "raw_sha256": wp_sha,
                "source_page": 17,
                "title": "CBA官方白皮书注册球员名录",
                "text": "干扰球员张某（出生日期：1991-01-09，身高188cm）；广东队注册球员：合成粤锋现役甲，出生日期 1997-05-12，身高202cm。",
                "source_url": "https://www.cbaleague.com/whitepaper/2025-p17",
            }
        ],
    )

    # Master rows:
    # - B1 row: active homonym WITHOUT birth_date on master_rows -> must inject 1997-05-12 from whitepaper!
    # - B2 single-club retired veteran: 3 consecutive seasons on GD_ORG (not in person_registry)
    # - B2 cross-club homonym: 2 rows across LN_ORG and BJ_ORG (must route to B2_RETIRED_CROSS_CLUB_REVIEW, never force-merged!)
    _write_jsonl(
        in_dir / "master_rows.jsonl",
        [
            {
                "record_key": "UNDEC-B1-GD-01",
                "player": "合成粤锋现役甲",
                "club": "广东东阳光",
                "organization_id": GD_ORG,
                "season": "2021-2022",
                "birth_date": "",
                "height_cm": 202,
                "identity_track": "UNDECIDED",
            },
            {
                "record_key": "UNDEC-B2-GD-17",
                "player": "合成宏远功勋老将乙",
                "club": "广东东莞银行",
                "organization_id": GD_ORG,
                "season": "2017-2018",
                "height_cm": 198,
                "identity_track": "UNDECIDED",
            },
            {
                "record_key": "UNDEC-B2-GD-18",
                "player": "合成宏远功勋老将乙",
                "club": "广东东莞银行",
                "organization_id": GD_ORG,
                "season": "2018-2019",
                "height_cm": 198,
                "identity_track": "UNDECIDED",
            },
            {
                "record_key": "UNDEC-B2-GD-19",
                "player": "合成宏远功勋老将乙",
                "club": "广东东莞银行",
                "organization_id": GD_ORG,
                "season": "2019-2020",
                "height_cm": 199,
                "identity_track": "UNDECIDED",
            },
            {
                "record_key": "UNDEC-B2-CROSS-LN",
                "player": "合成跨队同名老将丙",
                "club": "辽宁本钢",
                "organization_id": LN_ORG,
                "season": "2017-2018",
                "height_cm": 195,
                "identity_track": "UNDECIDED",
            },
            {
                "record_key": "UNDEC-B2-CROSS-BJ",
                "player": "合成跨队同名老将丙",
                "club": "北京首钢",
                "organization_id": BJ_ORG,
                "season": "2019-2020",
                "height_cm": 195,
                "identity_track": "UNDECIDED",
            },
        ],
    )

    reg_bytes_before = (in_dir / "person_registry.json").read_bytes()

    # Full B1 + B2 CLI run across GD, LN, BJ
    out_all = tmp_path / "all_candidates.draft.jsonl"
    rc = cli_main(
        [
            "export-scored-identity-candidates",
            "--input-dir",
            str(in_dir),
            "--output",
            str(out_all),
            "--include-retired-clusters",
            "--clubs",
            f"{GD_ORG},{LN_ORG},{BJ_ORG}",
        ]
    )
    assert rc == 0
    assert out_all.is_file()
    assert (in_dir / "person_registry.json").read_bytes() == reg_bytes_before

    rows = [json.loads(ln) for ln in out_all.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) >= 3
    for r in rows:
        assert r["signed_by"] == ""
        assert r["requires_human_signature"] is True
        assert r["auto_merged"] is False

    # ① Verify B1_ACTIVE_BRIDGE whitepaper birth_date injection -> score >= 0.75
    b1_rows = [r for r in rows if r.get("track") == "B1_ACTIVE_BRIDGE"]
    assert len(b1_rows) == 1
    b1 = b1_rows[0]
    assert b1["source_row_key"] == "UNDEC-B1-GD-01"
    assert b1["target_person_uid"] == "PERS-280000000101"
    assert b1["score"] >= 0.75
    assert b1["score_breakdown"]["birth_date_match"] == 0.35
    corroborated = b1.get("corroborated_birth_dates") or []
    assert any(
        c.get("birth_date") == "1997-05-12"
        and c.get("chunk_id") == "CHK-WP-280-01"
        and c.get("evidence_raw_sha256") == wp_sha
        for c in corroborated
    )
    assert not any(c.get("birth_date") == "1991-01-09" for c in corroborated)

    # ② Verify B2_RETIRED_SINGLE_CLUB_CLUSTER deterministic PERS-HIST-<16hex> & member_record_keys
    b2_single = [r for r in rows if r.get("track") == "B2_RETIRED_SINGLE_CLUB_CLUSTER"]
    assert len(b2_single) == 1
    s_clust = b2_single[0]
    assert s_clust["target_person_uid"].startswith("PERS-HIST-")
    hex_tail = s_clust["target_person_uid"][len("PERS-HIST-") :]
    assert len(hex_tail) == 16 and all(ch in "0123456789abcdef" for ch in hex_tail)
    assert s_clust["decision"] == "MINT_HISTORICAL_SEED_AND_BRIDGE"
    assert s_clust["bridge_scope"] == "TEN_YEAR_MASTER_ROW"
    assert set(s_clust["member_record_keys"]) == {"UNDEC-B2-GD-17", "UNDEC-B2-GD-18", "UNDEC-B2-GD-19"}

    # ③ Verify B2_RETIRED_CROSS_CLUB_REVIEW split without force-merging
    b2_cross = [r for r in rows if r.get("track") == "B2_RETIRED_CROSS_CLUB_REVIEW"]
    assert len(b2_cross) == 1
    c_clust = b2_cross[0]
    assert not str(c_clust.get("target_person_uid") or "").startswith("PERS-HIST-")
    assert set(c_clust["member_record_keys"]) == {"UNDEC-B2-CROSS-LN", "UNDEC-B2-CROSS-BJ"}

    # ④ Verify --clubs filter (GD_ORG only excludes LN/BJ cross-club homonym)
    out_gd = tmp_path / "gd_only.draft.jsonl"
    rc_gd = cli_main(
        [
            "export-scored-identity-candidates",
            "--input-dir",
            str(in_dir),
            "--output",
            str(out_gd),
            "--include-retired-clusters",
            "--clubs",
            GD_ORG,
        ]
    )
    assert rc_gd == 0
    gd_rows = [json.loads(ln) for ln in out_gd.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(r.get("track") == "B2_RETIRED_SINGLE_CLUB_CLUSTER" for r in gd_rows)
    assert not any(r.get("track") == "B2_RETIRED_CROSS_CLUB_REVIEW" for r in gd_rows)
    # Deterministic PERS-HIST-<16hex> stability check across invocations
    gd_single = next(r for r in gd_rows if r.get("track") == "B2_RETIRED_SINGLE_CLUB_CLUSTER")
    assert gd_single["target_person_uid"] == s_clust["target_person_uid"]

    # ⑤ Non-.draft.jsonl suffix or overwriting existing/authoritative file MUST raise ValueError
    with pytest.raises(ValueError, match="INVALID_CANDIDATE_DRAFT_OUTPUT_SUFFIX"):
        export_scored_identity_candidates_file(in_dir, tmp_path / "bad_suffix.jsonl")
    with pytest.raises(ValueError, match="REFUSE_OVERWRITE"):
        export_scored_identity_candidates_file(in_dir, out_gd)
    with pytest.raises(ValueError, match="REFUSE_OVERWRITE"):
        export_scored_identity_candidates_file(in_dir, in_dir / "person_registry.json")


# ---------------------------------------------------------------------------
# T280-03 (E3): Full Career (REGULAR + PLAYOFFS), Shot Zones & External IDs
# ---------------------------------------------------------------------------
def test_req280_t03_full_career_shot_zones_external_ids_and_youth_equality(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req280_batch(tmp_path / "batch")
    out = tmp_path / "out"

    instance_refresh.refresh_instance_shards(
        batch_dir,
        out,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
    )

    # 1) HTML person page renders ancient 2018-2019, 2025-2026 regular + playoffs, shot zones, external IDs
    p1_html = (out / "public_site" / "persons" / "pers-280000000001.html").read_text(encoding="utf-8")
    assert SEASON_1819 in p1_html, "Ancient 2018-2019 career season must render in person HTML"
    assert SEASON_2526 in p1_html, "2025-2026 career season must render in person HTML"
    assert "季后赛" in p1_html or "PLAYOFFS" in p1_html, "Playoffs career table/rows must render in person HTML"
    assert "Q99280001" in p1_html and "FIBA-280001" in p1_html
    assert "62.5%" in p1_html or "50/80" in p1_html or "篮下" in p1_html, "Shot-zone breakdown must render in HTML"

    # Youth < 18 player HTML retains exact YYYY-MM-DD birth_date ("2009-06-18"), while unbridged PERS-GRASS-* is isolated
    p2_html = (out / "public_site" / "persons" / "pers-280000000002.html").read_text(encoding="utf-8")
    assert "2009-06-18" in p2_html
    assert not (out / "public_site" / "persons" / "pers-grass-280000088.html").exists()

    # 2) Real JSON-RPC calls against sharded MCP server (SQLite + shards)
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)
    assert len(TIERED_TOOL_DEFINITIONS) == 15

    # get_person_dossier: full career (regular + playoffs + ancient), shot_zone_profile, external_ids
    dossier_pub = _call_jsonrpc(
        server,
        "get_person_dossier",
        {"person_uid": "PERS-280000000001"},
        auth_context=PUBLIC_AUTH,
    )
    cs_summary = dossier_pub["career_seasons_summary"]
    assert cs_summary["seasons_count"] == 2  # 2018-2019 and 2025-2026
    assert cs_summary["regular_seasons_count"] == 2
    assert cs_summary["playoff_seasons_count"] == 1
    assert cs_summary["career_games_played"] == 54  # 30 + 20 + 4 (regular & playoffs never overwrite!)
    assert cs_summary["career_points_total"] == 620  # 300 + 272 + 48

    by_season_phase = {(r["season"], r["competition_phase"]): r for r in cs_summary["seasons"]}
    assert (SEASON_1819, "REGULAR") in by_season_phase
    assert (SEASON_2526, "REGULAR") in by_season_phase
    assert (SEASON_2526, "PLAYOFFS") in by_season_phase

    # Unknown != 0 on 2018-2019 ancient season
    s1819 = by_season_phase[(SEASON_1819, "REGULAR")]
    assert s1819["rim_fgm"] is None and s1819["rim_fga"] is None
    assert s1819["mid_fgm"] is None and s1819["mid_fga"] is None
    assert s1819["games_started"] is None
    assert s1819["shot_zone_profile"]["zone_breakdown_available"] is False
    assert s1819["shot_zone_profile"]["rim"]["fgm"] is None
    assert s1819["shot_zone_profile"]["mid_range"]["fg_pct"] is None

    # Exact shot zone math on 2025-2026 REGULAR (50/80 rim = 0.625, share 80/200 = 0.4)
    s2526_reg = by_season_phase[(SEASON_2526, "REGULAR")]
    sz_reg = s2526_reg["shot_zone_profile"]
    assert sz_reg["zone_breakdown_available"] is True
    assert sz_reg["rim"]["fgm"] == 50 and sz_reg["rim"]["fga"] == 80
    assert sz_reg["rim"]["fg_pct"] == 0.625
    assert sz_reg["rim"]["fga_share"] == 0.4
    assert sz_reg["mid_range"]["fg_pct"] == 0.4 and sz_reg["mid_range"]["fga_share"] == 0.3
    assert sz_reg["three_point"]["fg_pct"] == 0.4 and sz_reg["three_point"]["fga_share"] == 0.3

    # Integer 0 preservation on 2025-2026 PLAYOFFS (rim_fgm=0, rim_fga=0 MUST remain 0, not None!)
    s2526_po = by_season_phase[(SEASON_2526, "PLAYOFFS")]
    assert s2526_po["rim_fgm"] == 0 and s2526_po["rim_fga"] == 0
    assert s2526_po["shot_zone_profile"]["rim"]["fgm"] == 0
    assert s2526_po["shot_zone_profile"]["rim"]["fga"] == 0
    assert s2526_po["shot_zone_profile"]["rim"]["fg_pct"] is None  # 0/0 -> fg_pct is None, never ZeroDivisionError
    assert s2526_po["shot_zone_profile"]["rim"]["fga_share"] == 0.0

    assert dossier_pub["external_ids"]["wikidata_qid"] == "Q99280001"
    assert dossier_pub["external_ids"]["fiba_id"] == "FIBA-280001"

    # get_player_form: attaches shot_zone_profile
    form_pub = _call_jsonrpc(
        server,
        "get_player_form",
        {"person_uid": "PERS-280000000001", "season": SEASON_2526},
        auth_context=PUBLIC_AUTH,
    )
    assert "shot_zone_profile" in form_pub
    assert form_pub["shot_zone_profile"]["zone_breakdown_available"] is True
    assert form_pub["shot_zone_profile"]["rim"]["fgm"] == 50

    # get_research_pack: retains 6 v3.1 top-level blocks + adds v3.2 blocks + registers claims_whitelist
    pack_pub = _call_jsonrpc(
        server,
        "get_research_pack",
        {"subject": "PERS-280000000001", "season": SEASON_2526, "opponent": GD_ORG},
        auth_context=PUBLIC_AUTH,
    )
    v31_blocks = {
        "entity_profile",
        "advanced_form",
        "event_timeline",
        "matchup_context",
        "orthogonal_evidence",
        "claims_whitelist",
    }
    v32_additions = {"career_seasons_summary", "shot_zone_profile", "external_ids"}
    assert v31_blocks.issubset(pack_pub.keys())
    assert v32_additions.issubset(pack_pub.keys())
    assert pack_pub["career_seasons_summary"]["career_points_total"] == 620
    assert pack_pub["shot_zone_profile"]["rim"]["fg_pct"] == 0.625
    assert pack_pub["external_ids"]["wikidata_qid"] == "Q99280001"

    wl_metrics = {c.get("metric"): c.get("value") for c in pack_pub["claims_whitelist"] if isinstance(c, dict)}
    assert wl_metrics.get("career_points_total") == 620
    assert wl_metrics.get("career_games_played") == 54
    assert wl_metrics.get("rim_fg_pct") == 0.625

    # 3) Tier privacy guard (INV-17): zero combine / internal_full leakage in BOTH public and club_media!
    pack_media = _call_jsonrpc(
        server,
        "get_research_pack",
        {"subject": "PERS-280000000001", "season": SEASON_2526},
        auth_context=MEDIA_AUTH,
    )
    dossier_media = _call_jsonrpc(
        server,
        "get_person_dossier",
        {"person_uid": "PERS-280000000001"},
        auth_context=MEDIA_AUTH,
    )
    for low_payload in (pack_pub, pack_media, dossier_pub, dossier_media, form_pub):
        dumped = json.dumps(low_payload, ensure_ascii=False)
        assert "wingspan_cm" not in dumped
        assert "268.5" not in dumped
        assert "INTERNAL_SECRET_COMBINE_280" not in dumped

    # club_scout with internal overlay unlocks physical_combine_metrics
    ds_scout = KnowledgeDataset.from_sharded_dir(out / "shards", load_internal_overlay=True)
    server_scout = TieredKnowledgeMCPServer(ds_scout)
    pack_scout = _call_jsonrpc(
        server_scout,
        "get_research_pack",
        {"subject": "PERS-280000000001", "season": SEASON_2526},
        auth_context=SCOUT_AUTH,
    )
    assert pack_scout["entity_profile"].get("physical_combine_metrics")
    assert pack_scout["entity_profile"]["physical_combine_metrics"][0]["wingspan_cm"] == 214.0

    # Youth < 18 player MCP equality (exact birth_date + games_started=0 preserved as integer 0)
    youth_pack = _call_jsonrpc(
        server,
        "get_research_pack",
        {"subject": "PERS-280000000002", "season": SEASON_2627},
        auth_context=PUBLIC_AUTH,
    )
    assert youth_pack["entity_profile"]["birth_date"] == "2009-06-18"
    assert youth_pack["career_seasons_summary"]["seasons"][0]["games_started"] == 0


# ---------------------------------------------------------------------------
# T280-04 (E4): Dirty-Cache Digest Anti-Stale Closure + Bulk Historical Career Lock
# ---------------------------------------------------------------------------
def test_req280_t04_dirty_cache_closure_and_bulk_historical_career_ledger(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed")
    batch1 = _build_req280_batch(tmp_path / "batch1")
    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    out3 = tmp_path / "out3"

    # Pass 1: initial build
    instance_refresh.refresh_instance_shards(batch1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    hashes1 = json.loads((out1 / "person_dirty_hashes.json").read_text(encoding="utf-8"))["hashes"]
    assert SEASON_1617 not in (out1 / "public_site" / "persons" / "pers-280000000001.html").read_text(encoding="utf-8")

    # Pass 2: unchanged inputs -> dirty cache hit
    rec2 = instance_refresh.refresh_instance_shards(
        batch1,
        out2,
        history_dirs=[seed_dir],
        previous_output_dir=out1,
        reject_synthetic_stubs=False,
    )
    assert int(rec2.get("dirty_cache_reused_persons", 0)) >= 2
    hashes2 = json.loads((out2 / "person_dirty_hashes.json").read_text(encoding="utf-8"))["hashes"]
    assert hashes2 == hashes1

    # Pass 3: append ancient 2016-2017 career_stats row ONLY for PERS-280000000001
    batch3 = _build_req280_batch(
        tmp_path / "batch3",
        extra_career_rows=[
            {
                "person_uid": "PERS-280000000001",
                "player_name": "合成鹏城核芯甲",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "team_id": SZ_ORG,
                "competition": "CBA",
                "season": SEASON_1617,
                "competition_phase": "REGULAR",
                "scope": "WHOLE_SEASON",
                "games_played": 25,
                "points_per_game": 7.2,
                "rebounds_per_game": 3.1,
                "assists_per_game": 1.0,
                "points_total": 180,
                "field_goals_made": 70,
                "field_goals_attempted": 150,
                "three_point_made": 10,
                "three_point_attempted": 35,
                "rim_fgm": 42,
                "rim_fga": 70,
                "mid_fgm": 18,
                "mid_fga": 45,
                "career_coverage_mode": "FULL_CBA_CAREER",
                "visibility": "public_safe",
            }
        ],
    )
    rec3 = instance_refresh.refresh_instance_shards(
        batch3,
        out3,
        history_dirs=[seed_dir],
        previous_output_dir=out2,
        reject_synthetic_stubs=False,
    )
    hashes3 = json.loads((out3 / "person_dirty_hashes.json").read_text(encoding="utf-8"))["hashes"]
    assert hashes3["PERS-280000000001"] != hashes2["PERS-280000000001"], "Modified career/shot-zone MUST change dirty_hash"
    assert hashes3["PERS-280000000002"] == hashes2["PERS-280000000002"], "Unchanged player keeps identical dirty_hash"
    assert int(rec3.get("dirty_cache_reused_persons", 0)) >= 1

    p1_html_pass3 = (out3 / "public_site" / "persons" / "pers-280000000001.html").read_text(encoding="utf-8")
    assert SEASON_1617 in p1_html_pass3, "Stale cache leak: newly backfilled 2016-2017 career season missing from HTML!"

    # Bulk historical old-season career backfill MUST mark BULK_HISTORICAL_INGEST and NEVER spam newly_occurred_changes
    changes_doc = json.loads((out3 / "staging" / "changes_ledger.json").read_text(encoding="utf-8"))
    assert changes_doc["generation_kind"] == "BULK_HISTORICAL_INGEST"
    assert not any(
        SEASON_1617 in str(c.get("item_id") or "") or SEASON_1617 in str(c.get("title") or "")
        for c in changes_doc.get("newly_occurred_changes", [])
    )

    # Also verify direct build_changes_ledger call with bulk historical season_stats against previous_dir
    direct_ledger = build_changes_ledger(
        previous_dir=out2,
        current_observed_until="2026-12-14T20:00:00+08:00",
        current_season_stats=json.loads((batch3 / "career_stats.json").read_text(encoding="utf-8"))["season_stats"],
    )
    assert direct_ledger["generation_kind"] == "BULK_HISTORICAL_INGEST"
    assert not any(c.get("domain") == "season_stats" for c in direct_ledger.get("newly_occurred_changes", []))


# ---------------------------------------------------------------------------
# T280-05 (Contract v3.2): Cross-Repo Contract v3.2.0 & Coexistence with v3 / v3.1
# ---------------------------------------------------------------------------
def test_req280_t05_cross_repo_contract_v32_and_three_gen_coexistence() -> None:
    c3_path = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3.json"
    c31_path = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_1.json"
    c32_path = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_2.json"

    assert c3_path.is_file()
    assert c31_path.is_file()
    assert c32_path.is_file(), "docs/contracts/cross_repo_contract_v3_2.json must exist"

    c3 = json.loads(c3_path.read_text(encoding="utf-8"))
    c31 = json.loads(c31_path.read_text(encoding="utf-8"))
    c32 = json.loads(c32_path.read_text(encoding="utf-8"))

    assert c32 == EXPECTED_CONTRACT_V3_2

    assert hasattr(rulesets_and_slo, "validate_cross_repo_contract_v3_2")
    validate_v32 = rulesets_and_slo.validate_cross_repo_contract_v3_2

    assert rulesets_and_slo.validate_cross_repo_contract_v3(c3) == []
    assert rulesets_and_slo.validate_cross_repo_contract_v3_1(c31) == []
    assert validate_v32(c32) == []

    # Negative validation cases must return non-empty error list
    assert len(validate_v32({"contract_version": "0.0.0"})) >= 1
    bad_auto_merge = json.loads(json.dumps(c32))
    bad_auto_merge["identity_candidate_draft_v2"]["auto_merged"] = True
    assert len(validate_v32(bad_auto_merge)) >= 1
    bad_tools = json.loads(json.dumps(c32))
    bad_tools["engine_mcp_contract_v3_2"]["mcp_tools_count"] = 16
    assert len(validate_v32(bad_tools)) >= 1
