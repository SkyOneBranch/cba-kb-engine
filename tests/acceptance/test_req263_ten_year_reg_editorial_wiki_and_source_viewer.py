"""REQ-263 (v2.6.3 Phase 1.2) Stage A frozen T1 acceptance tests (100% synthetic/desensitized).

Falsifies v2.6.2 (600a093742e105742b675dbdf34252a1039e3d9c) across all 6 AC groups:
- AC-263-A1: Window-period non-integer contract whitelist + 3-class OCR column-shift lossless
  normalizer & full compatibility with test_req261 (audit-drawer + FORMAT_ANOMALY_PENDING_CHECK).
- AC-263-A2: 3-tier deterministic cross-season registration anchoring + role_tenures backfill +
  MCP registration_history + personal registration history table + same-name/island circuit breaker.
- AC-263-B1: Club Wiki 2.0 (5-slot Infobox, 球队名称与冠名沿革 dual tables, physical+contract merged
  active roster, objective 队史长期效力与代表性在档人物, remove 上一季成员/当季在册成员索引,
  optional club_season_standings.jsonl slot).
- AC-263-B2: Swiss Editorial Magazine CSS/HTML (.masthead, .signal-row, .filters season pills,
  .sources-grid, prefers-color-scheme: dark), zero external font CDNs, and preserved legacy selectors.
- AC-263-B3: Same-source (title, published_date) footnote deduplication + sources/<slug>.html local
  provenance viewer & PDF #page=N dual-mode (local_archive_viewer=True vs False).
- AC-263-C1_C2_C3: INV-11 unregistered player historical-tense lead guard, arbitrary shard dir
  attestation key discovery (v260_shards), and INV-12 person<->club registration count identity lock.
"""
from __future__ import annotations

import csv
import hashlib
import html as html_lib
import io
import json
import re
import shutil
import tarfile
from pathlib import Path

import pytest

from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_tools import KnowledgeDataset
from cba_kb.semantic_invariants import run_semantic_invariants

SZ_ORG = "ORG-CBA-SHENZHEN"
BJ_ORG = "ORG-CBA-BEIJING"
GS_ORG = "ORG-CBA-GUANGSHA"
QD_ORG = "ORG-CBA-QINGDAO"
GD_ORG = "ORG-CBA-GUANGDONG"

SEASON_1718 = "2017-2018"
SEASON_1819 = "2018-2019"
SEASON_1920 = "2019-2020"
SEASON_2021 = "2020-2021"
SEASON_2122 = "2021-2022"
SEASON_2223 = "2022-2023"
SEASON_2324 = "2023-2024"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

SOURCE_URL_A = "https://records.req263.test/official/source-a"
SOURCE_URL_B = "https://records.req263.test/official/source-b"
PUBLIC_AUTH = AuthContext("public", "test-req263", "test:public", True)

DOMESTIC_CSV_COLUMNS = [
    "record_key",
    "season",
    "club_id",
    "club_official",
    "sequence",
    "player",
    "registration_stage",
    "registration_method",
    "contract_category",
    "contract_term_official",
    "former_club",
    "notice_deadline",
    "registration_status",
    "remarks",
    "source_file_id",
    "source_url",
    "source_page",
    "source_type",
    "extraction_method",
    "verification_level",
    "observed_until",
    "coverage_status",
]


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in fieldnames})
    path.write_text(buf.getvalue(), encoding="utf-8-sig")


def _write_evidence(root: Path, text: str) -> str:
    blob = text.encode("utf-8")
    digest = hashlib.sha256(blob).hexdigest()
    ev = root / "evidence" / f"{digest}.txt"
    ev.parent.mkdir(parents=True, exist_ok=True)
    ev.write_bytes(blob)
    return digest


def _write_manifest(batch: Path) -> None:
    files_sha = {
        p.relative_to(batch).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(batch.rglob("*"))
        if p.is_file() and p.name != "manifest.json"
    }
    _write_json(
        batch / "manifest.json",
        {
            "contract_version": "0.2.0",
            "batch_id": batch.name,
            "files_sha256": files_sha,
        },
    )


def _read_artifact_json(out_dir: Path, filename: str) -> dict | None:
    direct = out_dir / filename
    if direct.is_file():
        return json.loads(direct.read_text(encoding="utf-8"))
    core_tar = out_dir / "shards" / "shared_core.tar.gz"
    if core_tar.is_file():
        with tarfile.open(core_tar, "r:gz") as tf:
            try:
                member = tf.extractfile(filename)
            except KeyError:
                return None
            if member is not None:
                return json.loads(member.read().decode("utf-8"))
    return None


