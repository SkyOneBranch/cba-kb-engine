"""REQ-282 (v2.8.2 · Phase 3 Stage 4 · Wire Contract v3.4.0) Stage A frozen acceptance tests.

Covers all REQ-282 functional specs (ENG-282-E0 .. ENG-282-E3) and Q1/Q2 adversarial counterexamples
using 100% synthetic clean-room fixtures:
- T282-01 (ENG-282-E0): Pre-split extraction of mcp_domains/availability_calculators.py and
  mcp_domains/news_signals_and_facts.py with full symbol re-exports, strict line ceilings
  (mcp_domains/*.py <= 950 safety zone / <= 1,200 hard cap, refresh_stages/*.py <= 1,500,
  thin facades <= 250), T2 filename ban, 15-tool lock, 100% stdlib dependencies, version "2.8.2"
  consistency, and operational_checkpoint.json["stage_timings_ms"] telemetry.
- T282-02 (ENG-282-E1 Atomic Fact Units): Deterministic Chinese atomic_fact_units in
  get_game_dossier & get_research_pack binding entity_id/entity_name to team totals and player
  boxscore shooting lines (preventing cross-column hallucinations like "9投9中"), plus strict
  0-vs-None epistemic distinction (0分 / 4投0中 emitted, None omitted).
- T282-03 (ENG-282-E1 News Value Score & 8 Signals): Deterministic news_value_score (0..100),
  quarter_inflections, and all 8 news_value_signals (EXACT_CAREER_MILESTONE with strict
  all-prior-seasons integer season_totals check & False fuse when any ancient row lacks
  season_totals, SEASON_RECORD_EXTREME, UPSET_WIN, QUARTER_INFLECTION, STAR_UNDERPERFORMANCE,
  PLAYER_SEASON_HIGH, KEY_INJURY_MATCHUP, STREAK_EXTENDED_OR_BROKEN).
- T282-04 (ENG-282-E2 Multi-Context team_names): Authoritative team_names (competition_name,
  display_competition_name e.g. "吉林（长白山恩都里）" & "广厦（浙江浙商证券）", corporate_name,
  short_tag, historical_season_names) across get_game_dossier, get_team_profile,
  get_research_pack, and list_changes, preserving historical season_team_name without
  overwriting past seasons with 2026-2027 sponsor names.
- T282-05 (ENG-282-E2 Homophone/Typo Resolution & Anti-Ghost-Dossier): 4-tier resolution chain
  (EXACT -> ALIAS -> PINYIN_HOMOPHONE -> CLUB_SCOPED_EDIT_DISTANCE_1) with resolution_meta;
  "邹雨辰" -> "邹雨宸" without external pinyin_lookup.json; multi-candidate homophone or
  same-club edit-distance-1 tie ("张家政" vs "陈家政"/"张家睿") strictly rejected as
  AMBIGUOUS_REJECTED (not_found=True); unknown names rejected as NOT_FOUND_REJECTED without
  assembling 0-season/0-game ghost packs.
- T282-06 (ENG-282-E2 Envelope Lock, Foreign Roster Bridging, Dirty Cache & Parity):
  Single-game linked_content excludes /news_register/ bulletins and >=3-club roundups while
  preserving 2-club recaps & attributed_quotes (<=80 chars); active foreign_rows bridge unique
  club-season foreign PERS-* while leaving same-club same-season duplicate surnames ("Smith")
  UNDECIDED (person_uid=None); dirty_cache invalidates on season_totals / season_team_name /
  foreign_rows updates; <18 youth exact birth_date, INV-17/18 == 0, AGT v0.5.0.post1
  compatibility, and SQLite ro == pure-memory parity hold.
- T282-07 (ENG-282-E3 Wire Contract v3.4.0 & Frozen Locks): Byte-exact
  docs/contracts/cross_repo_contract_v3_4.json (2,688 bytes, SHA-256 abee2ec6...),
  validate_cross_repo_contract_v3_4 positive/negative checks, and 0-byte SHA-256 locks on
  v3/v3_1/v3_2/v3_3 contracts, drive*.py, and snowball*.py.
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
import tarfile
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

GD_ORG = "ORG-CBA-GUANGDONG"
SZ_ORG = "ORG-CBA-SHENZHEN"
LN_ORG = "ORG-CBA-LIAONING"
GS_ORG = "ORG-CBA-GUANGSHA"
ZJ_ORG = "ORG-CBA-ZHEJIANG"
JL_ORG = "ORG-CBA-JILIN"
BK_ORG = "ORG-CBA-BEIKONG"
BJ_ORG = "ORG-CBA-BEIJING"
TJ_ORG = "ORG-CBA-TIANJIN"
SX_ORG = "ORG-CBA-SHANXI"
QD_ORG = "ORG-CBA-QINGDAO"

SEASON_2627 = "2026-2027"
SEASON_2526 = "2025-2026"
SEASON_2425 = "2024-2025"
SEASON_2324 = "2023-2024"

PUBLIC_AUTH = AuthContext("public", "test-req282-pub", "test:public", True)
MEDIA_AUTH = AuthContext("club_media", "test-req282-media", "test:media", True)
SCOUT_AUTH = AuthContext("club_scout", "test-req282-scout", "test:scout", True)

_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

EXPECTED_CONTRACT_V3_4_SHA256 = "abee2ec6c29e10c8416a25991f3fc99d1d95dcf4c9149efd51695ef2e24c6f54"
EXPECTED_CONTRACT_V3_4_BYTES = 2688

EXPECTED_NEWS_SIGNAL_CODES = [
    "EXACT_CAREER_MILESTONE",
    "SEASON_RECORD_EXTREME",
    "UPSET_WIN",
    "QUARTER_INFLECTION",
    "STAR_UNDERPERFORMANCE",
    "PLAYER_SEASON_HIGH",
    "KEY_INJURY_MATCHUP",
    "STREAK_EXTENDED_OR_BROKEN",
]

EXPECTED_TEAM_NAMING_CONTEXTS = [
    "competition_name",
    "display_competition_name",
    "corporate_name",
    "short_tag",
    "historical_season_names",
]

EXPECTED_RESOLUTION_MODES = [
    "EXACT",
    "ALIAS",
    "PINYIN_HOMOPHONE",
    "CLUB_SCOPED_EDIT_DISTANCE_1",
    "AMBIGUOUS_REJECTED",
    "NOT_FOUND_REJECTED",
]

FROZEN_SHA256_LOCKS: Dict[str, str] = {
    "docs/contracts/cross_repo_contract_v3.json": "43d0697ea682ddab70cc6c8495a0422e942b3198faaed00cf5c9c16176e1a935",
    "docs/contracts/cross_repo_contract_v3_1.json": "0e82523046d7e17cea83be9ecf94b5e02c9b83a2409605f7c68bbc407ba22fdb",
    "docs/contracts/cross_repo_contract_v3_2.json": "a93295c9ac041cdc047fd69659b1c7b8e20d8f9601ed35897b59ae8f494285d6",
    "docs/contracts/cross_repo_contract_v3_3.json": "f564db00bd22c894dace5ceaed9285585ed59d8f2796b5d15dc10c8a037506f9",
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


def _build_stage4_dataset() -> KnowledgeDataset:
    """Build rich in-memory KnowledgeDataset covering all REQ-282 features & Q2 edge cases."""
    ev_sha = hashlib.sha256(b"req282-official-evidence").hexdigest()
    orgs = _all_21_orgs()

    persons: List[Dict[str, Any]] = [
        {
            "person_uid": "PERS-282000000001",
            "canonical_name": "胡金秋",
            "aliases": ["大秋"],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": GS_ORG,
            "current_club": "浙江广厦",
            "birth_date": "1997-09-24",
        },
        {
            "person_uid": "PERS-282000000002",
            "canonical_name": "老将缺季统计",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": GS_ORG,
            "current_club": "浙江广厦",
            "birth_date": "1993-05-12",
        },
        {
            "person_uid": "PERS-282000000003",
            "canonical_name": "徐杰",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": GD_ORG,
            "current_club": "广东东阳光",
            "birth_date": "2000-01-16",
        },
        {
            "person_uid": "PERS-282000000004",
            "canonical_name": "陈家政",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": GD_ORG,
            "current_club": "广东东阳光",
            "birth_date": "2009-04-15",  # < 18 youth player (exact YYYY-MM-DD equality test)
        },
        {
            "person_uid": "PERS-282000000005",
            "canonical_name": "张家睿",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": GD_ORG,
            "current_club": "广东东阳光",
            "birth_date": "2002-07-08",
        },
        {
            "person_uid": "PERS-282000000006",
            "canonical_name": "邹雨宸",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": BK_ORG,
            "current_club": "北京控股",
            "birth_date": "1996-07-05",
        },
        {
            "person_uid": "PERS-282000000007",
            "canonical_name": "原帅",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": SX_ORG,
            "current_club": "山西汾酒",
            "birth_date": "1994-07-18",
        },
        {
            "person_uid": "PERS-282000000008",
            "canonical_name": "张昊",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": GD_ORG,
            "current_club": "广东东阳光",
            "birth_date": "2002-04-16",
        },
        {
            "person_uid": "PERS-282000000009",
            "canonical_name": "张浩",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": QD_ORG,
            "current_club": "青岛国信制药",
            "birth_date": "2001-11-20",
        },
        {
            "person_uid": "PERS-282000000010",
            "canonical_name": "贾里德·萨林杰",
            "english_name": "Jared Sullinger",
            "aliases": ["萨林杰"],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": BK_ORG,
            "current_club": "北京控股",
            "birth_date": "1992-03-04",
        },
        {
            "person_uid": "PERS-282000000011",
            "canonical_name": "迈克·史密斯",
            "english_name": "Mike Smith",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": QD_ORG,
            "current_club": "青岛国信制药",
            "birth_date": "1997-10-13",
        },
        {
            "person_uid": "PERS-282000000012",
            "canonical_name": "约翰·史密斯",
            "english_name": "John Smith",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": QD_ORG,
            "current_club": "青岛国信制药",
            "birth_date": "1995-02-19",
        },
        {
            "person_uid": "PERS-282000000013",
            "canonical_name": "贺希宁",
            "aliases": [],
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "primary_organization_id": SZ_ORG,
            "current_club": "深圳马可波罗",
            "birth_date": "1997-01-22",
        },
    ]

    # Career stats:
    # - PERS-282000000001 (胡金秋): ALL prior seasons carry exact integer season_totals.points_total (3100 + 3400 + 3460 = 9960)
    # - PERS-282000000002 (老将缺季统计): 9 prior seasons carry season_totals.points_total (= 9500) + 1 ancient season has season_totals=None (gp=40, ppg=12.5)
    season_stats: List[Dict[str, Any]] = [
        {
            "person_uid": "PERS-282000000001",
            "player_name": "胡金秋",
            "season": SEASON_2324,
            "competition_phase": "REGULAR",
            "club": "浙江广厦",
            "games_played": 140,
            "points_per_game": 22.1,
            "season_totals": {
                "points_total": 3100,
                "rebounds_total": 1200,
                "assists_total": 180,
                "steals_total": 90,
                "blocks_total": 110,
                "fgm_total": 1250,
                "fga_total": 2000,
                "tpm_total": 60,
                "tpa_total": 170,
                "ftm_total": 540,
                "fta_total": 680,
            },
        },
        {
            "person_uid": "PERS-282000000001",
            "player_name": "胡金秋",
            "season": SEASON_2425,
            "competition_phase": "REGULAR",
            "club": "浙江广厦",
            "games_played": 150,
            "points_per_game": 22.7,
            "season_totals": {
                "points_total": 3400,
                "rebounds_total": 1300,
                "assists_total": 200,
                "steals_total": 95,
                "blocks_total": 120,
                "fgm_total": 1380,
                "fga_total": 2150,
                "tpm_total": 75,
                "tpa_total": 210,
                "ftm_total": 565,
                "fta_total": 700,
            },
        },
        {
            "person_uid": "PERS-282000000001",
            "player_name": "胡金秋",
            "season": SEASON_2526,
            "competition_phase": "REGULAR",
            "club": "浙江广厦",
            "games_played": 152,
            "points_per_game": 22.8,
            "season_totals": {
                "points_total": 3460,
                "rebounds_total": 1310,
                "assists_total": 210,
                "steals_total": 100,
                "blocks_total": 125,
                "fgm_total": 1400,
                "fga_total": 2180,
                "tpm_total": 80,
                "tpa_total": 220,
                "ftm_total": 580,
                "fta_total": 710,
            },
        },
    ]
    # Add 9 complete seasons + 1 incomplete ancient season for PERS-282000000002 (Q2 Attack #1)
    for idx, yr in enumerate(range(2016, 2026)):
        sea = f"{yr}-{yr + 1}"
        if idx == 0:
            season_stats.append(
                {
                    "person_uid": "PERS-282000000002",
                    "player_name": "老将缺季统计",
                    "season": sea,
                    "competition_phase": "REGULAR",
                    "club": "浙江广厦",
                    "games_played": 40,
                    "points_per_game": 12.5,
                    "season_totals": None,  # Ancient missing totals -> MUST block EXACT_CAREER_MILESTONE!
                }
            )
        else:
            season_stats.append(
                {
                    "person_uid": "PERS-282000000002",
                    "player_name": "老将缺季统计",
                    "season": sea,
                    "competition_phase": "REGULAR",
                    "club": "浙江广厦",
                    "games_played": 46,
                    "points_per_game": 23.9,
                    "season_totals": {"points_total": 1110 if idx < 9 else 1105},
                }
            )

    # Standings across historical (2025-2026) and active (2026-2027) seasons
    standings: List[Dict[str, Any]] = [
        # Historical 2025-2026 names (must NOT be overwritten by 2026-2027 names!)
        {
            "organization_id": GD_ORG,
            "season": SEASON_2526,
            "season_team_name": "广东昊铂",
            "canonical_club_name": "广东宏远",
            "wins": 31,
            "losses": 15,
            "rank": 7,
        },
        {
            "organization_id": JL_ORG,
            "season": SEASON_2526,
            "season_team_name": "吉林九台农商银行",
            "canonical_club_name": "吉林九台",
            "wins": 14,
            "losses": 32,
            "rank": 14,
        },
        {
            "organization_id": GS_ORG,
            "season": SEASON_2526,
            "season_team_name": "浙江东阳光药",
            "canonical_club_name": "浙江广厦",
            "wins": 39,
            "losses": 7,
            "rank": 1,
        },
        # Current 2026-2027 names
        {
            "organization_id": GD_ORG,
            "season": SEASON_2627,
            "season_team_name": "广东东阳光",
            "canonical_club_name": "广东宏远",
            "wins": 10,
            "losses": 6,
            "rank": 8,
        },
        {
            "organization_id": ZJ_ORG,
            "season": SEASON_2627,
            "season_team_name": "浙江稠州金租",
            "canonical_club_name": "浙江稠州",
            "wins": 13,
            "losses": 3,
            "rank": 3,
        },
        {
            "organization_id": GS_ORG,
            "season": SEASON_2627,
            "season_team_name": "浙江浙商证券",
            "canonical_club_name": "浙江广厦",
            "wins": 14,
            "losses": 2,
            "rank": 1,
        },
        {
            "organization_id": JL_ORG,
            "season": SEASON_2627,
            "season_team_name": "长白山恩都里",
            "canonical_club_name": "吉林九台",
            "wins": 6,
            "losses": 10,
            "rank": 16,
        },
        {
            "organization_id": LN_ORG,
            "season": SEASON_2627,
            "season_team_name": "辽宁本钢",
            "canonical_club_name": "辽宁沈阳三生",
            "wins": 12,
            "losses": 4,
            "rank": 4,
        },
        {
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "season_team_name": "深圳马可波罗",
            "canonical_club_name": "深圳新世纪",
            "wins": 7,
            "losses": 9,
            "rank": 12,
        },
        {
            "organization_id": QD_ORG,
            "season": SEASON_2627,
            "season_team_name": "青岛国信制药",
            "canonical_club_name": "青岛国信海天",
            "wins": 11,
            "losses": 5,
            "rank": 6,
        },
        {
            "organization_id": SX_ORG,
            "season": SEASON_2627,
            "season_team_name": "山西汾酒",
            "canonical_club_name": "山西国投",
            "wins": 11,
            "losses": 4,
            "rank": 5,
        },
        {
            "organization_id": TJ_ORG,
            "season": SEASON_2627,
            "season_team_name": "天津先行者",
            "canonical_club_name": "天津荣钢",
            "wins": 5,
            "losses": 10,
            "rank": 15,
        },
        {
            "organization_id": BK_ORG,
            "season": SEASON_2627,
            "season_team_name": "北京控股",
            "canonical_club_name": "北京控股",
            "wins": 9,
            "losses": 7,
            "rank": 9,
        },
        {
            "organization_id": BJ_ORG,
            "season": SEASON_2627,
            "season_team_name": "北京北汽",
            "canonical_club_name": "北京首钢",
            "wins": 13,
            "losses": 3,
            "rank": 2,
        },
    ]

    matches: List[Dict[str, Any]] = [
        # Historical 2025-2026 match (historical team_names test)
        {
            "game_id": "GAME-2526-HIST-01",
            "season": SEASON_2526,
            "game_date": "2026-03-10",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 38,
            "home_org_id": GD_ORG,
            "home_team": "广东昊铂",
            "home_score": 108,
            "away_org_id": JL_ORG,
            "away_team": "吉林九台农商银行",
            "away_score": 96,
            "quarter_scores": {"home": [28, 26, 29, 25], "away": [24, 25, 23, 24]},
        },
        # 5 prior causal games in 2026-2027 (build win streak for GS_ORG, prior ppg=16.0 for 徐杰, prior max=8 for 原帅, H2H for QD vs SZ)
        {
            "game_id": "GAME-2627-PRIOR-01",
            "season": SEASON_2627,
            "game_date": "2026-11-01",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 1,
            "home_org_id": GS_ORG,
            "home_team": "浙江浙商证券",
            "home_score": 106,
            "away_org_id": GD_ORG,
            "away_team": "广东东阳光",
            "away_score": 98,
            "quarter_scores": {"home": [26, 27, 26, 27], "away": [25, 24, 25, 24]},
        },
        {
            "game_id": "GAME-2627-PRIOR-02",
            "season": SEASON_2627,
            "game_date": "2026-11-04",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 2,
            "home_org_id": GS_ORG,
            "home_team": "浙江浙商证券",
            "home_score": 110,
            "away_org_id": SX_ORG,
            "away_team": "山西汾酒",
            "away_score": 101,
            "quarter_scores": {"home": [28, 28, 27, 27], "away": [26, 25, 25, 25]},
        },
        {
            "game_id": "GAME-2627-PRIOR-03",
            "season": SEASON_2627,
            "game_date": "2026-11-08",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 3,
            "home_org_id": GD_ORG,
            "home_team": "广东东阳光",
            "home_score": 104,
            "away_org_id": SX_ORG,
            "away_team": "山西汾酒",
            "away_score": 99,
            "quarter_scores": {"home": [26, 26, 26, 26], "away": [25, 25, 25, 24]},
        },
        {
            "game_id": "GAME-2627-PRIOR-04",
            "season": SEASON_2627,
            "game_date": "2026-11-12",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 4,
            "home_org_id": GS_ORG,
            "home_team": "浙江浙商证券",
            "home_score": 112,
            "away_org_id": JL_ORG,
            "away_team": "长白山恩都里",
            "away_score": 94,
            "quarter_scores": {"home": [29, 28, 28, 27], "away": [23, 24, 23, 24]},
        },
        {
            "game_id": "GAME-2627-PRIOR-05",
            "season": SEASON_2627,
            "game_date": "2026-11-16",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 5,
            "home_org_id": GD_ORG,
            "home_team": "广东东阳光",
            "home_score": 102,
            "away_org_id": SX_ORG,
            "away_team": "山西汾酒",
            "away_score": 97,
            "quarter_scores": {"home": [25, 26, 25, 26], "away": [24, 24, 24, 25]},
        },
        {
            "game_id": "GAME-2627-PRIOR-06",
            "season": SEASON_2627,
            "game_date": "2026-11-20",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 6,
            "home_org_id": GS_ORG,
            "home_team": "浙江浙商证券",
            "home_score": 109,
            "away_org_id": GD_ORG,
            "away_team": "广东东阳光",
            "away_score": 95,
            "quarter_scores": {"home": [27, 27, 28, 27], "away": [24, 24, 23, 24]},
        },
        {
            "game_id": "GAME-2627-PRIOR-07",
            "season": SEASON_2627,
            "game_date": "2026-11-24",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 7,
            "home_org_id": GD_ORG,
            "home_team": "广东东阳光",
            "home_score": 105,
            "away_org_id": JL_ORG,
            "away_team": "长白山恩都里",
            "away_score": 90,
            "quarter_scores": {"home": [27, 26, 26, 26], "away": [22, 23, 22, 23]},
        },
        # Prior H2H between Qingdao and Shenzhen (plus 3 completed games for SZ so 贺希宁 misses 3 consecutive games)
        {
            "game_id": "GAME-2627-SZ-01",
            "season": SEASON_2627,
            "game_date": "2026-11-26",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 8,
            "home_org_id": QD_ORG,
            "home_team": "青岛国信制药",
            "home_score": 107,
            "away_org_id": SZ_ORG,
            "away_team": "深圳马可波罗",
            "away_score": 99,
            "quarter_scores": {"home": [27, 27, 27, 26], "away": [25, 24, 25, 25]},
        },
        {
            "game_id": "GAME-2627-SZ-02",
            "season": SEASON_2627,
            "game_date": "2026-11-29",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 9,
            "home_org_id": SZ_ORG,
            "home_team": "深圳马可波罗",
            "home_score": 94,
            "away_org_id": LN_ORG,
            "away_team": "辽宁本钢",
            "away_score": 101,
            "quarter_scores": {"home": [23, 24, 23, 24], "away": [25, 25, 25, 26]},
        },
        {
            "game_id": "GAME-2627-SZ-03",
            "season": SEASON_2627,
            "game_date": "2026-12-03",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 10,
            "home_org_id": SZ_ORG,
            "home_team": "深圳马可波罗",
            "home_score": 91,
            "away_org_id": BJ_ORG,
            "away_team": "北京北汽",
            "away_score": 103,
            "quarter_scores": {"home": [22, 23, 23, 23], "away": [26, 26, 25, 26]},
        },
        # Target Game A: Guangdong 55 vs Zhejiang 79 (SEASON_RECORD_EXTREME 55 pts low + QUARTER_INFLECTION H2 21-42 + STAR_UNDERPERFORMANCE 徐杰 3 pts + 0-vs-None 陳家政 0 pts)
        {
            "game_id": "GAME-2627-GD55",
            "season": SEASON_2627,
            "game_date": "2026-12-10",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 15,
            "home_org_id": GD_ORG,
            "home_team": "广东东阳光",
            "home_score": 55,
            "away_org_id": ZJ_ORG,
            "away_team": "浙江稠州金租",
            "away_score": 79,
            "quarter_scores": {"home": [18, 16, 10, 11], "away": [19, 18, 26, 16]},
        },
        # Target Game B: Guangsha vs Beijing (EXACT_CAREER_MILESTONE 胡金秋 crosses 10000; 老将缺季统计 blocked; STREAK_EXTENDED_OR_BROKEN GS 5th win; Q2 30-15 swing)
        {
            "game_id": "GAME-2627-MILESTONE",
            "season": SEASON_2627,
            "game_date": "2026-12-12",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 16,
            "home_org_id": GS_ORG,
            "home_team": "浙江浙商证券",
            "home_score": 105,
            "away_org_id": BJ_ORG,
            "away_team": "北京北汽",
            "away_score": 96,
            "quarter_scores": {"home": [20, 30, 28, 27], "away": [26, 15, 28, 27]},
        },
        # Target Game C: Rank 15 Tianjin beats Rank 5 Shanxi on the road 113-105 (UPSET_WIN + PLAYER_SEASON_HIGH 原帅 19 pts)
        {
            "game_id": "GAME-2627-UPSET",
            "season": SEASON_2627,
            "game_date": "2026-12-14",
            "status": "FINAL",
            "match_type": "REGULAR",
            "round": 17,
            "home_org_id": SX_ORG,
            "home_team": "山西汾酒",
            "home_score": 105,
            "away_org_id": TJ_ORG,
            "away_team": "天津先行者",
            "away_score": 113,
            "quarter_scores": {"home": [28, 26, 26, 25], "away": [27, 29, 28, 29]},
        },
        # Target Game D: SCHEDULED Qingdao vs Shenzhen (KEY_INJURY_MATCHUP with active injuries + 3 missed games + prior H2H 107-99)
        {
            "game_id": "GAME-2627-PREVIEW",
            "season": SEASON_2627,
            "game_date": "2026-12-19",
            "status": "SCHEDULED",
            "match_type": "REGULAR",
            "round": 19,
            "home_org_id": QD_ORG,
            "home_team": "青岛国信制药",
            "home_score": None,
            "away_org_id": SZ_ORG,
            "away_team": "深圳马可波罗",
            "away_score": None,
            "quarter_scores": None,
        },
    ]

    game_logs: List[Dict[str, Any]] = [
        # Prior 4 games for 胡金秋 in 2026-2027: 6 + 7 + 6 + 6 = 25 pts -> 9960 + 25 = 9985 before GAME-2627-MILESTONE
        {"game_id": "GAME-2627-PRIOR-01", "season": SEASON_2627, "game_date": "2026-11-01", "person_uid": "PERS-282000000001", "player_name": "胡金秋", "club": "浙江浙商证券", "team_id": GS_ORG, "minutes_played": 30, "points": 6, "rebounds": 8, "assists": 2, "field_goals_made": 3, "field_goals_attempted": 6, "three_point_made": 0, "three_point_attempted": 1, "free_throws_made": 0, "free_throws_attempted": 0},
        {"game_id": "GAME-2627-PRIOR-02", "season": SEASON_2627, "game_date": "2026-11-04", "person_uid": "PERS-282000000001", "player_name": "胡金秋", "club": "浙江浙商证券", "team_id": GS_ORG, "minutes_played": 31, "points": 7, "rebounds": 9, "assists": 1, "field_goals_made": 3, "field_goals_attempted": 7, "three_point_made": 0, "three_point_attempted": 1, "free_throws_made": 1, "free_throws_attempted": 2},
        {"game_id": "GAME-2627-PRIOR-04", "season": SEASON_2627, "game_date": "2026-11-12", "person_uid": "PERS-282000000001", "player_name": "胡金秋", "club": "浙江浙商证券", "team_id": GS_ORG, "minutes_played": 29, "points": 6, "rebounds": 10, "assists": 2, "field_goals_made": 3, "field_goals_attempted": 5, "three_point_made": 0, "three_point_attempted": 0, "free_throws_made": 0, "free_throws_attempted": 0},
        {"game_id": "GAME-2627-PRIOR-06", "season": SEASON_2627, "game_date": "2026-11-20", "person_uid": "PERS-282000000001", "player_name": "胡金秋", "club": "浙江浙商证券", "team_id": GS_ORG, "minutes_played": 32, "points": 6, "rebounds": 8, "assists": 2, "field_goals_made": 3, "field_goals_attempted": 6, "three_point_made": 0, "three_point_attempted": 1, "free_throws_made": 0, "free_throws_attempted": 0},
        # Prior game for 老将缺季统计 (9985 if ancient season were 500, or 9985 before crossing 10000 if estimated!)
        {"game_id": "GAME-2627-PRIOR-01", "season": SEASON_2627, "game_date": "2026-11-01", "person_uid": "PERS-282000000002", "player_name": "老将缺季统计", "club": "浙江浙商证券", "team_id": GS_ORG, "minutes_played": 25, "points": 5, "rebounds": 4, "assists": 1, "field_goals_made": 2, "field_goals_attempted": 5, "three_point_made": 1, "three_point_attempted": 2, "free_throws_made": 0, "free_throws_attempted": 0},
        # 5 prior games for 徐杰 averaging 16.0 ppg (16, 15, 17, 16, 16)
        {"game_id": "GAME-2627-PRIOR-01", "season": SEASON_2627, "game_date": "2026-11-01", "person_uid": "PERS-282000000003", "player_name": "徐杰", "club": "广东东阳光", "team_id": GD_ORG, "minutes_played": 32, "points": 16, "rebounds": 3, "assists": 6, "field_goals_made": 6, "field_goals_attempted": 12, "three_point_made": 2, "three_point_attempted": 5, "free_throws_made": 2, "free_throws_attempted": 2},
        {"game_id": "GAME-2627-PRIOR-03", "season": SEASON_2627, "game_date": "2026-11-08", "person_uid": "PERS-282000000003", "player_name": "徐杰", "club": "广东东阳光", "team_id": GD_ORG, "minutes_played": 33, "points": 15, "rebounds": 4, "assists": 7, "field_goals_made": 6, "field_goals_attempted": 11, "three_point_made": 3, "three_point_attempted": 6, "free_throws_made": 0, "free_throws_attempted": 0},
        {"game_id": "GAME-2627-PRIOR-05", "season": SEASON_2627, "game_date": "2026-11-16", "person_uid": "PERS-282000000003", "player_name": "徐杰", "club": "广东东阳光", "team_id": GD_ORG, "minutes_played": 31, "points": 17, "rebounds": 3, "assists": 5, "field_goals_made": 7, "field_goals_attempted": 13, "three_point_made": 3, "three_point_attempted": 7, "free_throws_made": 0, "free_throws_attempted": 0},
        {"game_id": "GAME-2627-PRIOR-06", "season": SEASON_2627, "game_date": "2026-11-20", "person_uid": "PERS-282000000003", "player_name": "徐杰", "club": "广东东阳光", "team_id": GD_ORG, "minutes_played": 30, "points": 16, "rebounds": 2, "assists": 6, "field_goals_made": 6, "field_goals_attempted": 12, "three_point_made": 2, "three_point_attempted": 5, "free_throws_made": 2, "free_throws_attempted": 2},
        {"game_id": "GAME-2627-PRIOR-07", "season": SEASON_2627, "game_date": "2026-11-24", "person_uid": "PERS-282000000003", "player_name": "徐杰", "club": "广东东阳光", "team_id": GD_ORG, "minutes_played": 29, "points": 16, "rebounds": 3, "assists": 8, "field_goals_made": 6, "field_goals_attempted": 11, "three_point_made": 2, "three_point_attempted": 4, "free_throws_made": 2, "free_throws_attempted": 2},
        # 3 prior games for 原帅 averaging 6.0 ppg (max 7)
        {"game_id": "GAME-2627-PRIOR-02", "season": SEASON_2627, "game_date": "2026-11-04", "person_uid": "PERS-282000000007", "player_name": "原帅", "club": "山西汾酒", "team_id": SX_ORG, "minutes_played": 22, "points": 6, "rebounds": 2, "assists": 1, "field_goals_made": 2, "field_goals_attempted": 6, "three_point_made": 2, "three_point_attempted": 5, "free_throws_made": 0, "free_throws_attempted": 0},
        {"game_id": "GAME-2627-PRIOR-03", "season": SEASON_2627, "game_date": "2026-11-08", "person_uid": "PERS-282000000007", "player_name": "原帅", "club": "山西汾酒", "team_id": SX_ORG, "minutes_played": 20, "points": 5, "rebounds": 1, "assists": 1, "field_goals_made": 2, "field_goals_attempted": 5, "three_point_made": 1, "three_point_attempted": 4, "free_throws_made": 0, "free_throws_attempted": 0},
        {"game_id": "GAME-2627-PRIOR-05", "season": SEASON_2627, "game_date": "2026-11-16", "person_uid": "PERS-282000000007", "player_name": "原帅", "club": "山西汾酒", "team_id": SX_ORG, "minutes_played": 21, "points": 7, "rebounds": 2, "assists": 1, "field_goals_made": 3, "field_goals_attempted": 7, "three_point_made": 1, "three_point_attempted": 4, "free_throws_made": 0, "free_throws_attempted": 0},
        # Target Game A (GAME-2627-GD55): Guangdong team totals 55 pts, 3PT 2/22 (9.1%), Zhejiang 3PT 7/25 (28.0%)
        # 徐杰: 28 min, 3 pts (1/9 FG, 1/8 3PT) -> STAR_UNDERPERFORMANCE
        # 陈家政: 12 min, 0 pts, 0/4 FG, 0/3 3PT, blocks=None -> 0-vs-None atomic_fact_units check
        {"game_id": "GAME-2627-GD55", "season": SEASON_2627, "game_date": "2026-12-10", "person_uid": "PERS-282000000003", "player_name": "徐杰", "club": "广东东阳光", "team_id": GD_ORG, "minutes_played": 28, "points": 3, "rebounds": 2, "assists": 3, "steals": 1, "blocks": 0, "field_goals_made": 1, "field_goals_attempted": 9, "three_point_made": 1, "three_point_attempted": 8, "free_throws_made": 0, "free_throws_attempted": 0},
        {"game_id": "GAME-2627-GD55", "season": SEASON_2627, "game_date": "2026-12-10", "person_uid": "PERS-282000000004", "player_name": "陈家政", "club": "广东东阳光", "team_id": GD_ORG, "minutes_played": 12, "points": 0, "rebounds": 1, "assists": 0, "steals": 0, "blocks": None, "field_goals_made": 0, "field_goals_attempted": 4, "three_point_made": 0, "three_point_attempted": 3, "free_throws_made": 0, "free_throws_attempted": 0},
        {"game_id": "GAME-2627-GD55", "season": SEASON_2627, "game_date": "2026-12-10", "person_uid": "PERS-282000000008", "player_name": "张昊", "club": "广东东阳光", "team_id": GD_ORG, "minutes_played": 30, "points": 52, "rebounds": 18, "assists": 5, "steals": 1, "blocks": 1, "field_goals_made": 20, "field_goals_attempted": 45, "three_point_made": 1, "three_point_attempted": 11, "free_throws_made": 11, "free_throws_attempted": 14},
        {"game_id": "GAME-2627-GD55", "season": SEASON_2627, "game_date": "2026-12-10", "person_uid": "PERS-282000000901", "player_name": "浙江主力甲", "club": "浙江稠州金租", "team_id": ZJ_ORG, "minutes_played": 34, "points": 79, "rebounds": 32, "assists": 16, "field_goals_made": 28, "field_goals_attempted": 64, "three_point_made": 7, "three_point_attempted": 25, "free_throws_made": 16, "free_throws_attempted": 20},
        # Target Game B (GAME-2627-MILESTONE):
        # 胡金秋: 22 pts, FG 9/11, 3PT 0/1, FT 4/4 -> 9985 + 22 = 10007 (crosses 10000!)
        # 老将缺季统计: 20 pts -> would cross 10000 if ancient season were 0 or gp*ppg=500, MUST BE BLOCKED!
        {"game_id": "GAME-2627-MILESTONE", "season": SEASON_2627, "game_date": "2026-12-12", "person_uid": "PERS-282000000001", "player_name": "胡金秋", "club": "浙江浙商证券", "team_id": GS_ORG, "minutes_played": 36, "points": 22, "rebounds": 11, "assists": 3, "steals": 1, "blocks": 2, "field_goals_made": 9, "field_goals_attempted": 11, "three_point_made": 0, "three_point_attempted": 1, "free_throws_made": 4, "free_throws_attempted": 4},
        {"game_id": "GAME-2627-MILESTONE", "season": SEASON_2627, "game_date": "2026-12-12", "person_uid": "PERS-282000000002", "player_name": "老将缺季统计", "club": "浙江浙商证券", "team_id": GS_ORG, "minutes_played": 24, "points": 20, "rebounds": 5, "assists": 2, "field_goals_made": 8, "field_goals_attempted": 14, "three_point_made": 2, "three_point_attempted": 5, "free_throws_made": 2, "free_throws_attempted": 2},
        # Target Game C (GAME-2627-UPSET): 原帅 19 pts (PLAYER_SEASON_HIGH vs prior max 7 / avg 6.0)
        {"game_id": "GAME-2627-UPSET", "season": SEASON_2627, "game_date": "2026-12-14", "person_uid": "PERS-282000000007", "player_name": "原帅", "club": "山西汾酒", "team_id": SX_ORG, "minutes_played": 33, "points": 19, "rebounds": 3, "assists": 2, "field_goals_made": 6, "field_goals_attempted": 11, "three_point_made": 5, "three_point_attempted": 9, "free_throws_made": 2, "free_throws_attempted": 2},
    ]

    # Envelopes:
    # 1) League-wide /news_register/ bulletin WITH explicit_game_id="GAME-2627-GD55" -> MUST BE EXCLUDED!
    # 2) 5-club round roundup mentioning Guangdong, Zhejiang, Liaoning, Beijing, Guangsha -> MUST BE EXCLUDED!
    # 3) Genuine 2-club recap for GAME-2627-GD55 with attributed_quotes -> MUST BE LINKED!
    content_envelopes: List[Dict[str, Any]] = [
        {
            "envelope_id": "ENV-282-REG-POLLUTION",
            "source_channel": "official_notice",
            "account_type": "official_league",
            "author_name": "CBA官网",
            "published_at": "2026-12-10T18:00:00+08:00",
            "title": "2026-2027赛季CBA联赛国内球员注册信息公示更新",
            "short_excerpt": "广东宏远与浙江稠州今日更新注册名单。",
            "source_url": "https://official.req282.test/cbaleague/news_register/20261210.html",
            "mentioned_clubs": ["广东东阳光", "浙江稠州金租"],
            "explicit_game_id": "GAME-2627-GD55",
            "visibility": "public_safe",
            "public_export_allowed": True,
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
        },
        {
            "envelope_id": "ENV-282-ROUNDUP-5CLUBS",
            "source_channel": "news_feed",
            "account_type": "accredited_media",
            "author_name": "篮球综述报",
            "published_at": "2026-12-10T23:00:00+08:00",
            "title": "第15轮全联盟综述：广东东阳光不敌浙江稠州金租，辽宁本钢与北京北汽、浙江广厦同日获胜",
            "short_excerpt": "本轮五强战罢：广东55比79负浙江，辽宁大胜，北京北汽与浙江广厦延续连胜。",
            "source_url": "https://media.req282.test/cba/round-15-all-clubs-summary",
            "mentioned_clubs": ["广东东阳光", "浙江稠州金租", "辽宁本钢", "北京北汽", "浙江广厦"],
            "visibility": "public_safe",
            "public_export_allowed": True,
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
        },
        {
            "envelope_id": "ENV-282-GD55-RECAP",
            "source_channel": "news_feed",
            "account_type": "accredited_media",
            "author_name": "体坛周报",
            "source_name": "体坛周报",
            "published_at": "2026-12-10T22:20:00+08:00",
            "title": "广东东阳光全场仅得55分不敌浙江稠州金租",
            "short_excerpt": "广东东阳光下半场仅得21分，三分球22投2中，55比79负于浙江稠州金租。",
            "source_url": "https://titan.req282.test/cba/20261210/gd-zj-55",
            "mentioned_clubs": ["广东东阳光", "浙江稠州金租"],
            "attributed_quotes": [
                {
                    "speaker": "杜锋",
                    "quote_zh": "下半场全队进攻端完全停滞，三分投篮手感冰凉需要深刻总结。",
                    "source_name": "体坛周报",
                }
            ],
            "visibility": "public_safe",
            "public_export_allowed": True,
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
        },
    ]

    # Active-season foreign_rows:
    # - 1 unique Sullinger row on Beikong -> bridges to PERS-282000000010 (CONFIRMED)
    # - 2 colliding "Smith" / "史密斯" rows on Qingdao -> surname collision, MUST stay person_uid=None (UNDECIDED)!
    foreign_rows: List[Dict[str, Any]] = [
        {
            "record_key": "for:bk:2627:sullinger",
            "organization_id": BK_ORG,
            "club_official": "北京控股",
            "season": SEASON_2627,
            "person_uid": None,
            "player_uid": None,
            "player_zh": "萨林杰",
            "player_en": "Sullinger",
            "registration_type": "FOREIGN",
            "status_code": "REGISTERED",
            "registration_status": "REGISTERED",
            "display_status": "注册完成",
            "identity_track": "UNDECIDED",
            "published_at": "2026-10-15",
            "source_url": "https://official.req282.test/foreign/bk-sullinger",
        },
        {
            "record_key": "for:qd:2627:smith-1",
            "organization_id": QD_ORG,
            "club_official": "青岛国信海天",
            "season": SEASON_2627,
            "person_uid": None,
            "player_uid": None,
            "player_zh": "史密斯",
            "player_en": "Smith",
            "registration_type": "FOREIGN",
            "status_code": "REGISTERED",
            "registration_status": "REGISTERED",
            "display_status": "注册完成",
            "identity_track": "UNDECIDED",
            "published_at": "2026-10-15",
            "source_url": "https://official.req282.test/foreign/qd-smith-1",
        },
        {
            "record_key": "for:qd:2627:smith-2",
            "organization_id": QD_ORG,
            "club_official": "青岛国信海天",
            "season": SEASON_2627,
            "person_uid": None,
            "player_uid": None,
            "player_zh": "J·史密斯",
            "player_en": "Smith",
            "registration_type": "FOREIGN",
            "status_code": "CANCELLED",
            "registration_status": "CANCELLED",
            "display_status": "取消注册",
            "identity_track": "UNDECIDED",
            "published_at": "2026-11-20",
            "source_url": "https://official.req282.test/foreign/qd-smith-2",
        },
    ]

    injury_events: List[Dict[str, Any]] = [
        {
            "event_id": "INJ-282-SZ-HXN",
            "person_uid": "PERS-282000000013",
            "player_name": "贺希宁",
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "event_date": "2026-11-25",
            "availability_code": "OUT_WEEKS",
            "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE",
            "authority_tier": "A",
            "summary_zh": "右踝韧带扭伤预计缺席2至3周",
            "source_url": "https://official.req282.test/injuries/sz-hxn",
            "raw_sha256": ev_sha,
            "visibility": "public_safe",
            "public_export_allowed": True,
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
        },
        {
            "event_id": "INJ-282-QD-ZH",
            "person_uid": "PERS-282000000009",
            "player_name": "张浩",
            "organization_id": QD_ORG,
            "season": SEASON_2627,
            "event_date": "2026-12-15",
            "availability_code": "DAY_TO_DAY",
            "epistemic_basis": "CLUB_OFFICIAL_ANNOUNCEMENT",
            "authority_tier": "A",
            "summary_zh": "膝部酸痛每日观察",
            "source_url": "https://official.req282.test/injuries/qd-zh",
            "raw_sha256": ev_sha,
            "visibility": "public_safe",
            "public_export_allowed": True,
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
        },
    ]

    roster_ledger = [
        {
            "person_uid": p["person_uid"],
            "organization_id": p["primary_organization_id"],
            "club": p["current_club"],
            "season": SEASON_2627,
            "role": "PLAYER",
            "status": "ACTIVE",
        }
        for p in persons
    ]

    bio_profiles = {
        p["person_uid"]: {
            "person_uid": p["person_uid"],
            "canonical_name": p["canonical_name"],
            "birth_date": p["birth_date"],
            "height_cm": 195,
            "weight_kg": 92,
            "visibility": "public_safe",
            "rights": {"public_export_allowed": True},
        }
        for p in persons
    }

    combines = [
        {
            "person_uid": "PERS-282000000013",
            "season": SEASON_2627,
            "wingspan_cm": 198.5,
            "standing_reach_cm": 254.0,
            "visibility": "internal_full",
            "rights": {"classification": "RESTRICTED", "public_export_allowed": False},
        }
    ]

    changes_ledger = {
        "prior_generation_id": "gen-282-prev",
        "prior_observed_until": "2026-12-10T00:00:00Z",
        "current_observed_until": "2026-12-18T00:00:00Z",
        "generation_kind": "INCREMENTAL",
        "newly_occurred_changes": [
            {
                "change_id": "chg-282-jilin-reg",
                "change_kind": "NEWLY_OCCURRED",
                "domain": "registration_roster",
                "item_id": "reg-jl-01",
                "organization_ids": [JL_ORG],
                "season": SEASON_2627,
                "title": "吉林俱乐部球员注册变更",
                "visibility": "public_safe",
                "source_url": "https://official.req282.test/changes/jl-01",
            }
        ],
        "historical_backfills_and_corrections": [],
    }

    return KnowledgeDataset(
        persons=persons,
        bio_profiles=bio_profiles,
        organizations=orgs,
        master_rows=[],
        foreign_rows=foreign_rows,
        season_stats=season_stats,
        game_logs=game_logs,
        stories=[],
        roster_ledger=roster_ledger,
        registration_time_slices=[],
        coach_role_facets={},
        overseas_tenures=[],
        youth_tenures=[],
        coverage_ledger=_domain_coverage_payload("2026-12-18T00:00:00Z"),
        operational_checkpoint={
            "release_id": "v2.8.2",
            "target_season": SEASON_2627,
            "observed_until": "2026-12-18T00:00:00Z",
        },
        shenzhen_pilot_context={},
        club_season_standings=standings,
        match_results=matches,
        content_envelopes=content_envelopes,
        raw_injury_availability_events=injury_events,
        physical_combine_metrics=combines,
        changes_ledger=changes_ledger,
        pinyin_lookup={},  # Explicitly empty to prove built-in stdlib homophone table works!
        verified_evidence_shas={ev_sha},
    )


# ---------------------------------------------------------------------------
# T282-01 (ENG-282-E0): Pre-split modules, line ceilings, T2 ban, 15 tools & version 2.8.2
# ---------------------------------------------------------------------------
def test_req282_e0_presplit_ceilings_hygiene_and_version() -> None:
    avail_calc = importlib.import_module("cba_kb.mcp_domains.availability_calculators")
    news_facts = importlib.import_module("cba_kb.mcp_domains.news_signals_and_facts")
    avail_mod = importlib.import_module("cba_kb.mcp_domains.availability_and_injuries")
    packs_mod = importlib.import_module("cba_kb.mcp_domains.analytics_and_packs")

    assert hasattr(avail_calc, "annotate_injury_events_with_appearances")
    assert hasattr(news_facts, "build_game_atomic_fact_units")
    assert hasattr(news_facts, "compute_game_news_value_signals")
    assert hasattr(news_facts, "build_team_names_context")
    assert avail_mod.annotate_injury_events_with_appearances is avail_calc.annotate_injury_events_with_appearances
    assert hasattr(packs_mod, "resolve_assertions_for_dataset")
    assert KnowledgeDataset is dataset_mod.KnowledgeDataset
    assert mcp_tools.KnowledgeDataset is dataset_mod.KnowledgeDataset

    # Version == "2.8.2" (pure 3-segment integer tuple), 100% stdlib dependencies = [], 15 tools locked
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["dependencies"] == []
    assert pyproject["project"]["version"] == cba_kb.__version__
    assert tuple(int(x) for x in cba_kb.__version__.split(".")) >= (2, 8, 2)
    ver_parts = cba_kb.__version__.split(".")
    assert len(ver_parts) == 3 and all(p.isdigit() for p in ver_parts)
    assert tuple(int(x) for x in ver_parts) >= (2, 8, 2)
    assert len(TIERED_TOOL_DEFINITIONS) == 15

    ds = _build_stage4_dataset()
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
            assert sub not in low, f"Forbidden T2 substring {sub!r} in {rs_file.name}"
        lines = len(rs_file.read_text(encoding="utf-8").splitlines())
        assert lines <= 1500, f"{rs_file.name} exceeds 1,500 lines: {lines}"

    for md_file in sorted((SRC_PKG / "mcp_domains").glob("*.py")):
        low = md_file.name.lower()
        assert not low.startswith("drive"), f"Forbidden drive* in mcp_domains: {md_file.name}"
        for sub in _T2_FORBIDDEN_SUBSTRINGS:
            assert sub not in low, f"Forbidden T2 substring {sub!r} in {md_file.name}"
        lines = len(md_file.read_text(encoding="utf-8").splitlines())
        assert lines <= 950, f"{md_file.name} exceeds Stage 4 950-line safety zone: {lines}"


# ---------------------------------------------------------------------------
# T282-02 (ENG-282-E1): Atomic Fact Units & 0-vs-None Epistemic Guard
# ---------------------------------------------------------------------------
def test_req282_e1_atomic_fact_units_and_zero_vs_none_guard() -> None:
    ds = _build_stage4_dataset()
    srv = TieredKnowledgeMCPServer(ds)

    # 1) Milestone game: 胡金秋 22分, 投篮11投9中, 罚球4罚4中 (must NOT bind "9投9中"!)
    dos_ms = _call_jsonrpc(srv, "get_game_dossier", {"game_id": "GAME-2627-MILESTONE"})
    units_ms = dos_ms.get("atomic_fact_units")
    assert isinstance(units_ms, list) and len(units_ms) >= 6
    for u in units_ms:
        assert {"entity_id", "entity_name", "metric_family", "canonical_phrase_zh", "accepted_variants_zh", "numbers"}.issubset(u.keys())

    hjq_units = [u for u in units_ms if u["entity_id"] == "PERS-282000000001"]
    hjq_phrases = {u["canonical_phrase_zh"] for u in hjq_units}
    hjq_all_variants = {v for u in hjq_units for v in u["accepted_variants_zh"]}
    assert any("胡金秋" in p and "22分" in p for p in hjq_phrases)
    assert any("11投9中" in p for p in hjq_phrases)
    assert any("4罚4中" in p for p in hjq_phrases)
    assert not any("9投9中" in v for v in hjq_all_variants), "Cross-column hallucination '9投9中' must never appear"

    # 2) Guangdong 55-pt game: team 3PT 22投2中（9.1%）, Zhejiang 3PT 25投7中（28.0%）, 陈家政 0分 & 4投0中 vs blocks=None
    dos_gd = _call_jsonrpc(srv, "get_game_dossier", {"game_id": "GAME-2627-GD55"})
    units_gd = dos_gd.get("atomic_fact_units") or []
    gd_team_phrases = [u["canonical_phrase_zh"] for u in units_gd if u["entity_id"] == GD_ORG]
    zj_team_phrases = [u["canonical_phrase_zh"] for u in units_gd if u["entity_id"] == ZJ_ORG]
    assert any("广东东阳光" in p and "55分" in p for p in gd_team_phrases)
    assert any("22投2中" in p and "9.1%" in p for p in gd_team_phrases)
    assert any("25投7中" in p and "28.0%" in p for p in zj_team_phrases)

    cjz_units = [u for u in units_gd if u["entity_id"] == "PERS-282000000004"]
    cjz_families = {u["metric_family"] for u in cjz_units}
    cjz_phrases = [u["canonical_phrase_zh"] for u in cjz_units]
    assert any("0分" in p for p in cjz_phrases), "Explicit integer 0 points must emit 0分 atomic fact unit"
    assert any("4投0中" in p for p in cjz_phrases), "Explicit 0/4 FG must emit 4投0中 atomic fact unit"
    assert any("3投0中" in p for p in cjz_phrases), "Explicit 0/3 3PT must emit 3投0中 atomic fact unit"
    assert "player_blocks" not in cjz_families and not any("盖帽" in p for p in cjz_phrases), (
        "blocks=None must NEVER be coerced to 0盖帽 (Unknown != 0)"
    )

    # 3) get_research_pack also emits atomic_fact_units
    pack_hjq = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-282000000001", "season": SEASON_2627})
    assert isinstance(pack_hjq.get("atomic_fact_units"), list) and len(pack_hjq["atomic_fact_units"]) >= 2


# ---------------------------------------------------------------------------
# T282-03 (ENG-282-E1): News Value Score, Quarter Inflections & All 8 Signals + Q2 Milestone Guard
# ---------------------------------------------------------------------------
def test_req282_e1_news_value_signals_all_8_codes_and_q2_milestone_guard() -> None:
    ds = _build_stage4_dataset()
    srv = TieredKnowledgeMCPServer(ds)

    # Game B: EXACT_CAREER_MILESTONE (胡金秋 9985 + 22 = 10007 >= 10000), Q2 30-15 QUARTER_INFLECTION, STREAK_EXTENDED_OR_BROKEN (GS 5连胜)
    # CRITICAL Q2 Attack #1: PERS-282000000002 (老将缺季统计) has 1 ancient season with season_totals=None -> MUST NOT trigger EXACT_CAREER_MILESTONE!
    dos_ms = _call_jsonrpc(srv, "get_game_dossier", {"game_id": "GAME-2627-MILESTONE"})
    assert isinstance(dos_ms.get("news_value_score"), int) and 50 <= dos_ms["news_value_score"] <= 100
    sigs_ms = dos_ms.get("news_value_signals") or []
    codes_ms = {s["code"] for s in sigs_ms}
    assert "EXACT_CAREER_MILESTONE" in codes_ms
    assert "QUARTER_INFLECTION" in codes_ms
    assert "STREAK_EXTENDED_OR_BROKEN" in codes_ms

    ms_sigs = [s for s in sigs_ms if s["code"] == "EXACT_CAREER_MILESTONE"]
    ms_entities = {eid for s in ms_sigs for eid in s.get("entity_ids", [])}
    assert "PERS-282000000001" in ms_entities
    assert "PERS-282000000002" not in ms_entities, (
        "Q2 Guard violated: player missing season_totals in 1 of 10 prior seasons must NOT trigger EXACT_CAREER_MILESTONE!"
    )
    assert any("10000" in s["summary_zh"] or "10,000" in s["summary_zh"] or "万分" in s["summary_zh"] for s in ms_sigs)

    # Verify exact_milestone_eligible=False is explicitly exposed for PERS-282000000002
    pack_vet = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-282000000002", "season": SEASON_2627})
    assert pack_vet["career_seasons_summary"].get("exact_milestone_eligible") is False

    # Game A: SEASON_RECORD_EXTREME (55 pts low), QUARTER_INFLECTION (H2 21-42 collapse), STAR_UNDERPERFORMANCE (徐杰 3 pts vs 16.0 ppg)
    dos_gd = _call_jsonrpc(srv, "get_game_dossier", {"game_id": "GAME-2627-GD55"})
    assert isinstance(dos_gd.get("news_value_score"), int) and dos_gd["news_value_score"] >= 40
    sigs_gd = dos_gd.get("news_value_signals") or []
    codes_gd = {s["code"] for s in sigs_gd}
    assert {"SEASON_RECORD_EXTREME", "QUARTER_INFLECTION", "STAR_UNDERPERFORMANCE"}.issubset(codes_gd)
    q_infs = dos_gd.get("quarter_inflections") or []
    assert len(q_infs) >= 1
    assert any("21" in qi.get("summary_zh", "") for qi in q_infs)
    star_sig = next(s for s in sigs_gd if s["code"] == "STAR_UNDERPERFORMANCE" and "PERS-282000000003" in s.get("entity_ids", []))
    assert "16.0" in star_sig["summary_zh"] or star_sig.get("details", {}).get("prior_season_avg_pts") == 16.0

    # Game C: UPSET_WIN (Rank 15 Tianjin beats Rank 5 Shanxi 113-105 on road) + PLAYER_SEASON_HIGH (原帅 19 pts)
    dos_up = _call_jsonrpc(srv, "get_game_dossier", {"game_id": "GAME-2627-UPSET"})
    sigs_up = dos_up.get("news_value_signals") or []
    codes_up = {s["code"] for s in sigs_up}
    assert {"UPSET_WIN", "PLAYER_SEASON_HIGH"}.issubset(codes_up)
    upset_sig = next(s for s in sigs_up if s["code"] == "UPSET_WIN")
    assert "15" in upset_sig["summary_zh"] and "5" in upset_sig["summary_zh"] and "113" in upset_sig["summary_zh"]
    assert "强弱悬殊对阵" not in json.dumps(sigs_up, ensure_ascii=False)
    high_sig = next(s for s in sigs_up if s["code"] == "PLAYER_SEASON_HIGH" and "PERS-282000000007" in s.get("entity_ids", []))
    assert "19" in high_sig["summary_zh"]

    # Game D (SCHEDULED): KEY_INJURY_MATCHUP (Qingdao vs Shenzhen active injuries + 贺希宁 3 consecutive games missed + prior H2H 107-99)
    dos_pre = _call_jsonrpc(srv, "get_game_dossier", {"game_id": "GAME-2627-PREVIEW"})
    sigs_pre = dos_pre.get("news_value_signals") or []
    codes_pre = {s["code"] for s in sigs_pre}
    assert "KEY_INJURY_MATCHUP" in codes_pre
    inj_sig = next(s for s in sigs_pre if s["code"] == "KEY_INJURY_MATCHUP")
    inj_blob = json.dumps(inj_sig, ensure_ascii=False)
    assert "贺希宁" in inj_blob and "张浩" in inj_blob and "107" in inj_blob and "99" in inj_blob


# ---------------------------------------------------------------------------
# T282-04 (ENG-282-E2): Multi-Context team_names & Historical Season Fidelity
# ---------------------------------------------------------------------------
def test_req282_e2_multi_context_team_names_and_historical_fidelity() -> None:
    ds = _build_stage4_dataset()
    srv = TieredKnowledgeMCPServer(ds)

    # 1) Disambiguated display_competition_name for Jilin ("长白山恩都里") & Guangsha ("浙江浙商证券")
    prof_jl = _call_jsonrpc(srv, "get_team_profile", {"club": JL_ORG, "season": SEASON_2627})
    tn_jl = prof_jl["team_names"]
    assert set(EXPECTED_TEAM_NAMING_CONTEXTS).issubset(tn_jl.keys())
    assert tn_jl["competition_name"] == "长白山恩都里"
    assert tn_jl["display_competition_name"] == "吉林（长白山恩都里）"
    assert "吉林九台" in tn_jl["corporate_name"]
    assert tn_jl["historical_season_names"][SEASON_2526] == "吉林九台农商银行"
    # Backward compatibility with AGT v0.5.0.post1 top-level record/ratings
    assert "record" in prof_jl and "ratings" in prof_jl

    prof_gs = _call_jsonrpc(srv, "get_team_profile", {"club": GS_ORG, "season": SEASON_2627})
    tn_gs = prof_gs["team_names"]
    assert tn_gs["competition_name"] == "浙江浙商证券"
    assert tn_gs["display_competition_name"] == "广厦（浙江浙商证券）"
    assert "浙江广厦" in tn_gs["corporate_name"]

    prof_ln = _call_jsonrpc(srv, "get_team_profile", {"club": LN_ORG, "season": SEASON_2627})
    assert prof_ln["team_names"]["competition_name"] == "辽宁本钢"
    assert prof_ln["team_names"]["display_competition_name"] == "辽宁本钢"
    assert "辽宁沈阳三生" in prof_ln["team_names"]["corporate_name"]

    prof_sz = _call_jsonrpc(srv, "get_team_profile", {"club": SZ_ORG, "season": SEASON_2627})
    assert prof_sz["team_names"]["competition_name"] == "深圳马可波罗"
    assert "深圳新世纪" in prof_sz["team_names"]["corporate_name"]

    # 2) Q2 Attack #4: Querying 2025-2026 historical game MUST return 2025-2026 season_team_name, NEVER 2026-2027!
    dos_hist = _call_jsonrpc(srv, "get_game_dossier", {"game_id": "GAME-2526-HIST-01"})
    assert dos_hist["team_names"]["home"]["competition_name"] == "广东昊铂"
    assert dos_hist["team_names"]["away"]["competition_name"] == "吉林九台农商银行"
    assert dos_hist["team_names"]["away"]["display_competition_name"] == "吉林九台农商银行"

    # 3) Exposed in get_research_pack and list_changes
    pack_gd = _call_jsonrpc(srv, "get_research_pack", {"subject": GD_ORG, "season": SEASON_2627, "opponent": SZ_ORG})
    assert pack_gd["team_names"]["competition_name"] == "广东东阳光"
    assert "广东宏远" in pack_gd["team_names"]["corporate_name"]
    assert isinstance(pack_gd["matchup_context"], dict)
    assert pack_gd["matchup_context"]["opponent_organization_id"] == SZ_ORG

    chg = _call_jsonrpc(srv, "list_changes", {})
    jl_chg = next(x for x in chg["newly_occurred_changes"] if JL_ORG in (x.get("organization_ids") or []))
    assert jl_chg["team_names"][JL_ORG]["display_competition_name"] == "吉林（长白山恩都里）"


# ---------------------------------------------------------------------------
# T282-05 (ENG-282-E2): Homophone / Club-Scoped Edit-Distance-1 & Anti-Ghost-Dossier (Q2 Attack #2)
# ---------------------------------------------------------------------------
def test_req282_e2_homophone_edit_distance_and_anti_ghost_dossier() -> None:
    ds = _build_stage4_dataset()
    srv = TieredKnowledgeMCPServer(ds)

    # 1) Homophone "邹雨辰" -> uniquely resolves to "邹雨宸" (PERS-282000000006) without external pinyin_lookup.json!
    pack_zyc = _call_jsonrpc(srv, "get_research_pack", {"subject": "邹雨辰", "season": SEASON_2627})
    assert pack_zyc.get("not_found") is False
    assert pack_zyc["entity_profile"]["person_uid"] == "PERS-282000000006"
    assert pack_zyc["entity_profile"]["canonical_name"] == "邹雨宸"
    assert pack_zyc["resolution_meta"]["mode"] == "PINYIN_HOMOPHONE"
    assert pack_zyc["resolution_meta"]["queried_name"] == "邹雨辰"
    assert pack_zyc["resolution_meta"]["resolved_name"] == "邹雨宸"

    form_zyc = _call_jsonrpc(srv, "get_player_form", {"name": "邹雨辰", "season": SEASON_2627})
    assert form_zyc["person_uid"] == "PERS-282000000006"
    assert form_zyc["resolution_meta"]["mode"] == "PINYIN_HOMOPHONE"

    dos_zyc = _call_jsonrpc(srv, "get_person_dossier", {"name": "邹雨辰"})
    assert dos_zyc["status"] == "FOUND"
    assert dos_zyc["person_uid"] == "PERS-282000000006"
    assert dos_zyc["resolution_meta"]["mode"] == "PINYIN_HOMOPHONE"

    # 2) Club-scoped edit distance 1: "陈家正" with club="广东" -> uniquely resolves to "陈家政" (PERS-282000000004)
    # Wait: note "陈家正" is ALSO a pinyin homophone ("chenjiazheng") OR let's test non-homophone 1-char typo "陈佳政" -> "chenjiazheng" vs non-homophone "陈家政" typo "陈家跃"!
    pack_typo = _call_jsonrpc(srv, "get_research_pack", {"subject": "陈家跃", "club_hint": "广东", "season": SEASON_2627})
    assert pack_typo.get("not_found") is False
    assert pack_typo["entity_profile"]["person_uid"] == "PERS-282000000004"
    assert pack_typo["resolution_meta"]["mode"] == "CLUB_SCOPED_EDIT_DISTANCE_1"

    # Without club_hint, cross-league edit-distance-1 guessing is strictly forbidden!
    pack_no_club = _call_jsonrpc(srv, "get_research_pack", {"subject": "陈家跃", "season": SEASON_2627})
    assert pack_no_club.get("not_found") is True
    assert pack_no_club["resolution_meta"]["mode"] == "NOT_FOUND_REJECTED"

    # 3) Q2 Attack #2a: Cross-club homophone collision ("张皓" matches "张昊" in GD and "张浩" in QD)
    pack_amb_hom = _call_jsonrpc(srv, "get_research_pack", {"subject": "张皓", "season": SEASON_2627})
    assert pack_amb_hom.get("not_found") is True
    assert pack_amb_hom["resolution_meta"]["mode"] == "AMBIGUOUS_REJECTED"
    assert len(pack_amb_hom["resolution_meta"]["candidates"]) == 2

    # With club_hint="青岛", disambiguates uniquely to Qingdao "张浩" (PERS-282000000009)!
    pack_disamb = _call_jsonrpc(srv, "get_research_pack", {"subject": "张皓", "club_hint": "青岛", "season": SEASON_2627})
    assert pack_disamb.get("not_found") is False
    assert pack_disamb["entity_profile"]["person_uid"] == "PERS-282000000009"
    assert pack_disamb["resolution_meta"]["mode"] == "PINYIN_HOMOPHONE"

    # 4) Q2 Attack #2b: Same-club edit-distance-1 tie ("张家政" on GD is distance 1 from BOTH "陈家政" and "张家睿"!)
    pack_tie = _call_jsonrpc(srv, "get_research_pack", {"subject": "张家政", "club_hint": "广东", "season": SEASON_2627})
    assert pack_tie.get("not_found") is True
    assert pack_tie["resolution_meta"]["mode"] == "AMBIGUOUS_REJECTED"
    tie_uids = {c.get("person_uid") or c.get("entity_id") for c in pack_tie["resolution_meta"]["candidates"]}
    assert tie_uids == {"PERS-282000000004", "PERS-282000000005"}

    # 5) Anti-Ghost-Dossier: Unknown person must NEVER return a 0-season/0-game fake organization or player card
    pack_ghost = _call_jsonrpc(srv, "get_research_pack", {"subject": "绝对不存在的虚构球员", "season": SEASON_2627})
    assert pack_ghost.get("not_found") is True
    assert pack_ghost["resolution_meta"]["mode"] == "NOT_FOUND_REJECTED"
    assert not pack_ghost.get("entity_profile")


# ---------------------------------------------------------------------------
# T282-06 (ENG-282-E2 & E0): Envelope Lock, Foreign Roster Bridging, Dirty Cache & Three-Way Parity
# ---------------------------------------------------------------------------
def test_req282_e2_envelope_lock_foreign_bridging_dirty_cache_and_parity(tmp_path: Path) -> None:
    ds = _build_stage4_dataset()
    srv = TieredKnowledgeMCPServer(ds)

    # 1) Single-game linked_content excludes /news_register/ & 5-club roundup, keeps 2-club recap + attributed_quotes
    dos_gd = _call_jsonrpc(srv, "get_game_dossier", {"game_id": "GAME-2627-GD55"})
    linked_ids = {item["envelope_id"] for item in dos_gd["linked_content"]}
    assert "ENV-282-REG-POLLUTION" not in linked_ids, "/news_register/ must never enter single-game linked_content"
    assert "ENV-282-ROUNDUP-5CLUBS" not in linked_ids, ">=3-club roundup must never enter single-game linked_content"
    assert "ENV-282-GD55-RECAP" in linked_ids
    recap_env = next(item for item in dos_gd["linked_content"] if item["envelope_id"] == "ENV-282-GD55-RECAP")
    assert isinstance(recap_env.get("attributed_quotes"), list) and len(recap_env["attributed_quotes"]) == 1
    assert len(recap_env["attributed_quotes"][0]["quote_zh"]) <= 80

    # 2) Foreign roster bridging + Q2 Attack #3 (same-club same-season "Smith" collision kept UNDECIDED)
    rost_bk = _call_jsonrpc(srv, "get_club_roster", {"club": BK_ORG, "season": SEASON_2627})
    bk_for = rost_bk["active_roster"]["foreign"]
    sull_row = next(r for r in bk_for if "萨林杰" in str(r.get("player_zh") or ""))
    assert sull_row["person_uid"] == "PERS-282000000010"
    assert sull_row["identity_track"] == "CONFIRMED"

    qd_for_raw = [r for r in ds.foreign_rows if r.get("organization_id") == QD_ORG]
    assert len(qd_for_raw) == 2
    assert all(r.get("person_uid") is None and r.get("identity_track") == "UNDECIDED" for r in qd_for_raw), (
        "Q2 Guard violated: two 'Smith' foreign rows on same club/season must stay person_uid=None (UNDECIDED)"
    )

    # 3) Youth <18 exact YYYY-MM-DD birthday & INV-17 zero combine leakage on public/club_media
    pack_youth = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-282000000004", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    assert pack_youth["entity_profile"]["birth_date"] == "2009-04-15"
    for low_auth in (PUBLIC_AUTH, MEDIA_AUTH):
        pack_hxn = _call_jsonrpc(srv, "get_research_pack", {"subject": "PERS-282000000013", "season": SEASON_2627}, auth_context=low_auth)
        blob = json.dumps(pack_hxn, ensure_ascii=False)
        assert "wingspan_cm" not in blob and "198.5" not in blob

    # 4) Full refresh pipeline: stage_timings_ms, SQLite ro == pure-memory parity, zero -wal/-shm, zero .sqlite3 in tarballs,
    #    and Q2 Attack #5 dirty_cache invalidation when season_totals or season_team_name updates!
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir(parents=True, exist_ok=True)
    _write_json(seed_dir / "organization_profiles.json", {"schema": "cba-kb.organization-profiles.v1", "organizations": _all_21_orgs()})
    _write_manifest(seed_dir)

    ev_bytes = b"req282-pipeline-verified-evidence"
    ev_sha = hashlib.sha256(ev_bytes).hexdigest()

    def _make_batch(bdir: Path, *, with_totals: bool, jilin_sponsor: str) -> Path:
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "evidence").mkdir(parents=True, exist_ok=True)
        (bdir / "evidence" / f"{ev_sha}.html").write_bytes(ev_bytes)
        _write_json(bdir / "verified_originals.json", [ev_sha])
        _write_json(bdir / "organization_profiles.json", {"schema": "cba-kb.organization-profiles.v1", "organizations": _all_21_orgs()})
        _write_json(
            bdir / "person_registry.json",
            {
                "schema": "cba-kb.person-registry.v1",
                "persons": [
                    {
                        "person_uid": "PERS-282100000001",
                        "canonical_name": "胡金秋",
                        "primary_role": "PLAYER",
                        "roles": ["PLAYER"],
                        "primary_organization_id": GS_ORG,
                        "current_club": "浙江广厦",
                        "birth_date": "1997-09-24",
                    },
                    {
                        "person_uid": "PERS-282100000002",
                        "canonical_name": "贾里德·萨林杰",
                        "english_name": "Jared Sullinger",
                        "aliases": ["萨林杰"],
                        "primary_role": "PLAYER",
                        "roles": ["PLAYER"],
                        "primary_organization_id": BK_ORG,
                        "current_club": "北京控股",
                        "birth_date": "1992-03-04",
                    },
                ],
            },
        )
        _write_json(
            bdir / "person_bio_profiles.json",
            {
                "schema": "cba-kb.person-bio-profiles.v1",
                "profiles": [
                    {
                        "person_uid": "PERS-282100000001",
                        "canonical_name": "胡金秋",
                        "birth_date": "1997-09-24",
                        "height_cm": 210,
                        "weight_kg": 111,
                        "visibility": "public_safe",
                        "rights": {"public_export_allowed": True},
                        "evidence_refs": [{"source_url": "https://official.req282.test/bio/hjq", "raw_sha256": ev_sha, "fields": ["birth_date"]}],
                    },
                    {
                        "person_uid": "PERS-282100000002",
                        "canonical_name": "贾里德·萨林杰",
                        "birth_date": "1992-03-04",
                        "height_cm": 206,
                        "weight_kg": 127,
                        "visibility": "public_safe",
                        "rights": {"public_export_allowed": True},
                        "evidence_refs": [{"source_url": "https://official.req282.test/bio/sull", "raw_sha256": ev_sha, "fields": ["birth_date"]}],
                    },
                ],
            },
        )
        _write_jsonl(
            bdir / "registration_roster.jsonl",
            [
                {
                    "record_id": "reg-282-hjq",
                    "person_uid": "PERS-282100000001",
                    "player_name": "胡金秋",
                    "organization_id": GS_ORG,
                    "club": "浙江广厦",
                    "season": SEASON_2627,
                    "role": "PLAYER",
                    "status": "ACTIVE",
                    "raw_sha256": ev_sha,
                    "source_url": "https://official.req282.test/reg/hjq",
                    "published_at": "2026-10-10T00:00:00Z",
                    "rights": {"public_export_allowed": True},
                    "visibility": "public_safe",
                }
            ],
        )
        _write_jsonl(
            bdir / "unresolved_registrations.jsonl",
            [
                {
                    "canonical_name": "萨林杰",
                    "player_en": "Jared Sullinger",
                    "organization_id": BK_ORG,
                    "club": "北京控股",
                    "season": SEASON_2627,
                    "registration_type": "FOREIGN",
                    "status": "REGISTERED",
                    "raw_sha256": ev_sha,
                    "source_url": "https://official.req282.test/reg/bk-sull",
                    "published_at": "2026-10-12T00:00:00Z",
                    "rights": {"public_export_allowed": True},
                    "visibility": "public_safe",
                }
            ],
        )
        c_row: Dict[str, Any] = {
            "person_uid": "PERS-282100000001",
            "player_name": "胡金秋",
            "season": SEASON_2526,
            "competition_phase": "REGULAR",
            "club": "浙江广厦",
            "team_id": GS_ORG,
            "games_played": 45,
            "points_per_game": 22.0,
            "raw_sha256": ev_sha,
            "source_url": "https://official.req282.test/stats/hjq-2526",
        }
        if with_totals:
            c_row["season_totals"] = {"points_total": 4990}
        _write_jsonl(bdir / "career_stats.jsonl", [c_row])
        _write_jsonl(
            bdir / "game_logs" / "2026-2027.jsonl",
            [
                {
                    "game_id": "GAME-PIPE-282-01",
                    "season": SEASON_2627,
                    "game_date": "2026-12-15",
                    "person_uid": "PERS-282100000001",
                    "player_name": "胡金秋",
                    "club": "浙江浙商证券",
                    "team_id": GS_ORG,
                    "opponent": jilin_sponsor,
                    "minutes_played": 34,
                    "points": 18,
                    "rebounds": 10,
                    "assists": 2,
                    "field_goals_made": 8,
                    "field_goals_attempted": 12,
                    "three_point_made": 0,
                    "three_point_attempted": 1,
                    "free_throws_made": 2,
                    "free_throws_attempted": 2,
                }
            ],
        )
        _write_jsonl(
            bdir / "match_results.jsonl",
            [
                {
                    "game_id": "GAME-PIPE-282-01",
                    "season": SEASON_2627,
                    "game_date": "2026-12-15",
                    "status": "FINAL",
                    "match_type": "REGULAR",
                    "round": 18,
                    "home_org_id": GS_ORG,
                    "home_team": "浙江浙商证券",
                    "home_score": 108,
                    "away_org_id": JL_ORG,
                    "away_team": jilin_sponsor,
                    "away_score": 95,
                    "quarter_scores": {"home": [27, 27, 27, 27], "away": [24, 24, 23, 24]},
                }
            ],
        )
        _write_jsonl(
            bdir / "club_season_standings.jsonl",
            [
                {
                    "organization_id": GS_ORG,
                    "season": SEASON_2627,
                    "season_team_name": "浙江浙商证券",
                    "canonical_club_name": "浙江广厦",
                    "wins": 15,
                    "losses": 2,
                    "rank": 1,
                    "regular_raw_sha256": ev_sha,
                    "source_url": "https://official.req282.test/st/gs",
                    "known_time": "2026-12-16T00:00:00Z",
                },
                {
                    "organization_id": JL_ORG,
                    "season": SEASON_2627,
                    "season_team_name": jilin_sponsor,
                    "canonical_club_name": "吉林九台",
                    "wins": 6,
                    "losses": 11,
                    "rank": 16,
                    "regular_raw_sha256": ev_sha,
                    "source_url": "https://official.req282.test/st/jl",
                    "known_time": "2026-12-16T00:00:00Z",
                },
            ],
        )
        _write_json(bdir / "domain_coverage.json", _domain_coverage_payload("2026-12-16T00:00:00Z"))
        _write_json(
            bdir / "operational_checkpoint.json",
            {"target_season": SEASON_2627, "observed_until": "2026-12-16T00:00:00Z"},
        )
        _write_manifest(bdir)
        return bdir

    b1 = _make_batch(tmp_path / "b1", with_totals=False, jilin_sponsor="吉林九台农商银行")
    out1 = tmp_path / "out1"
    rec1 = instance_refresh.refresh_instance_shards(b1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    assert rec1["semantic_invariants_passed"] is True and rec1["semantic_invariant_violations"] == 0

    cp1 = json.loads((out1 / "staging" / "operational_checkpoint.json").read_text(encoding="utf-8"))
    assert isinstance(cp1.get("stage_timings_ms"), dict)
    assert isinstance(cp1["stage_timings_ms"].get("total_ms"), int) and cp1["stage_timings_ms"]["total_ms"] >= 0

    # Zero -wal/-shm sidecars and zero .sqlite3 inside any *.tar.gz
    assert not list(out1.rglob("*-wal")) and not list(out1.rglob("*-shm"))
    for tgz in out1.rglob("*.tar.gz"):
        with tarfile.open(tgz, "r:gz") as tf:
            for m in tf.getmembers():
                assert not m.name.endswith((".sqlite3", "-wal", "-shm"))

    ds_p1 = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    srv_p1 = TieredKnowledgeMCPServer(ds_p1)
    dos_p1 = _call_jsonrpc(srv_p1, "get_game_dossier", {"game_id": "GAME-PIPE-282-01"})
    assert not any(s["code"] == "EXACT_CAREER_MILESTONE" for s in dos_p1["news_value_signals"])

    # Pass 2: update career_stats.jsonl with season_totals={"points_total": 4990} & Jilin sponsor -> "长白山恩都里"
    b2 = _make_batch(tmp_path / "b2", with_totals=True, jilin_sponsor="长白山恩都里")
    out2 = tmp_path / "out2"
    rec2 = instance_refresh.refresh_instance_shards(
        b2, out2, history_dirs=[seed_dir], previous_output_dir=out1, reject_synthetic_stubs=False,
    )
    assert rec2["semantic_invariants_passed"] is True and rec2["semantic_invariant_violations"] == 0

    hashes1 = json.loads((out1 / "person_dirty_hashes.json").read_text(encoding="utf-8"))["hashes"]
    hashes2 = json.loads((out2 / "person_dirty_hashes.json").read_text(encoding="utf-8"))["hashes"]
    assert hashes1["PERS-282100000001"] != hashes2["PERS-282100000001"], (
        "Q2 Guard violated: updating career_stats.season_totals / standings season_team_name must invalidate dirty hash!"
    )

    # Verify SQLite mode=ro vs pure-memory fallback strict parity on Pass 2 shards
    ds_sql = KnowledgeDataset.from_sharded_dir(out2 / "shards")
    (out2 / "runtime_index.sqlite3").unlink()
    ds_mem = KnowledgeDataset.from_sharded_dir(out2 / "shards")
    srv_sql, srv_mem = TieredKnowledgeMCPServer(ds_sql), TieredKnowledgeMCPServer(ds_mem)

    dos_sql = _call_jsonrpc(srv_sql, "get_game_dossier", {"game_id": "GAME-PIPE-282-01"})
    dos_mem = _call_jsonrpc(srv_mem, "get_game_dossier", {"game_id": "GAME-PIPE-282-01"})
    assert dos_sql == dos_mem
    assert any(s["code"] == "EXACT_CAREER_MILESTONE" for s in dos_sql["news_value_signals"]), (
        "4990 + 18 = 5008 must cross 5000 milestone after Pass 2 incremental season_totals backfill!"
    )
    assert dos_sql["team_names"]["away"]["display_competition_name"] == "吉林（长白山恩都里）"

    rost_bk2 = _call_jsonrpc(srv_sql, "get_club_roster", {"club": BK_ORG, "season": SEASON_2627})
    assert rost_bk2["active_roster"]["foreign"][0]["person_uid"] == "PERS-282100000002"
    assert rost_bk2["active_roster"]["foreign"][0]["identity_track"] == "CONFIRMED"


# ---------------------------------------------------------------------------
# T282-07 (ENG-282-E3): Byte-Exact Wire Contract v3.4.0 & 0-Byte Frozen Locks
# ---------------------------------------------------------------------------
def test_req282_e3_wire_contract_v3_4_and_frozen_sha256_locks() -> None:
    c34_path = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_4.json"
    assert c34_path.is_file(), "docs/contracts/cross_repo_contract_v3_4.json is missing"
    raw_bytes = c34_path.read_bytes()
    assert len(raw_bytes) == EXPECTED_CONTRACT_V3_4_BYTES, f"Expected 2688 bytes, got {len(raw_bytes)}"
    assert hashlib.sha256(raw_bytes).hexdigest() == EXPECTED_CONTRACT_V3_4_SHA256

    c34 = json.loads(raw_bytes.decode("utf-8"))
    assert hasattr(rulesets_and_slo, "validate_cross_repo_contract_v3_4")
    assert rulesets_and_slo.validate_cross_repo_contract_v3_4(c34) == []

    # Negative validation checks
    for mut_fn in (
        lambda d: d.update({"contract_version": "3.3.0"}),
        lambda d: d["min_versions"].update({"cba-kb-engine": "2.8.1"}),
        lambda d: d["engine_mcp_contract_v3_4"].update({"mcp_tools_count": 16}),
        lambda d: d["engine_mcp_contract_v3_4"].update({"single_game_envelope_org_cardinality_lock": 5}),
        lambda d: d["engine_mcp_contract_v3_4"].update({"news_value_signal_codes": ["UPSET_WIN"]}),
        lambda d: d["collector_v3_4_guarantees"].update({"attributed_quote_max_chars": 160}),
        lambda d: d["agent_mcp_contract_v1_2"].update({"agent_mcp_tools_count": 6}),
    ):
        bad = copy.deepcopy(c34)
        mut_fn(bad)
        errs = rulesets_and_slo.validate_cross_repo_contract_v3_4(bad)
        assert errs, f"Validator failed to reject mutated v3.4 contract: {bad}"

    # Verify 0-byte SHA-256 locks on v3/v3_1/v3_2/v3_3 contracts, drive*.py, and snowball*.py
    for rel_path, expected_sha in FROZEN_SHA256_LOCKS.items():
        fp = REPO_ROOT / rel_path
        assert fp.is_file(), f"Frozen file missing: {rel_path}"
        actual_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
        assert actual_sha == expected_sha, f"Frozen file {rel_path} modified! {actual_sha} != {expected_sha}"
