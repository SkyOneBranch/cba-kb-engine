"""REQ-265 (v2.6.5 Pre-Phase-2 Iteration 2) Stage A frozen T1 acceptance tests (100% synthetic/desensitized).

Falsifies v2.6.4 (372daf3a38e9b77f95326226ca522c4ab413fea6) across all 8 AC groups:
- AC-265-M1-1: Bio non-empty field protection merge + string metric coercion ("195cm" -> 195) in staging & HTML.
- AC-265-M1-2: Foreign cross-source FK normalization, Han exclusion in player_en, Beijing/Guangsha aliases (北京首钢/浙江浙证).
- AC-265-M1-3: Club tri-slot name separation, state-aware & deduped <p class="deck">, removal of unsourced 湖北新世纪,
  and standings-driven team name history aggregation (preserving ## 球队名称与冠名沿革 for test_req263).
- AC-265-M1-4: Long-serving player methodology note + citation, CitationRegistry #fn- across core club sections,
  and INV-13..15 fail-closed enforcement (enabled_invariants == 15).
- AC-265-M2-1: MCP search_evidence (stdlib FTS5/BM25 + ClubRegistry synonym expansion + pre-scoring tier gate).
- AC-265-M2-2: MCP read_evidence (paragraph_index + context_window) + MCP resources/list & resources/read protocol.
- AC-265-M2-3: MCP list_changes (four-time separation: newly_occurred_changes vs historical_backfills_and_corrections).
- AC-265-M2-4: Unified MCP response envelope & expected_generation_id pinning (GENERATION_REVOKED_RESTART_REQUIRED).
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List

import pytest

from cba_kb.club_registry import _CLUB_SPECS, ClubRegistry
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset, TIERED_TOOL_DEFINITIONS
from cba_kb.semantic_invariants import PRODUCTION_COUNTER_BASELINES, run_semantic_invariants

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
BJ_ORG = "ORG-CBA-BEIJING"
GS_ORG = "ORG-CBA-GUANGSHA"
BY_ORG = "ORG-CBA-BAYI"

SEASON_1415 = "2014-2015"
SEASON_1516 = "2015-2016"
SEASON_1617 = "2016-2017"
SEASON_1718 = "2017-2018"
SEASON_1819 = "2018-2019"
SEASON_1920 = "2019-2020"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

PUBLIC_AUTH = AuthContext("public", "test-req265", "test:public", True)
MEDIA_AUTH = AuthContext("club_media", "test-req265", "test:media", True)
OWNER_AUTH = AuthContext("owner", "test-req265", "test:owner", True)
SOURCE_URL_BASE = "https://records.req265.test/official"


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _write_evidence(root: Path, text: str) -> str:
    blob = text.encode("utf-8")
    digest = hashlib.sha256(blob).hexdigest()
    ev = root / "evidence" / f"{digest}.txt"
    ev.parent.mkdir(parents=True, exist_ok=True)
    ev.write_bytes(blob)
    return digest


def _write_manifest(batch: Path, *, contract_version: str = "0.2.0") -> None:
    files_sha = {
        p.relative_to(batch).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(batch.rglob("*"))
        if p.is_file() and p.name != "manifest.json"
    }
    _write_json(
        batch / "manifest.json",
        {
            "contract_version": contract_version,
            "batch_id": batch.name,
            "files_sha256": files_sha,
        },
    )


def _domain_coverage_payload(ts: str) -> Dict[str, Any]:
    sources = {
        k: {
            "status": "SUCCEEDED",
            "stale": False,
            "last_attempt_at": ts,
            "last_success_at": ts,
        }
        for k in ("domestic", "coaches", "notices", "national_games", "fiba_reports")
    }
    return {
        "schema": "cba-kb.domain-coverage.v1",
        "freshness": {
            "last_attempt_at": ts,
            "last_success_at": ts,
            "stale": False,
            "sources": sources,
        },
    }


def _all_21_orgs(*, swap_sz_gd: bool = False) -> List[Dict[str, Any]]:
    orgs: List[Dict[str, Any]] = []
    for spec in _CLUB_SPECS:
        canon = spec.canonical_name
        if swap_sz_gd and spec.organization_id == SZ_ORG:
            canon = "深圳新世纪"
        elif swap_sz_gd and spec.organization_id == GD_ORG:
            canon = "广东宏远"
        orgs.append(
            {
                "organization_id": spec.organization_id,
                "canonical_name": canon,
                "short_name": spec.short_name,
                "aliases": list(dict.fromkeys([spec.canonical_name, spec.short_name, *spec.short_names, *spec.predecessors])),
                "status": spec.status,
                "seasons": [SEASON_1718, SEASON_1819, SEASON_1920] if spec.status == "HISTORICAL_DISSOLVED" else [SEASON_2526, SEASON_2627],
            }
        )
    return orgs


def _init_seed(
    root: Path,
    *,
    observed_until: str = "2026-12-02",
    release_id: str = "seed-265",
    orgs: List[Dict[str, Any]] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "observed_until": observed_until,
            "target_season": SEASON_2627,
            "schema_version": "2.6.5",
        },
    )
    _write_json(root / "organization_profiles.json", {"organizations": orgs or _all_21_orgs()})
    _write_json(root / "person_registry.json", {"persons": []})
    _write_json(root / "person_bio_profiles.json", {"profiles": []})
    _write_json(root / "club_season_roster_ledger.json", {"records": []})
    _write_json(root / "registration_time_slices.json", {"records": []})
    _write_json(root / "staff_snapshots.json", {"records": []})
    _write_json(root / "story_records.json", {"records": []})
    _write_json(root / "social_profiles.json", {"profiles": []})
    _write_json(root / "social_posts.json", {"records": []})
    _write_json(root / "career_stats.json", {"season_stats": [], "game_logs": []})
    _write_json(root / "overseas_tenures.json", {"records": []})
    _write_json(root / "domain_coverage.json", _domain_coverage_payload(f"{observed_until}T06:00:00Z"))
    return root


def _extract_club_html(out_dir: Path, slug: str) -> str:
    for candidate in (
        out_dir / "public_site" / "clubs" / f"{slug}.html",
        out_dir / "public_site" / "clubs" / slug / "index.html",
    ):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise FileNotFoundError(f"Club HTML not found for {slug}")


def _extract_foreign_tables(html_text: str) -> List[List[List[str]]]:
    tables: List[List[List[str]]] = []
    for tbl_body in re.findall(r"<h3[^>]*>[^<]*外籍球员名单</h3>\s*<table[^>]*>(.*?)</table>", html_text, re.S):
        tbody_m = re.search(r"<tbody>(.*?)</tbody>", tbl_body, re.S)
        body = tbody_m.group(1) if tbody_m else tbl_body
        rows: List[List[str]] = []
        for tr in re.findall(r"<tr>(.*?)</tr>", body, re.S):
            cells = [re.sub(r"<[^>]+>", "", td).strip() for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if cells:
                rows.append(cells)
        tables.append(rows)
    return tables


# ---------------------------------------------------------------------------
# AC-265-M1-1: Bio non-empty protection merge & "195cm" bidirectional int coercion
# ---------------------------------------------------------------------------


def test_ac265_m1_1_bio_non_empty_protection_and_metric_int_coercion(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_m1_1", observed_until="2026-12-01")
    batch_dir = tmp_path / "batch_m1_1"
    out_dir = tmp_path / "out_m1_1"

    ev_seed = _write_evidence(seed_dir, "synthetic seed bio evidence")
    ev_batch = _write_evidence(batch_dir, "synthetic batch bio and roster evidence")

    persons = [
        {
            "person_uid": "PERS-SYN-265-001",
            "canonical_name": "合成保留球员甲",
            "entity_role": "PLAYER",
            "roles": ["PLAYER"],
            "current_club": "深圳马可波罗",
            "role_tenures": [
                {
                    "organization_id": SZ_ORG,
                    "organization_name": "深圳马可波罗",
                    "season_start": SEASON_2627,
                    "season_end": SEASON_2627,
                    "role": "PLAYER",
                }
            ],
        },
        {
            "person_uid": "PERS-SYN-265-002",
            "canonical_name": "合成新秀球员乙",
            "entity_role": "PLAYER",
            "roles": ["PLAYER"],
            "current_club": "深圳马可波罗",
            "role_tenures": [
                {
                    "organization_id": SZ_ORG,
                    "organization_name": "深圳马可波罗",
                    "season_start": SEASON_2627,
                    "season_end": SEASON_2627,
                    "role": "PLAYER",
                }
            ],
        },
    ]
    _write_json(seed_dir / "person_registry.json", {"persons": persons})
    _write_json(
        seed_dir / "person_bio_profiles.json",
        {
            "profiles": [
                {
                    "person_uid": "PERS-SYN-265-001",
                    "canonical_name": "合成保留球员甲",
                    "position": "后卫",
                    "height_cm": 195,
                    "weight_kg": 88,
                    "evidence_refs": [{"source_url": f"{SOURCE_URL_BASE}/bio-seed", "source_kind": "official_bio", "raw_sha256": ev_seed}],
                }
            ]
        },
    )

    _write_json(batch_dir / "operational_checkpoint.json", {"release_id": "batch-265-m1-1", "observed_until": "2026-12-03", "target_season": SEASON_2627})
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-03T06:00:00Z"))
    _write_json(batch_dir / "person_registry.json", {"persons": persons})
    _write_json(
        batch_dir / "person_bio_profiles.json",
        {
            "profiles": [
                {
                    "person_uid": "PERS-SYN-265-001",
                    "canonical_name": "合成保留球员甲",
                    "position": None,
                    "height_cm": "195cm",
                    "weight_kg": "88.0kg",
                },
                {
                    "person_uid": "PERS-SYN-265-002",
                    "canonical_name": "合成新秀球员乙",
                    "position": "前锋",
                    "height_cm": "206cm",
                    "weight_kg": "102kg",
                },
            ]
        },
    )
    _write_jsonl(
        batch_dir / "club_season_roster_ledger.jsonl",
        [
            {
                "record_key": f"reg-m1-1-{idx}",
                "person_uid": uid,
                "canonical_name": nm,
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "contract_expires_on": "2027-07-31",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": f"{SOURCE_URL_BASE}/m1-1-reg",
                "evidence_sha256": ev_batch,
            }
            for idx, (uid, nm) in enumerate([("PERS-SYN-265-001", "合成保留球员甲"), ("PERS-SYN-265-002", "合成新秀球员乙")], 1)
        ],
    )
    _write_manifest(batch_dir)

    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    staged_bio = json.loads((out_dir / "staging" / "person_bio_profiles.json").read_text(encoding="utf-8"))
    profiles = staged_bio["profiles"] if isinstance(staged_bio.get("profiles"), list) else list(staged_bio.get("profiles", {}).values())
    by_uid = {p["person_uid"]: p for p in profiles if isinstance(p, dict) and p.get("person_uid")}

    assert by_uid["PERS-SYN-265-001"].get("position") == "后卫", "Null incoming position must NOT overwrite existing non-empty position"
    assert by_uid["PERS-SYN-265-002"].get("position") == "前锋"
    assert type(by_uid["PERS-SYN-265-001"].get("height_cm")) is int and by_uid["PERS-SYN-265-001"]["height_cm"] == 195
    assert type(by_uid["PERS-SYN-265-002"].get("height_cm")) is int and by_uid["PERS-SYN-265-002"]["height_cm"] == 206

    sz_html = _extract_club_html(out_dir, "org-cba-shenzhen")
    assert re.search(r"合成保留球员甲.*?后卫.*?195cm", sz_html, re.S), "PERS-1 must render position 后卫 and height 195cm"
    assert re.search(r"合成新秀球员乙.*?前锋.*?206cm", sz_html, re.S), "PERS-2 must render position 前锋 and height 206cm"


# ---------------------------------------------------------------------------
# AC-265-M1-2: Foreign FK normalization, Han exclusion in player_en & BJ/GS aliases
# ---------------------------------------------------------------------------


def test_ac265_m1_2_foreign_dedup_han_guard_and_bj_gs_aliases(tmp_path: Path) -> None:
    reg = ClubRegistry()
    assert reg.resolve_strict("北京首钢", season=SEASON_2627).organization_id == BJ_ORG
    assert reg.resolve_strict("浙江浙证", season=SEASON_2627).organization_id == GS_ORG

    seed_dir = _init_seed(tmp_path / "seed_m1_2", observed_until="2026-12-01")
    batch_dir = tmp_path / "batch_m1_2"
    out_dir = tmp_path / "out_m1_2"

    ev_for = _write_evidence(batch_dir, "synthetic official foreign registration")
    ev_unres = _write_evidence(batch_dir, "synthetic unresolved foreign notice")

    _write_json(batch_dir / "operational_checkpoint.json", {"release_id": "batch-265-m1-2", "observed_until": "2026-12-03", "target_season": SEASON_2627})
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-03T06:00:00Z"))
    _write_jsonl(
        batch_dir / "foreign_rows.jsonl",
        [
            {
                "record_key": "for-bj-01",
                "organization_id": None,
                "club_official": "北京首钢",
                "season": SEASON_2627,
                "player_zh": "合成外援甲",
                "player_en": "Jabari",
                "jersey_number": "5",
                "position": "前锋",
                "nationality": "美国",
                "registration_type": "FOREIGN",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": f"{SOURCE_URL_BASE}/for-bj",
                "evidence_sha256": ev_for,
            },
            {
                "record_key": "for-gs-01",
                "organization_id": None,
                "club_official": "浙江浙证",
                "season": SEASON_2627,
                "player_zh": "合成外援乙",
                "player_en": "Derrick",
                "jersey_number": "11",
                "position": "后卫",
                "nationality": "美国",
                "registration_type": "FOREIGN",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": f"{SOURCE_URL_BASE}/for-gs",
                "evidence_sha256": ev_for,
            },
        ],
    )
    _write_jsonl(
        batch_dir / "unresolved_registrations.jsonl",
        [
            {
                "record_key": "unres-bj-01",
                "organization_id": BJ_ORG,
                "organization_name": "北京北汽",
                "season": SEASON_2627,
                "canonical_name": "合成外援甲",
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "person_uid": None,
                "registration_status_raw": "注册完成",
                "published_at": "2026-11-30",
                "source_url": f"{SOURCE_URL_BASE}/unres-bj",
                "raw_sha256": ev_unres,
                "evidence_sha256": ev_unres,
            },
            {
                "record_key": "unres-gs-01",
                "organization_id": GS_ORG,
                "organization_name": "浙江广厦",
                "season": SEASON_2627,
                "canonical_name": "合成外援乙",
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "person_uid": None,
                "registration_status_raw": "注册完成",
                "published_at": "2026-11-30",
                "source_url": f"{SOURCE_URL_BASE}/unres-gs",
                "raw_sha256": ev_unres,
                "evidence_sha256": ev_unres,
            },
            {
                "record_key": "unres-gs-02",
                "organization_id": GS_ORG,
                "organization_name": "浙江广厦",
                "season": SEASON_2627,
                "canonical_name": "无英文名外援丙",
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "person_uid": None,
                "registration_status_raw": "注册完成",
                "published_at": "2026-11-30",
                "source_url": f"{SOURCE_URL_BASE}/unres-gs-2",
                "raw_sha256": ev_unres,
                "evidence_sha256": ev_unres,
            },
        ],
    )
    _write_manifest(batch_dir)

    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    bj_html = _extract_club_html(out_dir, "org-cba-beijing")
    gs_html = _extract_club_html(out_dir, "org-cba-guangsha")

    bj_tables = _extract_foreign_tables(bj_html)
    assert bj_tables and len(bj_tables[0]) == 1, f"Beijing 2026-2027 foreign table must merge into 1 row, got {bj_tables}"
    assert bj_tables[0][0][0] == "合成外援甲"
    assert bj_tables[0][0][1] == "Jabari"
    assert bj_tables[0][0][3] == "5"

    gs_tables = _extract_foreign_tables(gs_html)
    assert gs_tables and len(gs_tables[0]) == 2, f"Guangsha 2026-2027 foreign table must have 2 unique rows, got {gs_tables}"
    by_zh = {row[0]: row for row in gs_tables[0]}
    assert by_zh["合成外援乙"][1] == "Derrick" and by_zh["合成外援乙"][3] == "11"
    assert by_zh["无英文名外援丙"][1] in ("—", "-"), f"Missing English name must render as —/-, never Han: {by_zh['无英文名外援丙']}"
    for row in gs_tables[0] + bj_tables[0]:
        assert not re.search(r"[\u4e00-\u9fff]", row[1]), f"Han character leaked into English name column: {row}"

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    bj_mcp = ds.call_tool("get_club_roster", {"club": "北京首钢", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    gs_mcp = ds.call_tool("get_club_roster", {"club": "广厦", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    bj_active_names = [str(r.get("player_zh") or r.get("canonical_name") or r.get("player_name") or "") for r in bj_mcp.get("active_roster", [])]
    gs_active_names = [str(r.get("player_zh") or r.get("canonical_name") or r.get("player_name") or "") for r in gs_mcp.get("active_roster", [])]
    assert bj_active_names.count("合成外援甲") == 1, f"MCP Beijing active_roster duplicated foreign player: {bj_active_names}"
    assert gs_active_names.count("合成外援乙") == 1, f"MCP Guangsha active_roster duplicated foreign player: {gs_active_names}"


# ---------------------------------------------------------------------------
# AC-265-M1-3: Tri-slot club names, state-aware deduped deck, no 湖北新世纪, standings history
# ---------------------------------------------------------------------------


def test_ac265_m1_3_club_trislot_names_deck_hygiene_and_standings_history(tmp_path: Path) -> None:
    sz_spec = next(s for s in _CLUB_SPECS if s.organization_id == SZ_ORG)
    assert all("湖北新世纪" not in x for x in (*sz_spec.predecessors, *(t[1] for t in sz_spec.name_history)))

    seed_dir = _init_seed(tmp_path / "seed_m1_3", observed_until="2026-12-01", orgs=_all_21_orgs(swap_sz_gd=True))
    batch_no = tmp_path / "batch_m1_3_no_standings"
    out_no = tmp_path / "out_m1_3_no_standings"
    ev_reg = _write_evidence(batch_no, "synthetic roster evidence for m1_3")
    _write_json(batch_no / "operational_checkpoint.json", {"release_id": "batch-265-m1-3a", "observed_until": "2026-12-03", "target_season": SEASON_2627})
    _write_json(batch_no / "domain_coverage.json", _domain_coverage_payload("2026-12-03T06:00:00Z"))
    _write_json(
        batch_no / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": "PERS-SYN-265-M13",
                    "canonical_name": "合成沿革球员",
                    "entity_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳马可波罗",
                            "season_start": SEASON_2627,
                            "season_end": SEASON_2627,
                            "role": "PLAYER",
                        }
                    ],
                }
            ]
        },
    )
    _write_jsonl(
        batch_no / "club_season_roster_ledger.jsonl",
        [
            {
                "record_key": "reg-m1-3-sz",
                "person_uid": "PERS-SYN-265-M13",
                "canonical_name": "合成沿革球员",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": f"{SOURCE_URL_BASE}/m1-3-reg",
                "evidence_sha256": ev_reg,
            }
        ],
    )
    _write_manifest(batch_no)

    refresh_instance_shards(batch_no, out_no, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    sz_html = _extract_club_html(out_no, "org-cba-shenzhen")
    assert "法定俱乐部全称" in sz_html and "深圳新世纪烈豹篮球俱乐部" in sz_html
    assert re.search(r"当前参赛队名（冠名）.*?深圳马可波罗", sz_html, re.S), "Current team name slot must be 深圳马可波罗"
    assert re.search(r"常用简称.*?深圳\s*/\s*深圳新世纪", sz_html, re.S), "Short name slot must be 深圳 / 深圳新世纪"
    assert "湖北新世纪" not in sz_html, "Unsourced hardcoded 湖北新世纪 must be removed"
    assert "球队名称与冠名沿革" in sz_html, "Must preserve ## 球队名称与冠名沿革 even without standings (test_req263 compat)"

    gd_html = _extract_club_html(out_no, "org-cba-guangdong")
    assert re.search(r"当前参赛队名（冠名）.*?广东东阳光", gd_html, re.S), "Guangdong current team name slot must be 广东东阳光"

    by_html = _extract_club_html(out_no, "org-cba-bayi")
    by_deck_m = re.search(r'<p class="deck">(.*?)</p>', by_html, re.S)
    assert by_deck_m is not None
    assert "现参赛" not in by_deck_m.group(1), "HISTORICAL_DISSOLVED Bayi deck must use historical tense"

    for spec in _CLUB_SPECS:
        c_html = _extract_club_html(out_no, spec.organization_id.lower())
        deck_m = re.search(r'<p class="deck">(.*?)</p>', c_html, re.S)
        assert deck_m is not None
        deck_txt = re.sub(r"<[^>]+>", "", deck_m.group(1))
        dup_m = re.search(r"现参赛队名：([^，]+)，简称([^）]+)", deck_txt)
        assert not (dup_m and dup_m.group(1).strip() == dup_m.group(2).strip()), f"Duplicate deck wording on {spec.organization_id}: {deck_txt}"

    # Part B: with club_season_standings.jsonl carrying regular_raw_sha256
    batch_with = tmp_path / "batch_m1_3_with_standings"
    shutil.copytree(batch_no, batch_with)
    ev_stand = _write_evidence(batch_with, "synthetic official standings 2014-2017")
    _write_jsonl(
        batch_with / "club_season_standings.jsonl",
        [
            {
                "organization_id": SZ_ORG,
                "season": SEASON_1415,
                "season_team_name": "东莞马可波罗",
                "wins": 25,
                "losses": 13,
                "rank": 8,
                "source_url": f"{SOURCE_URL_BASE}/standings-1415",
                "regular_raw_sha256": ev_stand,
            },
            {
                "organization_id": SZ_ORG,
                "season": SEASON_1516,
                "season_team_name": "深圳马可波罗",
                "wins": 19,
                "losses": 19,
                "rank": 9,
                "source_url": f"{SOURCE_URL_BASE}/standings-1516",
                "regular_raw_sha256": ev_stand,
            },
            {
                "organization_id": SZ_ORG,
                "season": SEASON_1617,
                "season_team_name": "深圳马可波罗",
                "wins": 26,
                "losses": 12,
                "rank": 6,
                "source_url": f"{SOURCE_URL_BASE}/standings-1617",
                "regular_raw_sha256": ev_stand,
            },
        ],
    )
    _write_manifest(batch_with)
    out_with = tmp_path / "out_m1_3_with_standings"
    refresh_instance_shards(batch_with, out_with, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    sz_with = _extract_club_html(out_with, "org-cba-shenzhen")
    m_hist = re.search(r"<h2[^>]*>[^<]*球队名称与冠名沿革.*?</h2>(.*?)(?=<h2[^>]*>|\Z)", sz_with, re.S)
    assert m_hist is not None
    hist_block = m_hist.group(1)
    assert "东莞马可波罗" in hist_block and "深圳马可波罗" in hist_block
    assert "#fn-" in hist_block, "Standings-driven team name history must attach CitationRegistry #fn- anchor"


# ---------------------------------------------------------------------------
# AC-265-M1-4: Long-serving note + section #fn- citations + INV-13..15 fail-closed
# ---------------------------------------------------------------------------


def test_ac265_m1_4_section_citations_long_serving_note_and_inv_13_to_15(tmp_path: Path) -> None:
    assert (PRODUCTION_COUNTER_BASELINES.get("enabled_invariants") or 0) >= 15

    seed_dir = _init_seed(tmp_path / "seed_m1_4", observed_until="2026-12-01")
    batch_dir = tmp_path / "batch_m1_4"
    out_dir = tmp_path / "out_m1_4"

    ev_reg = _write_evidence(batch_dir, "synthetic roster registration evidence")
    ev_stat = _write_evidence(batch_dir, "synthetic career stats evidence")
    ev_stand = _write_evidence(batch_dir, "synthetic standings evidence")
    ev_honor = _write_evidence(batch_dir, "synthetic honors evidence")

    p_uid = "PERS-SYN-265-VET"
    _write_json(
        batch_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": p_uid,
                    "canonical_name": "合成老将甲",
                    "entity_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳马可波罗",
                            "season_start": SEASON_2627,
                            "season_end": SEASON_2627,
                            "role": "PLAYER",
                        }
                    ],
                }
            ]
        },
    )
    _write_json(batch_dir / "operational_checkpoint.json", {"release_id": "batch-265-m1-4", "observed_until": "2026-12-03", "target_season": SEASON_2627})
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-03T06:00:00Z"))
    _write_jsonl(
        batch_dir / "club_season_roster_ledger.jsonl",
        [
            {
                "record_key": "reg-m1-4-vet",
                "person_uid": p_uid,
                "canonical_name": "合成老将甲",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": f"{SOURCE_URL_BASE}/m1-4-reg",
                "evidence_sha256": ev_reg,
            }
        ],
    )
    _write_jsonl(
        batch_dir / "foreign_rows.jsonl",
        [
            {
                "record_key": "for-m1-4-sz",
                "organization_id": SZ_ORG,
                "club_official": "深圳马可波罗",
                "season": SEASON_2627,
                "player_zh": "合成外援丁",
                "player_en": "Marcus",
                "jersey_number": "7",
                "position": "前锋",
                "registration_type": "FOREIGN",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": f"{SOURCE_URL_BASE}/m1-4-for",
                "evidence_sha256": ev_reg,
            }
        ],
    )
    _write_json(
        batch_dir / "career_stats.json",
        {
            "season_stats": [
                {
                    "record_id": f"st-m1-4-{i}",
                    "person_uid": p_uid,
                    "player_name": "合成老将甲",
                    "organization_id": SZ_ORG,
                    "club": "深圳马可波罗",
                    "season": ss,
                    "phase": "REGULAR",
                    "games_played": 36,
                    "points_per_game": 14.5,
                    "rebounds_per_game": 5.2,
                    "assists_per_game": 3.1,
                    "source_url": f"{SOURCE_URL_BASE}/m1-4-stat-{i}",
                    "raw_sha256": ev_stat,
                    "rights": {"public_export_allowed": True},
                }
                for i, ss in enumerate(["2021-2022", "2022-2023", "2023-2024", "2024-2025", "2025-2026"], 1)
            ],
            "game_logs": [],
        },
    )
    _write_jsonl(
        batch_dir / "club_season_standings.jsonl",
        [
            {
                "organization_id": SZ_ORG,
                "season": SEASON_2526,
                "season_team_name": "深圳马可波罗",
                "wins": 30,
                "losses": 16,
                "rank": 5,
                "playoff_result": "八强",
                "source_url": f"{SOURCE_URL_BASE}/m1-4-stand",
                "regular_raw_sha256": ev_stand,
            }
        ],
    )
    _write_json(
        batch_dir / "club_honors.json",
        {
            "schema": "cba-kb.club-honors.v1",
            "clubs": {
                SZ_ORG: {
                    "organization_id": SZ_ORG,
                    "championship_count": 0,
                    "major_individual_awards": [
                        {
                            "season": SEASON_2526,
                            "award_name": "最佳防守球员",
                            "player_name": "合成老将甲",
                            "team_name": "深圳马可波罗",
                            "source_url": f"{SOURCE_URL_BASE}/m1-4-honor",
                            "raw_sha256": ev_honor,
                        }
                    ],
                }
            },
        },
    )
    _write_manifest(batch_dir)

    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    report = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert report["passed"] is True
    assert (report["counter_metrics"].get("enabled_invariants") or 0) >= 15
    for inv in ("INV-13", "INV-14", "INV-15"):
        assert inv in report["invariants"] and report["invariants"][inv]["violations"] == 0

    sz_html = _extract_club_html(out_dir, "org-cba-shenzhen")
    for heading_kw in ("最新阵容", "球队名称与冠名沿革", "队史长期效力与代表性在档人物", "历年成绩", "队史荣誉与官方奖项"):
        m_sec = re.search(rf"<h2[^>]*>[^<]*{re.escape(heading_kw)}.*?</h2>(.*?)(?=<h2[^>]*>|\Z)", sz_html, re.S)
        assert m_sec is not None, f"Expected section {heading_kw!r} to render"
        assert 'href="#fn-' in m_sec.group(0), f"Section {heading_kw!r} must attach #fn- citation anchor"
        if heading_kw == "队史长期效力与代表性在档人物":
            assert "常规赛" in m_sec.group(1) and "150" in m_sec.group(1) and "不含季后赛" in m_sec.group(1)

    # Adversarial Fail-Closed tampering checks for INV-13, INV-14, INV-15
    _tamper_seq = 0

    def _tamper_and_expect_fail(tamper_fn: Any, expected_inv: str) -> None:
        nonlocal _tamper_seq
        _tamper_seq += 1
        t_dir = tmp_path / f"tamper_{expected_inv}_{_tamper_seq}"
        shutil.copytree(out_dir, t_dir)
        club_file = t_dir / "public_site" / "clubs" / "org-cba-shenzhen.html"
        club_file.write_text(tamper_fn(club_file.read_text(encoding="utf-8")), encoding="utf-8")
        with pytest.raises(ValueError, match=expected_inv):
            run_semantic_invariants(t_dir, counter_baselines=None, fail_closed=True)

    # 1) INV-13: duplicate foreign player row in HTML
    _tamper_and_expect_fail(
        lambda h: re.sub(r"(<tr>\s*<td>(?:<a[^>]*>)?合成外援丁(?:</a>)?</td>.*?</tr>)", r"\1\n\1", h, count=1, flags=re.S),
        "INV-13",
    )
    # 2) INV-14: Han character in foreign English name column
    _tamper_and_expect_fail(
        lambda h: re.sub(r"(<td>)(?:<a[^>]*>)?Marcus(?:</a>)?(</td>)", r"\1合成外援丁\2", h, count=1),
        "INV-14",
    )
    # 3) INV-14: duplicate deck wording
    _tamper_and_expect_fail(
        lambda h: re.sub(r'<p class="deck">.*?</p>', '<p class="deck">深圳新世纪烈豹篮球俱乐部（现参赛队名：深圳马可波罗，简称深圳马可波罗）</p>', h, count=1, flags=re.S),
        "INV-14",
    )
    # 4) INV-15: strip all #fn- anchors from 历年成绩 section
    _tamper_and_expect_fail(
        lambda h: re.sub(
            r"(<h2[^>]*>[^<]*历年成绩.*?)(?=<h2[^>]*>)",
            lambda m: re.sub(r'<sup[^>]*>.*?</sup>', "", m.group(1), flags=re.S),
            h,
            count=1,
            flags=re.S,
        ),
        "INV-15",
    )


# ---------------------------------------------------------------------------
# AC-265-M2-1: search_evidence (FTS5/BM25 + ClubRegistry synonyms + pre-scoring tier gate)
# ---------------------------------------------------------------------------


def test_ac265_m2_1_search_evidence_synonyms_and_prescoring_tier_gate(tmp_path: Path) -> None:
    tool_names = {t["name"] for t in TIERED_TOOL_DEFINITIONS}
    assert "search_evidence" in tool_names

    seed_dir = _init_seed(tmp_path / "seed_m2_1", observed_until="2026-12-03")
    batch_dir = tmp_path / "batch_m2_1"
    out_dir = tmp_path / "out_m2_1"

    ev_pub1 = _write_evidence(batch_dir, "第一段：赛前备战。\n\n第二段：东莞马可波罗队内合成内线甲在常规赛完成关键封盖。\n\n第三段：赛后采访总结。")
    ev_pub2 = _write_evidence(batch_dir, "第一段：赛季回顾。\n\n第二段：深圳烈豹青年队梯队建设与合成内线甲成长轨迹。")
    ev_media = _write_evidence(batch_dir, "第一段：俱乐部媒体通气会。\n\n第二段：媒体专享暗号X99 涉及深圳马可波罗轮换方案。")
    ev_int = _write_evidence(batch_dir, "第一段：内部球探周报。\n\n第二段：内部球探绝密线索Z88 评估深圳烈豹外援试训。")

    _write_json(batch_dir / "operational_checkpoint.json", {"release_id": "batch-265-m2-1", "observed_until": "2026-12-03", "target_season": SEASON_2627})
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-03T06:00:00Z"))
    _write_json(
        batch_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": "PERS-SYN-265-M21",
                    "canonical_name": "合成内线甲",
                    "entity_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳马可波罗",
                            "season_start": SEASON_2627,
                            "season_end": SEASON_2627,
                            "role": "PLAYER",
                        }
                    ],
                }
            ]
        },
    )
    _write_jsonl(
        batch_dir / "story_records.jsonl",
        [
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_265000000000000000000001",
                "title": "东莞马可波罗经典防守战",
                "occurred_season": SEASON_1415,
                "occurred_date": "2015-01-12",
                "published_at": "2015-01-13",
                "canonical_source": {"source_id": "src-pub-m21-1", "title": "经典防守战报道", "url": f"{SOURCE_URL_BASE}/pub-1", "raw_sha256": ev_pub1},
                "deduped_reprints": [],
                "participants": [{"person_uid": "PERS-SYN-265-M21", "display_name": "合成内线甲", "role": "SUBJECT_INTERVIEWEE", "internal_verbatim_or_note": None, "public_perspective_summary": "关键封盖表现"}],
                "organization_ids": [SZ_ORG],
                "organization_summary": "东莞马可波罗队内合成内线甲贡献关键封盖。",
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
                "quote_anchors": [{"quote_span": "东莞马可波罗队内合成内线甲在常规赛完成关键封盖。", "author_or_outlet": "合成媒体", "canonical_url": f"{SOURCE_URL_BASE}/pub-1", "raw_sha256": ev_pub1}],
            },
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_265000000000000000000002",
                "title": "深圳烈豹梯队采访",
                "occurred_season": SEASON_2627,
                "occurred_date": "2026-11-20",
                "published_at": "2026-11-21",
                "canonical_source": {"source_id": "src-pub-m21-2", "title": "梯队建设专访", "url": f"{SOURCE_URL_BASE}/pub-2", "raw_sha256": ev_pub2},
                "deduped_reprints": [],
                "participants": [{"person_uid": "PERS-SYN-265-M21", "display_name": "合成内线甲", "role": "SUBJECT_INTERVIEWEE", "internal_verbatim_or_note": None, "public_perspective_summary": "梯队成长专访"}],
                "organization_ids": [SZ_ORG],
                "organization_summary": "深圳烈豹青训与合成内线甲专访。",
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
                "quote_anchors": [{"quote_span": "深圳烈豹青年队梯队建设与合成内线甲成长轨迹。", "author_or_outlet": "合成媒体", "canonical_url": f"{SOURCE_URL_BASE}/pub-2", "raw_sha256": ev_pub2}],
            },
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_265000000000000000000003",
                "title": "俱乐部媒体闭门通气会",
                "occurred_season": SEASON_2627,
                "occurred_date": "2026-12-01",
                "published_at": "2026-12-01",
                "canonical_source": {"source_id": "src-media-m21", "title": "媒体通气会纪要", "url": f"{SOURCE_URL_BASE}/media-1", "raw_sha256": ev_media},
                "deduped_reprints": [],
                "participants": [{"person_uid": "PERS-SYN-265-M21", "display_name": "合成内线甲", "role": "SUBJECT_INTERVIEWEE", "internal_verbatim_or_note": None, "public_perspective_summary": "轮换方案说明"}],
                "organization_ids": [SZ_ORG],
                "organization_summary": "媒体专享暗号X99 涉及深圳马可波罗轮换方案。",
                "visibility": "club_media",
                "visibility_policy": {"public_export_allowed": False},
                "quote_anchors": [{"quote_span": "媒体专享暗号X99 涉及深圳马可波罗轮换方案。", "author_or_outlet": "合成媒体", "canonical_url": f"{SOURCE_URL_BASE}/media-1", "raw_sha256": ev_media}],
            },
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_265000000000000000000004",
                "title": "内部球探周报",
                "occurred_season": SEASON_2627,
                "occurred_date": "2026-12-02",
                "published_at": "2026-12-02",
                "canonical_source": {"source_id": "src-int-m21", "title": "内部球探备忘", "url": f"{SOURCE_URL_BASE}/int-1", "raw_sha256": ev_int},
                "deduped_reprints": [],
                "participants": [{"person_uid": "PERS-SYN-265-M21", "display_name": "合成内线甲", "role": "SUBJECT_INTERVIEWEE", "internal_verbatim_or_note": None, "public_perspective_summary": "试训评估记录"}],
                "organization_ids": [SZ_ORG],
                "organization_summary": "内部球探绝密线索Z88 评估深圳烈豹外援试训。",
                "visibility": "internal_full",
                "visibility_policy": {"public_export_allowed": False},
            },
        ],
    )
    _write_manifest(batch_dir)
    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")

    # Synonym expansion: querying "深圳马可波罗" matches "东莞马可波罗" public_safe doc
    res_pub = ds.call_tool("search_evidence", {"query": "深圳马可波罗 合成内线甲", "limit": 1}, auth_context=PUBLIC_AUTH)
    matches = res_pub.get("matches") or res_pub.get("results") or []
    assert len(matches) == 1
    first = matches[0]
    for req_key in ("source_id", "snippet", "epistemic_status", "paragraph_index"):
        assert req_key in first, f"search_evidence result missing {req_key!r}: {first}"
    assert res_pub.get("next_cursor"), "Paginated search with >1 visible docs must return next_cursor"

    # Pre-scoring tier gate: public tier must physically exclude club_media & internal_full
    leak_media = ds.call_tool("search_evidence", {"query": "媒体专享暗号X99"}, auth_context=PUBLIC_AUTH)
    assert len(leak_media.get("matches") or leak_media.get("results") or []) == 0
    assert (leak_media.get("total_matches") or 0) == 0

    leak_int = ds.call_tool("search_evidence", {"query": "内部球探绝密线索Z88"}, auth_context=PUBLIC_AUTH)
    assert len(leak_int.get("matches") or leak_int.get("results") or []) == 0
    assert (leak_int.get("total_matches") or 0) == 0

    # club_media sees club_media doc but NOT internal_full doc
    ok_media = ds.call_tool("search_evidence", {"query": "媒体专享暗号X99"}, auth_context=MEDIA_AUTH)
    assert len(ok_media.get("matches") or ok_media.get("results") or []) >= 1
    still_blocked_int = ds.call_tool("search_evidence", {"query": "内部球探绝密线索Z88"}, auth_context=MEDIA_AUTH)
    assert len(still_blocked_int.get("matches") or still_blocked_int.get("results") or []) == 0

    # owner sees internal_full doc
    ok_owner = ds.call_tool("search_evidence", {"query": "内部球探绝密线索Z88"}, auth_context=OWNER_AUTH)
    assert len(ok_owner.get("matches") or ok_owner.get("results") or []) >= 1


# ---------------------------------------------------------------------------
# AC-265-M2-2: read_evidence (paragraph_index + context_window) & MCP Resources
# ---------------------------------------------------------------------------


def test_ac265_m2_2_read_evidence_and_mcp_resources_protocol(tmp_path: Path) -> None:
    tool_names = {t["name"] for t in TIERED_TOOL_DEFINITIONS}
    assert "read_evidence" in tool_names

    seed_dir = _init_seed(tmp_path / "seed_m2_2", observed_until="2026-12-03")
    batch_dir = tmp_path / "batch_m2_2"
    out_dir = tmp_path / "out_m2_2"

    pub_text = "\n\n".join(
        [
            "第0段：公开赛前开场白。",
            "第1段：第一节双方试探防守强度。",
            "第2段：核心原话引文——深圳队在第三节改打二三联防扭转局势。",
            "第3段：第四节关键回合执行细节。",
            "第4段：赛后新闻发布会结束语。",
        ]
    )
    int_text = "\n\n".join(
        [
            "内部第0段：内部球探纪要。",
            "内部第1段：不公开训练伤病保密评估。",
        ]
    )
    ev_pub = _write_evidence(batch_dir, pub_text)
    ev_int = _write_evidence(batch_dir, int_text)

    _write_json(batch_dir / "operational_checkpoint.json", {"release_id": "batch-265-m2-2", "observed_until": "2026-12-03", "target_season": SEASON_2627})
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-03T06:00:00Z"))
    _write_jsonl(
        batch_dir / "story_records.jsonl",
        [
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_265000000000000000000005",
                "title": "联防战术复盘",
                "occurred_season": SEASON_2627,
                "occurred_date": "2026-12-01",
                "published_at": "2026-12-01",
                "canonical_source": {"source_id": "src-read-pub", "title": "联防复盘原文", "url": f"{SOURCE_URL_BASE}/read-pub", "raw_sha256": ev_pub},
                "deduped_reprints": [],
                "participants": [{"person_uid": "PERS-SYN-265-M22", "display_name": "合成球员丙", "role": "SUBJECT_INTERVIEWEE", "internal_verbatim_or_note": None, "public_perspective_summary": "联防复盘"}],
                "organization_ids": [SZ_ORG],
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_265000000000000000000006",
                "title": "内部保密纪要",
                "occurred_season": SEASON_2627,
                "occurred_date": "2026-12-02",
                "published_at": "2026-12-02",
                "canonical_source": {"source_id": "src-read-int", "title": "内部保密原文", "url": f"{SOURCE_URL_BASE}/read-int", "raw_sha256": ev_int},
                "deduped_reprints": [],
                "participants": [{"person_uid": "PERS-SYN-265-M22", "display_name": "合成球员丙", "role": "SUBJECT_INTERVIEWEE", "internal_verbatim_or_note": None, "public_perspective_summary": "训练评估"}],
                "organization_ids": [SZ_ORG],
                "visibility": "internal_full",
                "visibility_policy": {"public_export_allowed": False},
            },
        ],
    )
    _write_manifest(batch_dir)
    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    read_res = ds.call_tool(
        "read_evidence",
        {"source_id": "src-read-pub", "paragraph_index": 2, "context_window": 1},
        auth_context=PUBLIC_AUTH,
    )
    paras = read_res.get("paragraphs") or []
    joined = "\n".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in paras)
    assert "第1段：" in joined and "第2段：" in joined and "第3段：" in joined
    assert "第0段：" not in joined and "第4段：" not in joined
    assert read_res.get("source_url") == f"{SOURCE_URL_BASE}/read-pub"
    assert read_res.get("epistemic_status")

    # Unauthorized read_evidence must fail closed
    with pytest.raises(Exception):
        ds.call_tool(
            "read_evidence",
            {"source_id": "src-read-int", "paragraph_index": 0, "context_window": 1},
            auth_context=PUBLIC_AUTH,
        )

    # Standard MCP Resources protocol via TieredKnowledgeMCPServer
    server = TieredKnowledgeMCPServer(ds)
    init_resp = server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, auth_context=PUBLIC_AUTH)
    assert init_resp is not None and "resources" in init_resp["result"]["capabilities"]

    list_resp = server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}}, auth_context=PUBLIC_AUTH)
    assert list_resp is not None
    resources = list_resp["result"]["resources"]
    uris = [r["uri"] for r in resources]
    assert any("src-read-pub" in u for u in uris)
    assert not any("src-read-int" in u for u in uris), "Public resources/list must exclude internal_full resources"

    pub_uri = next(u for u in uris if "src-read-pub" in u)
    read_rpc = server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": pub_uri}}, auth_context=PUBLIC_AUTH)
    assert read_rpc is not None and "contents" in read_rpc["result"]
    assert "核心原话引文" in read_rpc["result"]["contents"][0]["text"]

    int_uri = pub_uri.replace("src-read-pub", "src-read-int")
    denied_rpc = server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": int_uri}}, auth_context=PUBLIC_AUTH)
    assert denied_rpc is not None and ("error" in denied_rpc or denied_rpc.get("result", {}).get("isError"))


# ---------------------------------------------------------------------------
# AC-265-M2-3: list_changes four-time separation (new vs historical backfill)
# ---------------------------------------------------------------------------


def test_ac265_m2_3_list_changes_separates_newly_occurred_from_historical_backfill(tmp_path: Path) -> None:
    tool_names = {t["name"] for t in TIERED_TOOL_DEFINITIONS}
    assert "list_changes" in tool_names

    out_dir = tmp_path / "out_m2_3"
    seed_dir = _init_seed(tmp_path / "seed_m2_3", observed_until="2026-12-02")

    # Gen A
    batch_a = tmp_path / "batch_m2_3_a"
    ev_a = _write_evidence(batch_a, "gen a baseline evidence")
    _write_json(batch_a / "operational_checkpoint.json", {"release_id": "gen-a-265", "observed_until": "2026-12-02", "target_season": SEASON_2627})
    _write_json(batch_a / "domain_coverage.json", _domain_coverage_payload("2026-12-02T08:00:00Z"))
    _write_jsonl(
        batch_a / "story_records.jsonl",
        [
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_2650000000000000000000a1",
                "title": "基线赛季故事",
                "occurred_season": SEASON_2627,
                "occurred_date": "2026-12-01",
                "published_at": "2026-12-01",
                "ingested_at": "2026-12-02T08:00:00Z",
                "canonical_source": {"source_id": "src-gen-a", "title": "基线稿件", "url": f"{SOURCE_URL_BASE}/gen-a", "raw_sha256": ev_a},
                "deduped_reprints": [],
                "participants": [{"person_uid": "PERS-SYN-265-M23", "display_name": "合成球员丁", "role": "SUBJECT_INTERVIEWEE", "internal_verbatim_or_note": None, "public_perspective_summary": "基线赛季故事"}],
                "organization_ids": [SZ_ORG],
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
            }
        ],
    )
    _write_manifest(batch_a)
    refresh_instance_shards(batch_a, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds_a = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    gen_a_id = ds_a.call_tool("kb_status", {}, auth_context=PUBLIC_AUTH).get("generation_id")
    assert gen_a_id

    # Gen B: 1 newly occurred (occurred_at=2026-12-03, ingested_at=2026-12-04) + 1 historical backfill (occurred_at=2018-05-10, ingested_at=2026-12-04)
    batch_b = tmp_path / "batch_m2_3_b"
    ev_new = _write_evidence(batch_b, "newly occurred 2026-12-03 event")
    ev_old = _write_evidence(batch_b, "historical 2018-05-10 interview backfill")
    _write_json(batch_b / "operational_checkpoint.json", {"release_id": "gen-b-265", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(batch_b / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_jsonl(
        batch_b / "story_records.jsonl",
        [
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_2650000000000000000000a1",
                "title": "基线赛季故事",
                "occurred_season": SEASON_2627,
                "occurred_date": "2026-12-01",
                "published_at": "2026-12-01",
                "ingested_at": "2026-12-02T08:00:00Z",
                "canonical_source": {"source_id": "src-gen-a", "title": "基线稿件", "url": f"{SOURCE_URL_BASE}/gen-a", "raw_sha256": ev_a},
                "deduped_reprints": [],
                "participants": [{"person_uid": "PERS-SYN-265-M23", "display_name": "合成球员丁", "role": "SUBJECT_INTERVIEWEE", "internal_verbatim_or_note": None, "public_perspective_summary": "基线赛季故事"}],
                "organization_ids": [SZ_ORG],
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_2650000000000000000000b1",
                "title": "2026-12-03 近期新发生注册公告",
                "occurred_season": SEASON_2627,
                "occurred_at": "2026-12-03",
                "occurred_date": "2026-12-03",
                "published_at": "2026-12-03",
                "ingested_at": "2026-12-04T08:00:00Z",
                "canonical_source": {"source_id": "src-gen-b-new", "title": "近期新注册公告", "url": f"{SOURCE_URL_BASE}/gen-b-new", "raw_sha256": ev_new},
                "deduped_reprints": [],
                "participants": [{"person_uid": "PERS-SYN-265-M23", "display_name": "合成球员丁", "role": "SUBJECT_INTERVIEWEE", "internal_verbatim_or_note": None, "public_perspective_summary": "近期注册公告"}],
                "organization_ids": [SZ_ORG],
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_2650000000000000000000b2",
                "title": "2018-05-10 历史专访补档",
                "occurred_season": SEASON_1718,
                "occurred_at": "2018-05-10",
                "occurred_date": "2018-05-10",
                "published_at": "2018-05-10",
                "ingested_at": "2026-12-04T08:00:00Z",
                "canonical_source": {"source_id": "src-gen-b-old", "title": "2018历史旧专访", "url": f"{SOURCE_URL_BASE}/gen-b-old", "raw_sha256": ev_old},
                "deduped_reprints": [],
                "participants": [{"person_uid": "PERS-SYN-265-M23", "display_name": "合成球员丁", "role": "SUBJECT_INTERVIEWEE", "internal_verbatim_or_note": None, "public_perspective_summary": "2018历史专访"}],
                "organization_ids": [SZ_ORG],
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
            },
        ],
    )
    _write_manifest(batch_b)
    refresh_instance_shards(batch_b, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds_b = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    changes = ds_b.call_tool("list_changes", {"since_generation_id": gen_a_id}, auth_context=PUBLIC_AUTH)
    newly = changes.get("newly_occurred_changes") or []
    backfills = changes.get("historical_backfills_and_corrections") or []

    newly_blob = json.dumps(newly, ensure_ascii=False)
    backfill_blob = json.dumps(backfills, ensure_ascii=False)
    assert "story_2650000000000000000000b1" in newly_blob or "2026-12-03" in newly_blob
    assert "story_2650000000000000000000b2" not in newly_blob, "2018 historical backfill must NEVER enter newly_occurred_changes"
    assert "story_2650000000000000000000b2" in backfill_blob or "2018-05-10" in backfill_blob
    assert any(str(item.get("change_kind") or item.get("classification") or "") == "HISTORICAL_BACKFILL" for item in backfills)


# ---------------------------------------------------------------------------
# AC-265-M2-4: Unified envelope & expected_generation_id pinning
# ---------------------------------------------------------------------------


def test_ac265_m2_4_unified_envelope_and_generation_pinning(tmp_path: Path) -> None:
    out_dir = tmp_path / "out_m2_4"
    seed_dir = _init_seed(tmp_path / "seed_m2_4", observed_until="2026-12-03")
    batch_a = tmp_path / "batch_m2_4_a"
    ev_a = _write_evidence(batch_a, "gen a stat evidence")
    _write_json(batch_a / "operational_checkpoint.json", {"release_id": "gen-a-m2-4", "observed_until": "2026-12-03", "target_season": SEASON_2627})
    _write_json(batch_a / "domain_coverage.json", _domain_coverage_payload("2026-12-03T08:00:00Z"))
    _write_json(
        batch_a / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": "PERS-SYN-265-M24",
                    "canonical_name": "合成锁定球员",
                    "entity_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                }
            ]
        },
    )
    _write_json(
        batch_a / "career_stats.json",
        {
            "season_stats": [
                {
                    "record_id": "stat-m24-1",
                    "person_uid": "PERS-SYN-265-M24",
                    "player_name": "合成锁定球员",
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "match_type": "常规赛",
                    "games_played": 12,
                    "points": 18.0,
                    "source_url": f"{SOURCE_URL_BASE}/m24-stat",
                    "raw_sha256": ev_a,
                    "rights": {"public_export_allowed": True},
                }
            ],
            "game_logs": [],
        },
    )
    _write_manifest(batch_a)
    refresh_instance_shards(batch_a, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds_a = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    status_res = ds_a.call_tool("kb_status", {}, auth_context=PUBLIC_AUTH)
    for env_key in ("generation_id", "observed_until", "coverage_status", "next_read_hints"):
        assert env_key in status_res, f"Unified envelope key {env_key!r} missing from kb_status"
    gen_a_id = status_res["generation_id"]

    pinned_ok = ds_a.call_tool(
        "get_person_dossier",
        {"person_uid": "PERS-SYN-265-M24", "expected_generation_id": gen_a_id},
        auth_context=PUBLIC_AUTH,
    )
    assert pinned_ok.get("generation_id") == gen_a_id
    for env_key in ("generation_id", "observed_until", "coverage_status", "next_read_hints"):
        assert env_key in pinned_ok

    # Advance generation with public_rights_revocations.jsonl -> public_rights_generation increments
    batch_b = tmp_path / "batch_m2_4_b"
    shutil.copytree(batch_a, batch_b)
    ev_rev = _write_evidence(batch_b, "synthetic revocation for m2_4")
    _write_json(batch_b / "operational_checkpoint.json", {"release_id": "gen-b-m2-4", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(batch_b / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_jsonl(
        batch_b / "public_rights_revocations.jsonl",
        [
            {
                "schema": "cba-kb.public-rights-revocation.v1",
                "operation_id": "revoke-265-m24-01",
                "domain": "season_stats",
                "record_id": "stat-m24-1",
                "organization_id": SZ_ORG,
                "channels": ["public_site", "mcp_public"],
                "operated_at": "2026-12-04T08:00:00Z",
                "source_url": f"{SOURCE_URL_BASE}/m24-revoke",
                "raw_sha256": ev_rev,
            }
        ],
    )
    _write_manifest(batch_b)
    refresh_instance_shards(batch_b, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds_b = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    server_b = TieredKnowledgeMCPServer(ds_b)
    rpc_res = server_b.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {
                "name": "get_person_dossier",
                "arguments": {"person_uid": "PERS-SYN-265-M24", "expected_generation_id": gen_a_id},
            },
        },
        auth_context=PUBLIC_AUTH,
    )
    assert rpc_res is not None
    rpc_text = json.dumps(rpc_res, ensure_ascii=False)
    assert "GENERATION_REVOKED_RESTART_REQUIRED" in rpc_text