def _default_orgs() -> list[dict]:
    return [
        {
            "organization_id": SZ_ORG,
            "canonical_name": "深圳马可波罗",
            "short_name": "深圳",
            "aliases": ["深圳新世纪", "深圳烈豹", "东莞马可波罗", "东莞新世纪"],
            "cba_team_id": "29131",
            "seasons": [
                SEASON_1718, SEASON_1819, SEASON_1920, SEASON_2021,
                SEASON_2122, SEASON_2223, SEASON_2324, SEASON_2526, SEASON_2627,
            ],
        },
        {
            "organization_id": BJ_ORG,
            "canonical_name": "北京北汽",
            "short_name": "北京首钢",
            "aliases": ["北京首钢", "首钢"],
            "cba_team_id": "29121",
            "seasons": [SEASON_1819, SEASON_1920, SEASON_2021, SEASON_2122, SEASON_2223, SEASON_2526, SEASON_2627],
        },
        {
            "organization_id": GS_ORG,
            "canonical_name": "浙江广厦",
            "short_name": "广厦",
            "aliases": ["浙江方兴渡", "浙江东阳光药"],
            "cba_team_id": "29140",
            "seasons": [SEASON_2324, SEASON_2526, SEASON_2627],
        },
        {
            "organization_id": QD_ORG,
            "canonical_name": "青岛国信海天",
            "short_name": "青岛",
            "aliases": ["青岛国信制药", "青岛双星"],
            "cba_team_id": "29135",
            "seasons": [SEASON_1718, SEASON_2324, SEASON_2526, SEASON_2627],
        },
        {
            "organization_id": GD_ORG,
            "canonical_name": "广东东阳光",
            "short_name": "广东",
            "aliases": ["广东宏远", "广东华南虎"],
            "cba_team_id": "29124",
            "seasons": [SEASON_1718, SEASON_2324, SEASON_2526, SEASON_2627],
        },
    ]


def _init_seed(root: Path, release_id: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {"release_id": release_id, "observed_until": "2026-12-03", "schema_version": "2.6.3"},
    )
    _write_json(root / "organization_profiles.json", {"organizations": _default_orgs()})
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
    _write_json(root / "youth_national_tenures.json", {"records": []})
    _write_json(root / "coach_role_facets.json", {"facets": []})
    _write_json(root / "coverage_ledger.json", {"records": []})
    return root


def _extract_td_texts(html_text: str) -> list[str]:
    return [
        html_lib.unescape(re.sub(r"<[^>]+>", "", td)).strip()
        for td in re.findall(r"<td[^>]*>(.*?)</td>", html_text, flags=re.S | re.I)
    ]


# ---------------------------------------------------------------------------
# AC-263-A1: Window-period contract whitelist + 3-class OCR shift normalizer
# ---------------------------------------------------------------------------


