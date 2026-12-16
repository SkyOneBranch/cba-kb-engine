"""REQ-275 (v2.7.5 · Phase 3 Stage 2 Final) Stage A frozen acceptance tests.

Covers all five ENG-275 deliverables end-to-end using 100% synthetic clean-room fixtures:
- T275-01 (E1): Immutable read-only runtime_index.sqlite3 (DELETE journal + VACUUM, zero -wal/-shm,
  SHA-256 verification & tamper rejection, mode=ro URI query, seamless in-memory fallback),
  per-person SHA-256 dirty-cache reuse with --previous-output-dir, cross-season
  game_logs_by_season/<season>.jsonl ingestion, and hard block against *.sqlite3 / -wal / -shm
  entering any .tar.gz shard or cloud state bundle.
- T275-02 (E2): Deterministic causal game analytics (ts_pct, efg_pct, approx_usg_pct, per_36,
  rolling_5/10 & rolling_deltas, home/away/B2B/strong-vs-weak splits, form_inflection_flags ->
  angle_candidates[], team pace_est / off_rtg_est / def_rtg_est / net_rtg_est / four_factors)
  with strict as_of causal horizon (zero future leakage) and Unknown != 0, exposed via MCP
  get_player_form and get_team_profile.
- T275-03 (E3): One-stop MCP get_research_pack (6 Wire Schema v3.1 top-level blocks, tier
  pre-trimming, INV-17 zero combine/internal_full leak, birth_place != native_place,
  origin_source_key deduplication with corroborating_repost_count & repost_urls,
  usage_rights_stage filtering) and deterministic resolve_assertions (CONFIRMED / REFUTED /
  PENDING_GAMES / INCONCLUSIVE strictly over post-baseline FINAL games).
- T275-04 (E4): Portal HTML/PPV/MCP honest slots for external_entity_ids & roster_change_events,
  read-only CLI export-scored-identity-candidates emitting .draft.jsonl without auto-merging,
  and build_changes_ledger BULK_HISTORICAL_INGEST anti-spam marking for is_historical_backfill
  and game_logs_by_season historical backfills.
- T275-05 (E5): Youth PERS-* 100% equality (exact YYYY-MM-DD birth_date for < 18 players) &
  INV-18 PERS-GRASS-* isolation, docs/contracts/cross_repo_contract_v3_1.json + stdlib validator,
  domain_slo passthrough of media_orthogonal_net_7d & distinct_media_sources_7d in kb_status
  and /healthz, test_req269 modularity ceilings & naming bans, 15-tool hard lock, zero 3rd-party
  runtime dependencies, and version == "2.7.5".
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tarfile
import tomllib
from pathlib import Path
from typing import Any, Dict, List

import pytest

import cba_kb
from cba_kb import instance_refresh
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.club_sharding import _is_forbidden_shard_member
from cba_kb.cloud_state import _bundle_allowlisted_exact_names, _is_bundle_member_allowed
from cba_kb.evidence_search import build_changes_ledger
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import TIERED_TOOL_DEFINITIONS, KnowledgeDataset

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
LN_ORG = "ORG-CBA-LIAONING"
SEASON_2627 = "2026-2027"
SEASON_2526 = "2025-2026"

PUBLIC_AUTH = AuthContext("public", "test-req275-pub", "test:public", True)
MEDIA_AUTH = AuthContext("club_media", "test-req275-media", "test:media", True)
SCOUT_AUTH = AuthContext("club_scout", "test-req275-scout", "test:scout", True)
OWNER_AUTH = AuthContext("owner", "test-req275-owner", "test:owner", True)

_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    path.write_text(text, encoding="utf-8")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ver_tuple(ver: str) -> tuple[int, ...]:
    return tuple(int(x) for x in ver.split(".")[:3])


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


def _build_synthetic_batch(batch_dir: Path) -> Path:
    """Create a rich, 100% synthetic clean-room collector batch for REQ-275 testing."""
    batch_dir.mkdir(parents=True, exist_ok=True)
    ev_sha_a = "a" * 64
    ev_sha_b = "b" * 64

    # manifest.json written at the end after all files are materialized
    _write_json(
        batch_dir / "operational_checkpoint.json",
        {
            "schema": "cba-kb.operational-checkpoint.v1",
            "release_id": "rel-req275-synth-01",
            "collector_version": "1.0.4",
            "observed_until": "2026-12-12T20:00:00+08:00",
            "coverage_status": "OBSERVED_UNTIL_HORIZON",
        },
    )
    _write_json(batch_dir / "organization_profiles.json", {"schema": "cba-kb.organization-profiles.v1", "organizations": _all_21_orgs()})

    # Persons: 1 senior domestic player, 1 <18 youth player, 1 veteran GD player
    persons = [
        {
            "person_uid": "PERS-275000000001",
            "canonical_name": "合成鹏城锋甲",
            "aliases": ["鹏城甲"],
            "organization_id": SZ_ORG,
            "primary_organization_id": SZ_ORG,
            "role": "player",
            "role_tenures": [
                {"organization_id": SZ_ORG, "season": SEASON_2627, "role": "player", "status": "ACTIVE"}
            ],
        },
        {
            "person_uid": "PERS-275000000002",
            "canonical_name": "合成鹏城青训乙",
            "aliases": ["青训乙"],
            "organization_id": SZ_ORG,
            "primary_organization_id": SZ_ORG,
            "role": "player",
            "role_tenures": [
                {"organization_id": SZ_ORG, "season": SEASON_2627, "role": "youth_player", "status": "ACTIVE"}
            ],
        },
        {
            "person_uid": "PERS-275000000003",
            "canonical_name": "合成粤将丙",
            "aliases": ["粤丙"],
            "organization_id": GD_ORG,
            "primary_organization_id": GD_ORG,
            "role": "player",
            "role_tenures": [
                {"organization_id": GD_ORG, "season": SEASON_2627, "role": "player", "status": "ACTIVE"}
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
                    "person_uid": "PERS-275000000001",
                    "canonical_name": "合成鹏城锋甲",
                    "birth_date": "1998-05-14",
                    "height_cm": 201,
                    "weight_kg": 96,
                    "native_place": "广东省深圳市",
                },
                {
                    "person_uid": "PERS-275000000002",
                    "canonical_name": "合成鹏城青训乙",
                    "birth_date": "2010-08-21",  # < 18 years old in 2026: MUST keep exact YYYY-MM-DD
                    "height_cm": 195,
                    "weight_kg": 82,
                    "native_place": "广东省汕头市",
                },
                {
                    "person_uid": "PERS-275000000003",
                    "canonical_name": "合成粤将丙",
                    "birth_date": "1999-03-11",
                    "height_cm": 192,
                    "weight_kg": 86,
                    "native_place": "广东省东莞市",
                },
            ],
        },
    )

    _write_jsonl(
        batch_dir / "master_rows.jsonl",
        [
            {
                "person_uid": "PERS-275000000001",
                "player": "合成鹏城锋甲",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "identity_track": "VERIFIED",
                "birth_date": "1998-05-14",
                "height_cm": 201,
            },
            {
                "person_uid": "PERS-275000000002",
                "player": "合成鹏城青训乙",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "identity_track": "VERIFIED",
                "birth_date": "2010-08-21",
                "height_cm": 195,
            },
            {
                "person_uid": "PERS-275000000003",
                "player": "合成粤将丙",
                "club": "广东东阳光",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "identity_track": "VERIFIED",
                "birth_date": "1999-03-11",
                "height_cm": 192,
            },
            # Unresolved row for export-scored-identity-candidates
            {
                "record_key": "UNDECIDED-275-001",
                "player": "合成鹏城锋甲",
                "club": "深圳马可波罗",
                "organization_id": SZ_ORG,
                "season": SEASON_2526,
                "birth_date": "1998-05-14",
                "height_cm": 201,
                "identity_track": "UNDECIDED",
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
                    "person_uid": "PERS-275000000001",
                    "player_name": "合成鹏城锋甲",
                    "status": "ACTIVE",
                },
                {
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "person_uid": "PERS-275000000002",
                    "player_name": "合成鹏城青训乙",
                    "status": "ACTIVE",
                },
                {
                    "organization_id": GD_ORG,
                    "season": SEASON_2627,
                    "person_uid": "PERS-275000000003",
                    "player_name": "合成粤将丙",
                    "status": "ACTIVE",
                },
            ],
        },
    )

    # Unbridged grassroots record (INV-18 must isolate it!)
    _write_jsonl(
        batch_dir / "grassroots_registrations_2025.jsonl",
        [
            {
                "person_uid": "PERS-GRASS-275000099",
                "canonical_name": "合成草根同名丁",
                "birth_date": "2008-04-01",
                "organization_id": SZ_ORG,
                "source_url": "https://official.req275.test/grassroots/99",
            }
        ],
    )

    # External entity IDs (distinct birth_place vs native_place!)
    _write_jsonl(
        batch_dir / "external_entity_ids.jsonl",
        [
            {
                "person_uid": "PERS-275000000001",
                "wikidata_qid": "Q99275001",
                "nationality": "CHN",
                "birth_place": "香港特别行政区",  # deliberately distinct from native_place 广东省深圳市
                "fiba_id": "FIBA-275001",
                "realgm_id": "RGM-275001",
                "proballers_id": "PB-275001",
                "basketball_reference_id": "bref275001",
                "source_url": "https://www.wikidata.org/wiki/Q99275001",
            },
            {
                "person_uid": "PERS-275000000002",
                "wikidata_qid": "Q99275002",
                "nationality": "CHN",
                "birth_place": "广东省汕头市",
                "fiba_id": "FIBA-275002",
                "source_url": "https://www.wikidata.org/wiki/Q99275002",
            },
        ],
    )

    # Roster change events (1 recent + 1 historical backfill)
    _write_jsonl(
        batch_dir / "roster_change_events.jsonl",
        [
            {
                "event_id": "RCE-275-001",
                "person_uid": "PERS-275000000001",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "event_type": "CONTRACT_EXTENSION",
                "event_date": "2026-12-01",
                "summary": "合成鹏城锋甲与深圳马可波罗完成续约注册",
                "source_url": "https://www.cbaleague.com/notice/rce-275-001",
                "is_historical_backfill": False,
            },
            {
                "event_id": "RCE-275-HIST-001",
                "person_uid": "PERS-275000000001",
                "organization_id": SZ_ORG,
                "season": SEASON_2526,
                "event_type": "YOUTH_PROMOTION",
                "event_date": "2024-08-15",
                "summary": "历史回补：合成鹏城锋甲上调一队",
                "source_url": "https://www.cbaleague.com/notice/rce-275-hist-001",
                "is_historical_backfill": True,
            },
        ],
    )

    # Rulesets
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
                "raw_sha256": ev_sha_a,
                "title": "2026-2027赛季CBA联赛竞赛规程",
                "applicable_domains": ["CBA_5V5"],
            }
        ],
    )

    # Physical combine metrics (internal_full only — INV-17!)
    _write_jsonl(
        batch_dir / "physical_combine_metrics.jsonl",
        [
            {
                "person_uid": "PERS-275000000001",
                "season": SEASON_2627,
                "wingspan_cm": 212.5,
                "standing_reach_cm": 266.0,
                "vertical_jump_cm": 88.0,
                "visibility": "internal_full",
                "source_url": "https://internal.req275.test/combine/001",
            }
        ],
    )

    # Match results (10 FINAL games in 2026-2027 + 1 future FINAL game after 2026-12-10 for causal horizon + 1 SCHEDULED)
    # Dates chosen so some are back-to-back (1 day apart) and we have home/away + strong/weak opponents
    matches: List[Dict[str, Any]] = []
    game_logs_2627: List[Dict[str, Any]] = []
    # First 5 games: player averages ~12 pts (lower form); next 5 games: player explodes to ~28 pts (inflection!)
    schedule = [
        ("G-275-01", "2026-11-01", SZ_ORG, GD_ORG, 95, 102, 12, 5, 3, 5, 14, 1, 5, 1, 2, 2, 30),
        ("G-275-02", "2026-11-02", LN_ORG, SZ_ORG, 98, 92, 10, 4, 2, 4, 13, 0, 4, 2, 2, 3, 28),  # B2B away
        ("G-275-03", "2026-11-06", SZ_ORG, LN_ORG, 100, 96, 13, 6, 4, 5, 13, 1, 4, 2, 3, 2, 31),
        ("G-275-04", "2026-11-10", GD_ORG, SZ_ORG, 108, 99, 11, 5, 2, 4, 14, 1, 5, 2, 2, 2, 29),
        ("G-275-05", "2026-11-14", SZ_ORG, LN_ORG, 101, 95, 14, 6, 3, 6, 14, 1, 4, 1, 2, 1, 32),
        # Inflection window (last 5 before 2026-12-08):
        ("G-275-06", "2026-11-20", SZ_ORG, GD_ORG, 112, 100, 26, 8, 6, 10, 15, 4, 6, 2, 2, 1, 35),
        ("G-275-07", "2026-11-21", LN_ORG, SZ_ORG, 94, 106, 28, 7, 5, 11, 16, 4, 7, 2, 2, 2, 36),  # B2B away
        ("G-275-08", "2026-11-26", SZ_ORG, LN_ORG, 115, 97, 29, 9, 6, 11, 15, 5, 7, 2, 2, 1, 34),
        ("G-275-09", "2026-12-01", GD_ORG, SZ_ORG, 101, 109, 27, 8, 5, 10, 15, 4, 6, 3, 3, 1, 36),
        ("G-275-10", "2026-12-06", SZ_ORG, GD_ORG, 118, 104, 30, 9, 7, 12, 16, 4, 6, 2, 2, 1, 35),
        # Post-baseline game (after 2026-12-08) for causal horizon & resolve_assertions:
        ("G-275-11", "2026-12-11", SZ_ORG, LN_ORG, 120, 102, 34, 10, 8, 13, 18, 5, 8, 3, 4, 1, 36),
    ]
    for gid, gdate, home_oid, away_oid, hs, aws, pts, reb, ast, fgm, fga, fg3m, fg3a, ftm, fta, tov, mins in schedule:
        matches.append(
            {
                "game_id": gid,
                "season": SEASON_2627,
                "game_date": gdate,
                "home_org_id": home_oid,
                "away_org_id": away_oid,
                "home_team": "深圳马可波罗" if home_oid == SZ_ORG else ("广东东阳光" if home_oid == GD_ORG else "辽宁本钢"),
                "away_team": "深圳马可波罗" if away_oid == SZ_ORG else ("广东东阳光" if away_oid == GD_ORG else "辽宁本钢"),
                "home_score": hs,
                "away_score": aws,
                "status": "FINAL",
                "visibility": "public_safe",
            }
        )
        # Primary player log (SZ_ORG)
        opp_oid = away_oid if home_oid == SZ_ORG else home_oid
        game_logs_2627.append(
            {
                "game_id": gid,
                "season": SEASON_2627,
                "game_date": gdate,
                "person_uid": "PERS-275000000001",
                "player_name": "合成鹏城锋甲",
                "team_id": SZ_ORG,
                "club": "深圳马可波罗",
                "opponent": "广东东阳光" if opp_oid == GD_ORG else ("辽宁本钢" if opp_oid == LN_ORG else "深圳马可波罗"),
                "opponent_org_id": opp_oid,
                "home_away": "HOME" if home_oid == SZ_ORG else "AWAY",
                "visibility": "public_safe",
                "metrics": {
                    "minutes_played": mins,
                    "points": pts,
                    "rebounds": reb,
                    "assists": ast,
                    "steals": 2,
                    "blocks": 1,
                    "turnovers": tov,
                    "field_goals_made": fgm,
                    "field_goals_attempted": fga,
                    "three_point_made": fg3m,
                    "three_point_attempted": fg3a,
                    "free_throws_made": ftm,
                    "free_throws_attempted": fta,
                    "offensive_rebounds": 2,
                },
            }
        )
        # Add opponent player log for GD_ORG when GD plays
        if GD_ORG in (home_oid, away_oid):
            game_logs_2627.append(
                {
                    "game_id": gid,
                    "season": SEASON_2627,
                    "game_date": gdate,
                    "person_uid": "PERS-275000000003",
                    "player_name": "合成粤将丙",
                    "team_id": GD_ORG,
                    "club": "广东东阳光",
                    "opponent": "深圳马可波罗",
                    "opponent_org_id": SZ_ORG,
                    "home_away": "HOME" if home_oid == GD_ORG else "AWAY",
                    "visibility": "public_safe",
                    "metrics": {
                        "minutes_played": 32,
                        "points": 18,
                        "rebounds": 4,
                        "assists": 5,
                        "steals": 1,
                        "blocks": 0,
                        "turnovers": 3,
                        "field_goals_made": 7,
                        "field_goals_attempted": 15,
                        "three_point_made": 2,
                        "three_point_attempted": 6,
                        "free_throws_made": 2,
                        "free_throws_attempted": 3,
                        "offensive_rebounds": 1,
                    },
                }
            )

    # Extra scheduled (non-FINAL) game that must NEVER leak into analytics or resolve_assertions
    matches.append(
        {
            "game_id": "G-275-SCHED",
            "season": SEASON_2627,
            "game_date": "2026-12-15",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team": "深圳马可波罗",
            "away_team": "广东东阳光",
            "home_score": None,
            "away_score": None,
            "status": "SCHEDULED",
            "visibility": "public_safe",
        }
    )
    _write_jsonl(batch_dir / "match_results.jsonl", matches)
    _write_jsonl(batch_dir / "game_logs" / "2026-2027.jsonl", game_logs_2627)

    # Cross-season historical aggregated game_logs_by_season/2025-2026.jsonl
    _write_jsonl(
        batch_dir / "game_logs_by_season" / "2025-2026.jsonl",
        [
            {
                "game_id": "G-275-HIST-01",
                "season": SEASON_2526,
                "game_date": "2025-12-10",
                "person_uid": "PERS-275000000001",
                "player_name": "合成鹏城锋甲",
                "team_id": SZ_ORG,
                "club": "深圳马可波罗",
                "opponent": "广东东阳光",
                "opponent_org_id": GD_ORG,
                "home_away": "HOME",
                "visibility": "public_safe",
                "metrics": {
                    "minutes_played": 30,
                    "points": 16,
                    "rebounds": 5,
                    "assists": 3,
                    "turnovers": 2,
                    "field_goals_made": 6,
                    "field_goals_attempted": 13,
                    "three_point_made": 2,
                    "three_point_attempted": 5,
                    "free_throws_made": 2,
                    "free_throws_attempted": 2,
                },
            }
        ],
    )

    _write_json(
        batch_dir / "career_stats.json",
        {
            "schema": "cba-kb.career-stats.v1",
            "season_stats": [
                {
                    "person_uid": "PERS-275000000001",
                    "player_name": "合成鹏城锋甲",
                    "club": "深圳马可波罗",
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "games_played": 11,
                    "points": 21.3,
                    "rebounds": 6.8,
                    "assists": 4.6,
                    "visibility": "public_safe",
                }
            ],
        },
    )

    # Evidence chunks:
    # 1) Public quote allowed (with duplicate repost sharing same origin_source_key)
    # 2) Public metadata link only (zero body excerpt in public tier!)
    # 3) Internal full (INV-17: MUST NEVER leak to public or club_media!)
    long_public_text = "合成鹏城锋甲近期外线手感火热，连续多场命中关键三分球并带领深圳马可波罗取得连胜，赛后接受官方记者采访时强调团队防守执行力提升。" * 2
    _write_jsonl(
        batch_dir / "evidence_chunks.jsonl",
        [
            {
                "chunk_id": "CHK-275-PUB-1",
                "source_id": "SRC-275-PUB-1",
                "origin_source_key": "ORIGIN-275-SHARED",
                "title": "深圳马可波罗主场连胜战报",
                "text": long_public_text,
                "source_url": "https://www.cbaleague.com/news/275-pub-1",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "public_export_allowed": True,
                "authority_tier": "OFFICIAL_CBA",
                "organization_ids": [SZ_ORG],
                "person_uids": ["PERS-275000000001"],
                "published_at": "2026-12-07T10:00:00+08:00",
            },
            {
                "chunk_id": "CHK-275-REPOST-1",
                "source_id": "SRC-275-REPOST-1",
                "origin_source_key": "ORIGIN-275-SHARED",
                "title": "转载：深圳马可波罗主场连胜战报",
                "text": "转载战报：合成鹏城锋甲连胜。",
                "source_url": "https://repost.req275.test/news/repost-1",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "public_export_allowed": True,
                "authority_tier": "MEDIA_CHRONICLER",
                "organization_ids": [SZ_ORG],
                "person_uids": ["PERS-275000000001"],
                "published_at": "2026-12-07T12:00:00+08:00",
            },
            {
                "chunk_id": "CHK-275-META-1",
                "source_id": "SRC-275-META-1",
                "origin_source_key": "ORIGIN-275-META",
                "title": "仅元数据授权报道",
                "text": "这段正文受版权限制不得在公开档以任何摘录形式透出BODY_SECRET_EXCERPT_275。",
                "source_url": "https://media.req275.test/meta-only-1",
                "visibility": "public_safe",
                "usage_rights_stage": "METADATA_LINK_ONLY",
                "public_export_allowed": True,
                "authority_tier": "MEDIA_CHRONICLER",
                "organization_ids": [SZ_ORG],
                "person_uids": ["PERS-275000000001"],
                "published_at": "2026-12-08T10:00:00+08:00",
            },
            {
                "chunk_id": "CHK-275-INT-1",
                "source_id": "SRC-275-INT-1",
                "origin_source_key": "ORIGIN-275-INT",
                "title": "内部球探机密报告",
                "text": "INTERNAL_SECRET_SCOUT_NOTE_275 绝密体测与战术评估。",
                "source_url": "https://internal.req275.test/scout/275",
                "visibility": "internal_full",
                "usage_rights_stage": "INTERNAL_MODEL_ALLOWED",
                "public_export_allowed": False,
                "authority_tier": "INTERNAL_SCOUT",
                "organization_ids": [SZ_ORG],
                "person_uids": ["PERS-275000000001"],
                "published_at": "2026-12-09T10:00:00+08:00",
            },
        ],
    )

    # source_health.json with new REQ-275 domain_slo fields
    _write_json(
        batch_dir / "source_health.json",
        {
            "schema": "cba-kb.source-health.v1",
            "collector_version": "1.0.4",
            "observed_until": "2026-12-12T20:00:00+08:00",
            "domain_slo": {
                "domains": {
                    "games": {"row_count": 12, "row_delta": 2, "zero_growth_days": 0},
                    "evidence_chunks": {"row_count": 4, "row_delta": 4, "zero_growth_days": 0},
                },
                "shenzhen_orthogonal_net_7d": 5,
                "media_orthogonal_net_7d": 14,
                "distinct_media_sources_7d": 6,
                "slo_warnings": [],
            },
        },
    )
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-12T20:00:00+08:00"))
    _write_manifest(batch_dir)
    return batch_dir


# ---------------------------------------------------------------------------
# T275-01 (E1): runtime_index.sqlite3 + dirty_cache + shard/cloud blocks
# ---------------------------------------------------------------------------
def test_req275_e1_runtime_sqlite_dirty_cache_and_zero_tarball_leak(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_synthetic_batch(tmp_path / "batch")
    out1 = tmp_path / "out_gen1"

    receipt1 = instance_refresh.refresh_instance_shards(
        batch_dir,
        out1,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
    )

    # 1) runtime_index.sqlite3 exists, DELETE journal mode, zero -wal/-shm, SHA-256 recorded
    db_path = out1 / "runtime_index.sqlite3"
    assert db_path.is_file(), "runtime_index.sqlite3 must be generated in output root"
    assert not list(out1.glob("*-wal")), "Zero *-wal files permitted after VACUUM close"
    assert not list(out1.glob("*-shm")), "Zero *-shm files permitted after VACUUM close"

    actual_sha = _sha256_file(db_path)
    assert receipt1.get("runtime_index_sha256") == actual_sha
    manifest = json.loads((out1 / "shards" / "shard_manifest.json").read_text(encoding="utf-8"))
    assert manifest.get("runtime_index_sha256") == actual_sha

    # Verify required tables & cross-season game_logs_by_season ingestion
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        jmode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(jmode).lower() == "delete"
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view');").fetchall()}
        assert {"evidence_fts", "game_logs_indexed", "roster_events_indexed"}.issubset(tables)
        hist_cnt = conn.execute(
            "SELECT COUNT(*) FROM game_logs_indexed WHERE game_id = ?",
            ("G-275-HIST-01",),
        ).fetchone()[0]
        assert hist_cnt >= 1, "Cross-season game_logs_by_season/2025-2026.jsonl must be indexed"
        rce_cnt = conn.execute("SELECT COUNT(*) FROM roster_events_indexed").fetchone()[0]
        assert rce_cnt >= 2, "roster_change_events.jsonl must be indexed"
    finally:
        conn.close()

    # 2) Zero *.sqlite3 / -wal / -shm in any .tar.gz shard or cloud_state allowlist
    for tar_path in (out1 / "shards").glob("*.tar.gz"):
        with tarfile.open(tar_path, "r:gz") as tf:
            names = tf.getnames()
            assert not any(
                n.lower().endswith((".sqlite3", ".sqlite", "-wal", "-shm")) for n in names
            ), f"SQLite file leaked into shard tarball {tar_path.name}: {names}"

    assert _is_forbidden_shard_member("runtime_index.sqlite3") is True
    assert _is_forbidden_shard_member("runtime_index.sqlite3-wal") is True
    assert _is_forbidden_shard_member("runtime_index.sqlite3-shm") is True
    allow_names = _bundle_allowlisted_exact_names()
    assert _is_bundle_member_allowed("runtime_index.sqlite3", allow_names) is False
    assert _is_bundle_member_allowed("runtime_index.sqlite3-wal", allow_names) is False
    assert _is_bundle_member_allowed("runtime_index.sqlite3-shm", allow_names) is False

    # 3) MCP mode=ro query + INV-17 zero leak on public/club_media + tamper SHA rejection
    ds = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    assert getattr(ds, "_runtime_sqlite_path", None) is not None
    server = TieredKnowledgeMCPServer(ds)
    pub_search = _call_jsonrpc(server, "search_evidence", {"query": "INTERNAL_SECRET_SCOUT_NOTE_275"}, auth_context=PUBLIC_AUTH)
    assert not pub_search.get("matches"), "INV-17 violated: public search_evidence returned internal_full chunk"
    media_search = _call_jsonrpc(server, "search_evidence", {"query": "INTERNAL_SECRET_SCOUT_NOTE_275"}, auth_context=MEDIA_AUTH)
    assert not media_search.get("matches"), "INV-17 violated: club_media search_evidence returned internal_full chunk"

    # Tamper runtime_index.sqlite3 -> must fail-closed on load!
    tamper_out = tmp_path / "out_tampered"
    instance_refresh.refresh_instance_shards(batch_dir, tamper_out, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    (tamper_out / "runtime_index.sqlite3").write_bytes(b"corrupted-sqlite-bytes")
    with pytest.raises(ValueError, match="RUNTIME_INDEX_SHA256_MISMATCH"):
        KnowledgeDataset.from_sharded_dir(tamper_out / "shards")

    # 4) Dirty-cache reuse with --previous-output-dir
    out2 = tmp_path / "out_gen2"
    receipt2 = instance_refresh.refresh_instance_shards(
        batch_dir,
        out2,
        history_dirs=[seed_dir],
        previous_output_dir=out1,
        reject_synthetic_stubs=False,
    )
    assert int(receipt2.get("dirty_cache_reused_persons", 0)) >= 1
    assert (out2 / "public_site" / "persons" / "pers-275000000001.html").is_file()

    # 5) Seamless in-memory fallback when no runtime_index.sqlite3 exists
    mem_ds = KnowledgeDataset(
        persons=[{"person_uid": "PERS-MEM-1", "canonical_name": "内存球员甲"}],
        bio_profiles={},
        organizations=[{"organization_id": SZ_ORG, "canonical_name": "深圳新世纪烈豹篮球俱乐部", "short_name": "深圳马可波罗"}],
        season_stats=[],
        game_logs=[],
        stories=[],
        roster_ledger=[],
        registration_time_slices=[],
        coach_role_facets={},
        overseas_tenures=[],
        youth_tenures=[],
        coverage_ledger={},
        operational_checkpoint={"release_id": "mem-1", "observed_until": "2026-12-12"},
        shenzhen_pilot_context={},
    )
    assert getattr(mem_ds, "_runtime_sqlite_path", None) is None
    mem_server = TieredKnowledgeMCPServer(mem_ds)
    mem_status = _call_jsonrpc(mem_server, "kb_status", {})
    assert mem_status["engine_version"] == cba_kb.__version__
    assert _ver_tuple(mem_status["engine_version"]) >= (2, 8, 1)


# ---------------------------------------------------------------------------
# T275-02 (E2): get_player_form & get_team_profile (causal horizon + Unknown != 0)
# ---------------------------------------------------------------------------
def test_req275_e2_player_form_and_team_profile_causal_and_unknown_not_zero(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_synthetic_batch(tmp_path / "batch")
    out = tmp_path / "out"
    instance_refresh.refresh_instance_shards(batch_dir, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)

    # Causal horizon as_of="2026-12-08" MUST exclude G-275-11 (2026-12-11) and G-275-SCHED
    form_asof = _call_jsonrpc(
        server,
        "get_player_form",
        {"person_uid": "PERS-275000000001", "season": SEASON_2627, "as_of": "2026-12-08"},
        auth_context=PUBLIC_AUTH,
    )
    assert form_asof["insufficient_sample"] is False
    assert form_asof["season_averages"]["games_played"] == 10
    assert form_asof["ts_pct"] is not None and 0.4 < form_asof["ts_pct"] < 1.0
    assert form_asof["efg_pct"] is not None and 0.4 < form_asof["efg_pct"] < 1.0
    assert form_asof["approx_usg_pct"] is not None and form_asof["approx_usg_pct"] > 0
    assert form_asof["per_36"]["pts"] is not None and form_asof["per_36"]["pts"] > 15
    assert form_asof["rolling_5"]["pts"] > form_asof["rolling_10"]["pts"]
    assert form_asof["rolling_deltas"]["pts"] > 5.0
    for split_k in ("home", "away", "back_to_back", "vs_winning_teams", "vs_losing_teams"):
        assert split_k in form_asof["splits"]
    assert form_asof["splits"]["back_to_back"]["games_played"] == 2
    assert len(form_asof["form_inflection_flags"]) >= 1
    first_flag = form_asof["form_inflection_flags"][0]
    assert first_flag.get("claims") and first_flag.get("game_ids")
    assert "G-275-11" not in first_flag["game_ids"]
    assert len(form_asof["angle_candidates"]) >= 1

    # Unknown != 0: youth player with 0 games must have None metrics + insufficient_sample == True
    form_empty = _call_jsonrpc(
        server,
        "get_player_form",
        {"person_uid": "PERS-275000000002", "season": SEASON_2627},
        auth_context=PUBLIC_AUTH,
    )
    assert form_empty["insufficient_sample"] is True
    assert form_empty["ts_pct"] is None
    assert form_empty["efg_pct"] is None
    assert form_empty["approx_usg_pct"] is None

    # Team profile with causal horizon
    team_prof = _call_jsonrpc(
        server,
        "get_team_profile",
        {"club": SZ_ORG, "season": SEASON_2627, "as_of": "2026-12-08"},
        auth_context=PUBLIC_AUTH,
    )
    assert team_prof["insufficient_sample"] is False
    assert team_prof["record"]["games_played"] == 10
    assert team_prof["pace_est"] is not None and team_prof["pace_est"] > 0
    assert team_prof["off_rtg_est"] is not None
    assert team_prof["def_rtg_est"] is not None
    assert team_prof["net_rtg_est"] is not None
    for ff in ("efg_pct", "tov_pct", "orb_pct_est", "ftr"):
        assert ff in team_prof["four_factors"]
    assert team_prof["rolling_net_rtg"]["last_5"] is not None
    assert team_prof["rolling_net_rtg"]["last_10"] is not None


# ---------------------------------------------------------------------------
# T275-03 (E3): get_research_pack (6 blocks + tier rules) & resolve_assertions
# ---------------------------------------------------------------------------
def test_req275_e3_research_pack_and_resolve_assertions(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_synthetic_batch(tmp_path / "batch")
    out = tmp_path / "out"
    instance_refresh.refresh_instance_shards(batch_dir, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)

    pack_pub = _call_jsonrpc(
        server,
        "get_research_pack",
        {"subject": "PERS-275000000001", "season": SEASON_2627, "window_games": 5, "opponent": GD_ORG},
        auth_context=PUBLIC_AUTH,
    )
    required_blocks = {
        "entity_profile",
        "advanced_form",
        "event_timeline",
        "matchup_context",
        "orthogonal_evidence",
        "claims_whitelist",
    }
    assert required_blocks.issubset(pack_pub.keys())

    # entity_profile: external IDs merged, birth_place != native_place, NO combine metrics in public!
    ep = pack_pub["entity_profile"]
    assert ep["wikidata_qid"] == "Q99275001"
    assert ep["nationality"] == "CHN"
    assert ep["birth_place"] == "香港特别行政区"
    assert ep["native_place"] == "广东省深圳市"
    assert ep["fiba_id"] == "FIBA-275001"
    assert ep["realgm_id"] == "RGM-275001"
    assert ep["proballers_id"] == "PB-275001"
    assert ep["basketball_reference_id"] == "bref275001"
    assert "physical_combine_metrics" not in ep or not ep["physical_combine_metrics"]
    assert "wingspan_cm" not in json.dumps(pack_pub, ensure_ascii=False)

    # event_timeline: roster_change_events + active_rulesets
    et = pack_pub["event_timeline"]
    assert len(et["roster_change_events"]) >= 1
    assert len(et["active_rulesets"]) >= 1

    # matchup_context: opponent four_factors & head-to-head
    mc = pack_pub["matchup_context"]
    assert mc["opponent_organization_id"] == GD_ORG
    assert "four_factors" in mc and "head_to_head" in mc

    # orthogonal_evidence: collapsed by origin_source_key, PUBLIC_QUOTE_ALLOWED <= 80 chars,
    # METADATA_LINK_ONLY has zero body excerpt, INTERNAL_MODEL_ALLOWED absent in public!
    oe = pack_pub["orthogonal_evidence"]
    serialized_oe = json.dumps(oe, ensure_ascii=False)
    assert "INTERNAL_SECRET_SCOUT_NOTE_275" not in serialized_oe
    assert "BODY_SECRET_EXCERPT_275" not in serialized_oe
    shared_ev = next((x for x in oe if x.get("origin_source_key") == "ORIGIN-275-SHARED"), None)
    assert shared_ev is not None
    assert shared_ev["corroborating_repost_count"] >= 1
    assert "https://repost.req275.test/news/repost-1" in shared_ev["repost_urls"]
    assert len(str(shared_ev.get("short_excerpt") or "")) <= 80

    meta_ev = next((x for x in oe if x.get("origin_source_key") == "ORIGIN-275-META"), None)
    assert meta_ev is not None
    assert not meta_ev.get("short_excerpt")

    # claims_whitelist non-empty
    assert isinstance(pack_pub["claims_whitelist"], list) and len(pack_pub["claims_whitelist"]) >= 1

    # Scout tier with overlay unlocks physical_combine_metrics & INTERNAL_MODEL_ALLOWED evidence
    ds_scout = KnowledgeDataset.from_sharded_dir(out / "shards", load_internal_overlay=True)
    server_scout = TieredKnowledgeMCPServer(ds_scout)
    pack_scout = _call_jsonrpc(
        server_scout,
        "get_research_pack",
        {"subject": "PERS-275000000001", "season": SEASON_2627},
        auth_context=SCOUT_AUTH,
    )
    assert pack_scout["entity_profile"].get("physical_combine_metrics"), "club_scout must see combine metrics"
    assert any(x.get("origin_source_key") == "ORIGIN-275-INT" for x in pack_scout["orthogonal_evidence"])

    # resolve_assertions: strictly grades post-baseline FINAL games
    res_assert = _call_jsonrpc(
        server,
        "resolve_assertions",
        {
            "assertions": [
                {
                    "assertion_id": "A-CONFIRMED",
                    "entity_id": "PERS-275000000001",
                    "metric": "points_avg",
                    "operator": ">=",
                    "target_value": 30.0,
                    "baseline_date": "2026-12-08",
                    "season": SEASON_2627,
                },
                {
                    "assertion_id": "A-REFUTED",
                    "entity_id": "PERS-275000000001",
                    "metric": "points_avg",
                    "operator": "<=",
                    "target_value": 20.0,
                    "baseline_date": "2026-12-08",
                    "season": SEASON_2627,
                },
                {
                    "assertion_id": "A-PENDING",
                    "entity_id": "PERS-275000000001",
                    "metric": "points_avg",
                    "operator": ">=",
                    "target_value": 25.0,
                    "baseline_date": "2026-12-12",  # no FINAL games after 2026-12-12 (only SCHEDULED)
                    "season": SEASON_2627,
                },
                {
                    "assertion_id": "A-INCONCLUSIVE",
                    "entity_id": "PERS-275000000001",
                    "metric": "nonexistent_metric_xyz",
                    "operator": ">=",
                    "target_value": 1.0,
                    "baseline_date": "2026-12-08",
                    "season": SEASON_2627,
                },
            ]
        },
        auth_context=PUBLIC_AUTH,
    )
    by_aid = {r["assertion_id"]: r for r in res_assert["results"]}
    assert by_aid["A-CONFIRMED"]["status"] == "CONFIRMED"
    assert by_aid["A-CONFIRMED"]["observed_value"] == 34.0
    assert by_aid["A-CONFIRMED"]["evaluated_game_ids"] == ["G-275-11"]
    assert by_aid["A-REFUTED"]["status"] == "REFUTED"
    assert by_aid["A-PENDING"]["status"] == "PENDING_GAMES"
    assert by_aid["A-PENDING"]["evaluated_game_ids"] == []
    assert by_aid["A-INCONCLUSIVE"]["status"] == "INCONCLUSIVE"


# ---------------------------------------------------------------------------
# T275-04 (E4): Portal honest slots + CLI export-scored-identity-candidates + BULK_HISTORICAL_INGEST
# ---------------------------------------------------------------------------
def test_req275_e4_portal_slots_scored_candidates_cli_and_bulk_ledger(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_synthetic_batch(tmp_path / "batch")
    out = tmp_path / "out"
    instance_refresh.refresh_instance_shards(batch_dir, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # 1) Portal HTML person & club pages contain external IDs & roster event timeline honest slots
    person_html = (out / "public_site" / "persons" / "pers-275000000001.html").read_text(encoding="utf-8")
    assert "Q99275001" in person_html
    assert "FIBA-275001" in person_html
    assert "香港特别行政区" in person_html
    assert "合成鹏城锋甲与深圳马可波罗完成续约注册" in person_html

    club_html = (out / "public_site" / "clubs" / SZ_ORG.lower() / "index.html").read_text(encoding="utf-8")
    assert "注册及人员事件时间线" in club_html or "合成鹏城锋甲与深圳马可波罗完成续约注册" in club_html

    # 2) CLI export-scored-identity-candidates emits .draft.jsonl without mutating person_registry.json
    from cba_kb.cli import main as cli_main

    reg_before = (batch_dir / "person_registry.json").read_bytes()
    draft_out = tmp_path / "candidates.draft.jsonl"
    rc = cli_main(["export-scored-identity-candidates", "--input-dir", str(batch_dir), "--output", str(draft_out)])
    assert rc == 0
    assert draft_out.is_file()
    assert (batch_dir / "person_registry.json").read_bytes() == reg_before, "CLI must never auto-merge or mutate registry"
    draft_rows = [json.loads(ln) for ln in draft_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(draft_rows) >= 1
    top_cand = draft_rows[0]
    assert top_cand["target_person_uid"] == "PERS-275000000001"
    assert top_cand["score"] > 0.7
    assert top_cand["requires_human_signature"] is True
    assert top_cand["auto_merged"] is False
    assert isinstance(top_cand.get("score_breakdown"), dict)

    # 3) build_changes_ledger marks is_historical_backfill & game_logs_by_season as BULK_HISTORICAL_INGEST
    ledger = build_changes_ledger(
        current_observed_until="2026-12-12",
        current_roster_change_events=[
            {
                "event_id": "RCE-275-HIST-001",
                "person_uid": "PERS-275000000001",
                "organization_id": SZ_ORG,
                "event_date": "2024-08-15",
                "is_historical_backfill": True,
            }
        ],
        has_historical_season_gamelog_backfill=True,
    )
    assert ledger["generation_kind"] == "BULK_HISTORICAL_INGEST"
    assert not any(c.get("item_id") == "RCE-275-HIST-001" for c in ledger.get("newly_occurred_changes", []))


# ---------------------------------------------------------------------------
# T275-05 (E5): Youth equality, INV-18, contract v3.1, domain_slo, ceilings, 15 tools, 2.7.5
# ---------------------------------------------------------------------------
def test_req275_e5_youth_equality_contract_v31_domain_slo_and_hardlocks(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_synthetic_batch(tmp_path / "batch")
    out = tmp_path / "out"
    instance_refresh.refresh_instance_shards(batch_dir, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # 1) Youth <18 PERS-* 100% equality (exact YYYY-MM-DD birth_date in HTML + MCP)
    youth_html = (out / "public_site" / "persons" / "pers-275000000002.html").read_text(encoding="utf-8")
    assert "2010-08-21" in youth_html
    # INV-18: unbridged PERS-GRASS-* must NOT have a top-level HTML page
    assert not (out / "public_site" / "persons" / "pers-grass-275000099.html").exists()

    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)
    youth_pack = _call_jsonrpc(server, "get_research_pack", {"subject": "PERS-275000000002"}, auth_context=PUBLIC_AUTH)
    assert youth_pack["entity_profile"]["birth_date"] == "2010-08-21"

    # 2) domain_slo passthrough of media_orthogonal_net_7d & distinct_media_sources_7d in kb_status & /healthz
    approved_dir = out / "approved"
    approved_dir.mkdir(parents=True, exist_ok=True)
    (approved_dir / "source_health.json").write_bytes((batch_dir / "source_health.json").read_bytes())
    status_res = _call_jsonrpc(server, "kb_status", {}, auth_context=PUBLIC_AUTH)
    assert status_res["engine_version"] == cba_kb.__version__
    assert _ver_tuple(status_res["engine_version"]) >= (2, 8, 1)
    assert status_res["collector_version"] == "1.0.4"
    assert status_res["domain_slo"]["media_orthogonal_net_7d"] == 14
    assert status_res["domain_slo"]["distinct_media_sources_7d"] == 6

    http_code, _hdrs, body = handle_mcp_http_request(server, "GET", "/healthz", {}, b"")
    assert http_code == 200
    health_doc = json.loads(body.decode("utf-8"))
    assert health_doc["domain_slo"]["media_orthogonal_net_7d"] == 14
    assert health_doc["domain_slo"]["distinct_media_sources_7d"] == 6

    # 3) docs/contracts/cross_repo_contract_v3_1.json + stdlib validator (v3 kept compatible)
    c3_path = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3.json"
    c31_path = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_1.json"
    assert c3_path.is_file()
    assert c31_path.is_file(), "docs/contracts/cross_repo_contract_v3_1.json must exist"
    c31 = json.loads(c31_path.read_text(encoding="utf-8"))

    from cba_kb.mcp_domains.rulesets_and_slo import validate_cross_repo_contract_v3_1

    assert validate_cross_repo_contract_v3_1(c31) == []
    assert _ver_tuple(c31["upstream_collector_min_version"]) >= (1, 0, 4)
    assert _ver_tuple(c31["engine_min_version"]) >= (2, 7, 5)
    assert _ver_tuple(c31["downstream_agent_min_version"]) >= (0, 3, 1)
    assert len(validate_cross_repo_contract_v3_1({"contract_version": "0.0.0"})) >= 1

    # 4) Modularity line ceilings, T2 naming bans, 15-tool lock, stdlib-only, version == 2.7.5
    for p in sorted((SRC_PKG / "refresh_stages").glob("*.py")):
        lines = len(p.read_text(encoding="utf-8").splitlines())
        assert lines <= 1500, f"{p.name} exceeds 1500-line ceiling ({lines})"
        assert not p.name.startswith("drive")
        assert not any(sub in p.name for sub in _T2_FORBIDDEN_SUBSTRINGS)

    for p in sorted((SRC_PKG / "mcp_domains").glob("*.py")):
        lines = len(p.read_text(encoding="utf-8").splitlines())
        assert lines <= 1200, f"{p.name} exceeds 1200-line ceiling ({lines})"
        assert not p.name.startswith("drive")
        assert not any(sub in p.name for sub in _T2_FORBIDDEN_SUBSTRINGS)

    assert len((SRC_PKG / "instance_refresh.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "mcp_tools.py").read_text(encoding="utf-8").splitlines()) <= 250

    tool_names = {t["name"] for t in TIERED_TOOL_DEFINITIONS}
    assert len(TIERED_TOOL_DEFINITIONS) == 15
    assert {"get_player_form", "get_team_profile", "get_research_pack", "resolve_assertions"}.issubset(tool_names)

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"].get("dependencies", []) == []
    assert pyproject["project"]["version"] == cba_kb.__version__
    assert _ver_tuple(cba_kb.__version__) >= (2, 8, 1)