def test_ac263_a1_csv_window_terms_ocr_shift_normalizer_and_req261_compat(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_a1", "seed-req263-a1")
    batch_dir = tmp_path / "batch_a1"
    out_dir = tmp_path / "out_a1"
    _write_evidence(batch_dir, "synthetic a1 csv shift batch")

    csv_rows = [
        {
            "record_key": "a1-bleed-window-1",
            "season": SEASON_2324,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "sequence": "1",
            "player": "测试窗口球员甲",
            "registration_stage": "窗口期认领",
            "registration_method": "认领",
            "contract_category": "C类",
            "contract_term_official": "1年6个月+1年（俱乐部选项）浙江广厦",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
            "source_page": "3",
        },
        {
            "record_key": "a1-window-dec-2",
            "season": SEASON_2324,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "sequence": "2",
            "player": "测试窗口球员乙",
            "registration_stage": "窗口期认领",
            "registration_method": "认领",
            "contract_category": "C类",
            "contract_term_official": "1年6.4个月",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
            "source_page": "4",
        },
        {
            "record_key": "a1-window-opt-3",
            "season": SEASON_2324,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "sequence": "3",
            "player": "测试窗口球员丙",
            "registration_stage": "窗口期认领",
            "registration_method": "认领",
            "contract_category": "C类",
            "contract_term_official": "7.9个月+1年（俱乐部选项）",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
            "source_page": "5",
        },
        {
            "record_key": "a1-m1m2-4",
            "season": SEASON_2526,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "sequence": "4",
            "player": "测试新政球员丁",
            "registration_stage": "常规注册",
            "registration_method": "续约",
            "contract_category": "B类",
            "contract_term_official": "2027年7月31日（M1+M2类型）",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
            "source_page": "6",
        },
        {
            "record_key": "a1-old-contract-5",
            "season": SEASON_2021,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "sequence": "5",
            "player": "测试过渡球员戊",
            "registration_stage": "常规注册",
            "registration_method": "延续",
            "contract_category": "老合同",
            "contract_term_official": "老合同",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
            "source_page": "7",
        },
        {
            "record_key": "a1-whole-club-shift-6",
            "season": SEASON_2324,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "sequence": "6",
            "player": "测试整格错位己",
            "registration_stage": "窗口期认领",
            "registration_method": "认领",
            "contract_category": "C类",
            "contract_term_official": "青岛国信海天",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
            "source_page": "8",
        },
        {
            "record_key": "a1-left-shift-7",
            "season": SEASON_2223,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "sequence": "7",
            "player": "测试左移球员庚",
            "registration_stage": "常规注册",
            "registration_method": "自行培养",
            "contract_category": "",
            "contract_term_official": "A2",
            "former_club": "2年",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
            "source_page": "9",
        },
    ]
    _write_csv(seed_dir / "historical_domestic_registrations.csv", DOMESTIC_CSV_COLUMNS, csv_rows)
    _write_jsonl(batch_dir / "registration_roster.jsonl", [])
    _write_manifest(batch_dir)

    refresh_instance_shards(seed_dir, out_dir, history_dirs=[batch_dir], reject_synthetic_stubs=False)

    sz_html = (out_dir / "public_site" / "clubs" / "org-cba-shenzhen.html").read_text(encoding="utf-8")
    td_texts = _extract_td_texts(sz_html)
    joined_tds = "\n".join(td_texts)

    # Restored clean contract terms & former_club values must appear in table cells
    for expected_term in (
        "1年6个月+1年（俱乐部选项）",
        "1年6.4个月",
        "7.9个月+1年（俱乐部选项）",
        "2027年7月31日（M1+M2类型）",
        "老合同",
    ):
        assert expected_term in joined_tds, f"Missing restored term {expected_term!r} in club table cells"

    # Restored former clubs must appear as hyperlinks in the table
    assert re.search(r"<a\b[^>]*href=[^>]*>浙江广厦</a>", sz_html), "Restored former_club 浙江广厦 must be hyperlinked"
    assert re.search(r"<a\b[^>]*href=[^>]*>青岛国信海天</a>", sz_html), "Restored former_club 青岛国信海天 must be hyperlinked"

    # Table cells themselves must NOT show the ugly error token
    assert not any("原表格式异常待核" in td for td in td_texts), (
        "Table <td> cells must show clean restored values, not '原表格式异常待核'"
    )

    # Audit drawer & structured JSON must still retain the trace for test_req261 compatibility
    drawer_match = re.search(r'<details[^>]*class="[^"]*audit-drawer[^"]*"[^>]*>(.*?)</details>', sz_html, flags=re.S)
    assert drawer_match and "原表格式异常待核" in drawer_match.group(1), (
        "Audit drawer must retain '原表格式异常待核' normalization trace"
    )
    ppv = _read_artifact_json(out_dir, "published_projection_view.json")
    facts = _read_artifact_json(out_dir, "canonical_facts.json")
    assert "FORMAT_ANOMALY_PENDING_CHECK" in json.dumps({"ppv": ppv, "facts": facts}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# AC-263-A2: 3-tier deterministic cross-season registration anchoring
# ---------------------------------------------------------------------------


def test_ac263_a2_three_tier_ten_year_registration_anchoring_and_dossier(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_a2", "seed-req263-a2")
    batch_dir = tmp_path / "batch_a2"
    out_dir = tmp_path / "out_a2"
    ev = _write_evidence(batch_dir, "synthetic a2 ten-year anchoring evidence")

    star_uid = "PERS-SYNTH-263-STAR"
    _write_json(
        seed_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": star_uid,
                    "canonical_name": "测试跨队球员甲",
                    "entity_role": "PLAYER",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [],
                }
            ]
        },
    )
    _write_json(
        seed_dir / "person_bio_profiles.json",
        {
            "profiles": [
                {
                    "person_uid": star_uid,
                    "canonical_name": "测试跨队球员甲",
                    "current_club": "深圳马可波罗",
                    "position": "中锋",
                    "nationality": "中国",
                }
            ]
        },
    )
    _write_json(
        seed_dir / "career_stats.json",
        {
            "season_stats": [
                {
                    "person_uid": star_uid,
                    "player_name": "测试跨队球员甲",
                    "organization_id": SZ_ORG,
                    "club": "深圳马可波罗",
                    "season": SEASON_1819,
                    "phase": "REGULAR",
                    "games_played": 32,
                    "points_per_game": 11.2,
                },
                {
                    "person_uid": star_uid,
                    "player_name": "测试跨队球员甲",
                    "organization_id": BJ_ORG,
                    "club": "北京首钢",
                    "season": SEASON_2021,
                    "phase": "REGULAR",
                    "games_played": 28,
                    "points_per_game": 8.5,
                },
                {
                    "person_uid": star_uid,
                    "player_name": "测试跨队球员甲",
                    "organization_id": SZ_ORG,
                    "club": "深圳马可波罗",
                    "season": SEASON_2324,
                    "phase": "REGULAR",
                    "games_played": 36,
                    "points_per_game": 9.4,
                },
            ],
            "game_logs": [],
        },
    )

    hist_rows = [
        # Tier 1: corroborated by 2018-2019 SZ stats
        {
            "record_key": "a2-star-1819",
            "season": SEASON_1819,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "player": "测试跨队球员甲",
            "registration_method": "延续",
            "contract_category": "常规",
            "contract_term_official": "2年",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
        },
        # Tier 2: 0-game injury continuation at SZ in 2019-2020
        {
            "record_key": "a2-star-1920",
            "season": SEASON_1920,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "player": "测试跨队球员甲",
            "registration_method": "延续",
            "contract_category": "常规",
            "contract_term_official": "1年",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
        },
        # Tier 1: corroborated by 2020-2021 BJ stats (with former_club=深圳新世纪)
        {
            "record_key": "a2-star-2021",
            "season": SEASON_2021,
            "club_id": "beijing_shougang",
            "club_official": "北京首钢",
            "player": "测试跨队球员甲",
            "registration_method": "转会",
            "contract_category": "C类",
            "contract_term_official": "3年",
            "former_club": "深圳新世纪",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
        },
        # Tier 2: continuation at BJ in 2021-2022
        {
            "record_key": "a2-star-2122",
            "season": SEASON_2122,
            "club_id": "beijing_shougang",
            "club_official": "北京首钢",
            "player": "测试跨队球员甲",
            "registration_method": "延续",
            "contract_category": "C类",
            "contract_term_official": "2年",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
        },
        # Tier 2: transfer back to SZ in 2022-2023 with former_club=北京首钢
        {
            "record_key": "a2-star-2223",
            "season": SEASON_2223,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "player": "测试跨队球员甲",
            "registration_method": "转会",
            "contract_category": "C类",
            "contract_term_official": "2年",
            "former_club": "北京首钢",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
        },
        # Tier 1: corroborated by 2023-2024 SZ stats
        {
            "record_key": "a2-star-2324",
            "season": SEASON_2324,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "player": "测试跨队球员甲",
            "registration_method": "延续",
            "contract_category": "C类",
            "contract_term_official": "1年",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
        },
        # Negative control 1: Same-season same-name collision across two clubs
        {
            "record_key": "a2-dup-1920-sz",
            "season": SEASON_1920,
            "club_id": "shenzhen_xinshiji",
            "club_official": "深圳新世纪",
            "player": "测试重名球员乙",
            "registration_method": "延续",
            "contract_category": "常规",
            "contract_term_official": "1年",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
        },
        {
            "record_key": "a2-dup-1920-gd",
            "season": SEASON_1920,
            "club_id": "guangdong_hongyuan",
            "club_official": "广东宏远",
            "player": "测试重名球员乙",
            "registration_method": "延续",
            "contract_category": "常规",
            "contract_term_official": "1年",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
        },
        # Negative control 2: Isolated uncorroborated early row
        {
            "record_key": "a2-island-1718",
            "season": SEASON_1718,
            "club_id": "qingdao_guoxin",
            "club_official": "青岛国信海天",
            "player": "测试孤岛同名丙",
            "registration_method": "延续",
            "contract_category": "常规",
            "contract_term_official": "1年",
            "former_club": "",
            "registration_status": "注册完成",
            "source_url": SOURCE_URL_A,
        },
    ]
    _write_csv(seed_dir / "historical_domestic_registrations.csv", DOMESTIC_CSV_COLUMNS, hist_rows)
    _write_jsonl(
        batch_dir / "club_season_roster_ledger.jsonl",
        [
            {
                "person_uid": star_uid,
                "canonical_name": "测试跨队球员甲",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "contract_term_official": "2年",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": SOURCE_URL_B,
                "evidence_sha256": ev,
            }
        ],
    )
    _write_manifest(batch_dir)

    refresh_instance_shards(seed_dir, out_dir, history_dirs=[batch_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    dossier = ds.tool_get_person_dossier({"person_uid": star_uid}, PUBLIC_AUTH)

    # 1. MCP registration_history must exist, be descending by season, and include pre-2025 seasons
    reg_hist = dossier.get("registration_history")
    assert isinstance(reg_hist, list) and len(reg_hist) >= 7, (
        f"Expected >= 7 seasons in registration_history, got {reg_hist!r}"
    )
    seasons_returned = [str(item.get("season") or "") for item in reg_hist]
    assert seasons_returned == sorted(seasons_returned, reverse=True), "registration_history must be sorted descending"
    for expected_s in (SEASON_2627, SEASON_2324, SEASON_2223, SEASON_2122, SEASON_2021, SEASON_1920, SEASON_1819):
        assert expected_s in seasons_returned, f"Missing anchored season {expected_s} in registration_history"

    # 2. role_tenures must backfill the intermediate BJ_ORG transfer stint
    tenures = (dossier.get("summary") or {}).get("role_tenures") or dossier.get("role_tenures") or []
    assert any(t.get("organization_id") == BJ_ORG for t in tenures), (
        f"Expected {BJ_ORG} tenure backfilled in role_tenures, got {tenures!r}"
    )

    # 3. Person HTML must render the full registration history table with hyperlinked clubs
    person_html = (out_dir / "public_site" / "persons" / f"{star_uid.lower()}.html").read_text(encoding="utf-8")
    assert "CBA 历年注册与合同记录" in person_html
    assert "2018-2019" in person_html and "2020-2021" in person_html

    # 4. Same-name collision & isolated island rows must stay UNDECIDED (person_uid=None)
    ppv = _read_artifact_json(out_dir, "published_projection_view.json") or {}
    ppv_names = {p.get("canonical_name") for p in ppv.get("persons", [])}
    assert "测试重名球员乙" not in ppv_names
    assert "测试孤岛同名丙" not in ppv_names


# ---------------------------------------------------------------------------
# AC-263-B1: Club Wiki 2.0 Infobox, name_history, merged roster, notables & standings
# ---------------------------------------------------------------------------


def test_ac263_b1_club_wiki_2_infobox_name_history_merged_roster_notables_and_standings(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_b1", "seed-req263-b1")
    batch_dir = tmp_path / "batch_b1"
    out_no_standings = tmp_path / "out_b1_no_standings"
    out_with_standings = tmp_path / "out_b1_with_standings"
    ev = _write_evidence(batch_dir, "synthetic b1 club wiki 2.0 evidence")

    vet_uid = "PERS-SYNTH-263-VET"
    _write_json(
        seed_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": vet_uid,
                    "canonical_name": "测试队史老将甲",
                    "entity_role": "PLAYER",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [],
                }
            ]
        },
    )
    _write_json(
        seed_dir / "person_bio_profiles.json",
        {
            "profiles": [
                {
                    "person_uid": vet_uid,
                    "canonical_name": "测试队史老将甲",
                    "current_club": "深圳马可波罗",
                    "jersey_number": "11",
                    "position": "中锋",
                    "height_cm": 218,
                    "weight_kg": 115,
                    "birth_year": 1994,
                    "nationality": "中国",
                }
            ]
        },
    )
    _write_json(
        seed_dir / "career_stats.json",
        {
            "season_stats": [
                {
                    "person_uid": vet_uid,
                    "player_name": "测试队史老将甲",
                    "organization_id": SZ_ORG,
                    "club": "深圳马可波罗",
                    "season": f"{y}-{y+1}",
                    "phase": "REGULAR",
                    "games_played": 36,
                    "points_per_game": 12.0,
                }
                for y in range(2016, 2022)
            ],
            "game_logs": [],
        },
    )
    _write_jsonl(
        batch_dir / "club_season_roster_ledger.jsonl",
        [
            {
                "person_uid": vet_uid,
                "canonical_name": "测试队史老将甲",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "contract_term_official": "2年",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": SOURCE_URL_A,
                "evidence_sha256": ev,
            }
        ],
    )
    _write_manifest(batch_dir)

    refresh_instance_shards(seed_dir, out_no_standings, history_dirs=[batch_dir], reject_synthetic_stubs=False)
    sz_no = (out_no_standings / "public_site" / "clubs" / "org-cba-shenzhen.html").read_text(encoding="utf-8")

    assert 'class="deck"' in sz_no or "deck" in sz_no
    assert "法定俱乐部全称" in sz_no
    assert "当前参赛队名" in sz_no
    assert "球队名称与冠名沿革" in sz_no
    assert "队史长期效力与代表性在档人物" in sz_no
    assert "外部链接" in sz_no
    # Merged physical + contract active roster columns
    assert "身高" in sz_no and ("球衣" in sz_no or "号码" in sz_no)
    # Redundant bottom sections must be physically removed
    assert "<h2>上一季成员</h2>" not in sz_no
    assert "<h2>当季在册成员索引</h2>" not in sz_no
    # Without optional club_season_standings.jsonl, no empty standings heading
    assert "历年成绩" not in sz_no

    # Now add optional club_season_standings.jsonl
    _write_jsonl(
        batch_dir / "club_season_standings.jsonl",
        [
            {
                "organization_id": SZ_ORG,
                "season": SEASON_2526,
                "wins": 31,
                "losses": 15,
                "rank": 5,
                "playoff_result": "八强",
                "source_url": SOURCE_URL_B,
            }
        ],
    )
    _write_manifest(batch_dir)
    refresh_instance_shards(seed_dir, out_with_standings, history_dirs=[batch_dir], reject_synthetic_stubs=False)
    sz_with = (out_with_standings / "public_site" / "clubs" / "org-cba-shenzhen.html").read_text(encoding="utf-8")
    assert "历年成绩" in sz_with and "八强" in sz_with


# ---------------------------------------------------------------------------
# AC-263-B2: Editorial Magazine CSS/HTML, season pills & zero external fonts
# ---------------------------------------------------------------------------


def test_ac263_b2_editorial_magazine_css_html_filters_and_zero_external_fonts(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_b2", "seed-req263-b2")
    batch_dir = tmp_path / "batch_b2"
    out_dir = tmp_path / "out_b2"
    ev = _write_evidence(batch_dir, "synthetic b2 editorial magazine evidence")
    p_uid = "PERS-SYNTH-263-B2"
    _write_json(
        seed_dir / "person_registry.json",
        {"persons": [{"person_uid": p_uid, "canonical_name": "测试排版球员", "entity_role": "PLAYER", "roles": ["PLAYER"], "current_club": "深圳马可波罗"}]},
    )
    _write_jsonl(
        batch_dir / "club_season_roster_ledger.jsonl",
        [
            {
                "person_uid": p_uid,
                "canonical_name": "测试排版球员",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": SOURCE_URL_A,
                "evidence_sha256": ev,
            }
        ],
    )
    _write_manifest(batch_dir)

    refresh_instance_shards(seed_dir, out_dir, history_dirs=[batch_dir], reject_synthetic_stubs=False)

    site_dir = out_dir / "public_site"
    css_text = (site_dir / "assets" / "style.css").read_text(encoding="utf-8")
    index_html = (site_dir / "index.html").read_text(encoding="utf-8")
    club_html = (site_dir / "clubs" / "org-cba-shenzhen.html").read_text(encoding="utf-8")
    person_html = (site_dir / "persons" / f"{p_uid.lower()}.html").read_text(encoding="utf-8")

    for token in ("prefers-color-scheme: dark", ".masthead", ".signal-row", ".filters", ".sources-grid"):
        assert token in css_text, f"Missing editorial CSS token {token!r} in assets/style.css"

    for blob in (css_text, index_html, club_html, person_html):
        assert "fonts.googleapis.com" not in blob
        assert "fonts.gstatic.com" not in blob

    assert "masthead" in club_html and "signal-row" in club_html
    assert "filters" in index_html or "filters" in club_html
    assert "sources-grid" in club_html or "sources-grid" in person_html

    # Legacy semantic selectors must remain intact
    for selector_cls in ("card-body", "wiki-infobox", "footnotes", "fn-ref"):
        assert selector_cls in club_html or selector_cls in person_html


# ---------------------------------------------------------------------------
# AC-263-B3: Footnote deduplication + local source viewer & PDF #page=N dual-mode
# ---------------------------------------------------------------------------


def test_ac263_b3_footnote_dedup_and_local_source_viewer_dual_mode(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_b3", "seed-req263-b3")
    batch_dir = tmp_path / "batch_b3"
    out_local = tmp_path / "out_b3_local"
    out_public = tmp_path / "out_b3_public"

    # Write synthetic PDF evidence and long-form article evidence
    pdf_bytes = b"%PDF-1.4\n% synthetic req263 pdf fixture\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n"
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
    (batch_dir / "evidence").mkdir(parents=True, exist_ok=True)
    (batch_dir / "evidence" / f"{pdf_sha}.pdf").write_bytes(pdf_bytes)

    article_text = "SYNTHETIC_COPYRIGHTED_LONGFORM_BODY_TOKEN_REQ263: 这是合成的第三方长文报道正文内容。"
    art_sha = _write_evidence(batch_dir, article_text)

    p_uid = "PERS-SYNTH-263-B3"
    _write_json(
        seed_dir / "person_registry.json",
        {"persons": [{"person_uid": p_uid, "canonical_name": "测试溯源球员", "entity_role": "PLAYER", "roles": ["PLAYER"], "current_club": "深圳马可波罗"}]},
    )
    _write_json(
        seed_dir / "person_bio_profiles.json",
        {
            "profiles": [
                {
                    "person_uid": p_uid,
                    "canonical_name": "测试溯源球员",
                    "current_club": "深圳马可波罗",
                    "position": "后卫",
                    "nationality": "中国",
                    "evidence_refs": [
                        {
                            "title": "合成官方注册公示",
                            "published_date": "2026-10-01",
                            "source_url": "",
                            "source_kind": "OFFICIAL_ROSTER",
                        },
                        {
                            "title": "合成官方注册公示",
                            "published_date": "2026-10-01",
                            "source_url": SOURCE_URL_A,
                            "source_kind": "OFFICIAL_ROSTER",
                            "evidence_sha256": pdf_sha,
                            "source_page": 3,
                        },
                        {
                            "title": "合成媒体深度专访",
                            "published_date": "2026-10-05",
                            "source_url": SOURCE_URL_B,
                            "source_kind": "MEDIA_ARTICLE",
                            "evidence_sha256": art_sha,
                        },
                    ],
                }
            ]
        },
    )
    _write_jsonl(
        batch_dir / "club_season_roster_ledger.jsonl",
        [
            {
                "person_uid": p_uid,
                "canonical_name": "测试溯源球员",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": SOURCE_URL_A,
                "evidence_sha256": pdf_sha,
                "source_page": 3,
            }
        ],
    )
    _write_manifest(batch_dir)

    # Mode 1: local_archive_viewer=True (default for Mac local)
    refresh_instance_shards(seed_dir, out_local, history_dirs=[batch_dir], reject_synthetic_stubs=False)
    local_site = out_local / "public_site"
    person_local = (local_site / "persons" / f"{p_uid.lower()}.html").read_text(encoding="utf-8")

    # Duplicate (title, published_date) citations must merge into one footnote
    assert person_local.count("合成官方注册公示") == 1, "Duplicate (title, published_date) citations must merge"
    # Local source pages & PDF #page=3 link must exist
    sources_htmls = list((local_site / "sources").glob("*.html"))
    assert sources_htmls, "Expected local provenance pages under public_site/sources/*.html"
    combined_sources = "\n".join(p.read_text(encoding="utf-8") for p in sources_htmls)
    assert "#page=3" in combined_sources or "#page=3" in person_local
    raw_pdfs = list((local_site / "sources" / "raw").glob("*.pdf"))
    assert raw_pdfs, "Expected local PDF copy under public_site/sources/raw/*.pdf"

    # Mode 2: local_archive_viewer=False (public export mode strips copyrighted long-form & raw PDFs)
    refresh_instance_shards(
        seed_dir,
        out_public,
        history_dirs=[batch_dir],
        reject_synthetic_stubs=False,
        local_archive_viewer=False,
    )
    public_site = out_public / "public_site"
    public_sources = "\n".join(p.read_text(encoding="utf-8") for p in (public_site / "sources").glob("*.html"))
    assert "SYNTHETIC_COPYRIGHTED_LONGFORM_BODY_TOKEN_REQ263" not in public_sources
    assert not list((public_site / "sources" / "raw").glob("*.pdf"))


# ---------------------------------------------------------------------------
# AC-263-C1_C2_C3: INV-11 tense guard, arbitrary shard dir key, INV-12 lock
# ---------------------------------------------------------------------------


def test_ac263_c1_c2_c3_inv11_tense_guard_arbitrary_shard_dir_key_and_inv12_identity_lock(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_c", "seed-req263-c")
    batch_dir = tmp_path / "batch_c"
    out_dir = tmp_path / "out_c"
    ev = _write_evidence(batch_dir, "synthetic c1 c2 c3 evidence")

    vet_uid = "PERS-SYNTH-263-CVET"
    for_uid = "PERS-SYNTH-263-CFOR"
    _write_json(
        seed_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": vet_uid,
                    "canonical_name": "测试老将戊",
                    "entity_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [],
                },
                {
                    "person_uid": for_uid,
                    "canonical_name": "测试离队外援己",
                    "entity_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [],
                },
            ]
        },
    )
    _write_json(
        seed_dir / "person_bio_profiles.json",
        {
            "profiles": [
                {"person_uid": vet_uid, "canonical_name": "测试老将戊", "current_club": "深圳马可波罗", "position": "中锋", "nationality": "中国"},
                {"person_uid": for_uid, "canonical_name": "测试离队外援己", "current_club": "深圳马可波罗", "jersey_number": "16", "position": "前锋", "nationality": "美国"},
            ]
        },
    )
    _write_json(
        seed_dir / "career_stats.json",
        {
            "season_stats": [
                {
                    "person_uid": vet_uid,
                    "player_name": "测试老将戊",
                    "organization_id": SZ_ORG,
                    "club": "深圳马可波罗",
                    "season": f"{y}-{y+1}",
                    "phase": "REGULAR",
                    "games_played": 30,
                    "points_per_game": 10.0,
                }
                for y in range(2016, 2022)
            ],
            "game_logs": [],
        },
    )
    _write_jsonl(
        batch_dir / "club_season_roster_ledger.jsonl",
        [
            {
                "person_uid": vet_uid,
                "canonical_name": "测试老将戊",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": SOURCE_URL_A,
                "evidence_sha256": ev,
            },
            {
                "person_uid": for_uid,
                "canonical_name": "测试离队外援己",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2526,
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "status": "ACTIVE",
                "display_status": "外援注册完成",
                "source_url": SOURCE_URL_A,
                "evidence_sha256": ev,
            },
        ],
    )
    _write_manifest(batch_dir)

    refresh_instance_shards(seed_dir, out_dir, history_dirs=[batch_dir], reject_synthetic_stubs=False)

    # C1: Unregistered foreign player lead must use past tense with season prefix, not bare present tense
    for_html_path = out_dir / "public_site" / "persons" / f"{for_uid.lower()}.html"
    for_html = for_html_path.read_text(encoding="utf-8")
    assert "2025-2026赛季曾" in for_html
    assert not re.search(r"(?<!曾)身披16号球衣效力于", for_html)

    # C2: Arbitrary shard directory name (v260_shards) with sidecar attestation key must load with audited_shards=True
    custom_shards = tmp_path / "v260_shards"
    shutil.copytree(out_dir / "shards", custom_shards)
    orig_key = out_dir / ".shards.shard-attestation-key"
    if orig_key.is_file():
        shutil.copy2(orig_key, custom_shards / ".shard-attestation-key")
    ds_custom = KnowledgeDataset.from_sharded_dir(custom_shards)
    assert ds_custom.audited_shards is True
    vet_dossier = ds_custom.tool_get_person_dossier({"person_uid": vet_uid}, PUBLIC_AUTH)
    assert len((vet_dossier.get("career_stats") or {}).get("season_stats") or []) >= 6

    # C3: Semantic invariant report must enable INV-11 and INV-12 (enabled_invariants >= 12)
    report = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert "INV-11" in report.get("invariants", {})
    assert "INV-12" in report.get("invariants", {})
    assert int((report.get("counter_metrics") or {}).get("enabled_invariants", 0)) >= 12

    # Tamper C1: inject present-tense lead into unregistered foreign player -> INV-11 must fail-closed
    tampered_dir = tmp_path / "out_c_tamper_inv11"
    shutil.copytree(out_dir, tampered_dir)
    if (out_dir / ".shards.shard-attestation-key").is_file():
        shutil.copy2(out_dir / ".shards.shard-attestation-key", tampered_dir / ".shards.shard-attestation-key")
    t_for_path = tampered_dir / "public_site" / "persons" / f"{for_uid.lower()}.html"
    t_for_path.write_text(
        for_html.replace("2025-2026赛季曾身披16号球衣效力于", "身披16号球衣效力于").replace("2025-2026赛季曾效力于", "身披16号球衣效力于"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="INV-11"):
        run_semantic_invariants(tampered_dir, fail_closed=True)
