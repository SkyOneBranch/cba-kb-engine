"""REQ-260 (v2.6.0) Stage A frozen acceptance tests (pure synthetic, cleanroom)."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile

import pytest

from cba_kb import static_site_builder
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import MCPACLConfig
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset

GD_ORG = "ORG-CBA-GUANGDONG"
SZ_ORG = "ORG-CBA-SHENZHEN"
BJ_ORG = "ORG-CBA-BEIJING"
BAYI_ORG = "ORG-CBA-BAYI"
SC_ORG = "ORG-CBA-SICHUAN"

SEASON_1718 = "2017-2018"
SEASON_1819 = "2018-2019"
SEASON_1920 = "2019-2020"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

SOURCE_URL_PRIMARY = "https://records.req260.test/official/primary"
SOURCE_URL_SECONDARY = "https://records.req260.test/official/secondary"
PUBLIC_RIGHTS = {"public_export_allowed": True}
DEFAULT_STATS_RIGHTS = {
    "classification": "UNKNOWN_FOR_REDISTRIBUTION",
    "public_export_allowed": False,
}
BEARER_SCHEME = "Bearer"

ALL_21_CLUBS: list[tuple[str, str, str, str]] = [
    ("bayi", "ORG-CBA-BAYI", "八一富邦", "HISTORICAL_DISSOLVED"),
    ("beijing_konggu", "ORG-CBA-BEIKONG", "北京控股", "ACTIVE"),
    ("beijing_shougang", "ORG-CBA-BEIJING", "北京首钢", "ACTIVE"),
    ("fujian_xunxing", "ORG-CBA-FUJIAN", "福建浔兴", "ACTIVE"),
    ("guangdong_hongyuan", "ORG-CBA-GUANGDONG", "广东宏远", "ACTIVE"),
    ("guangzhou_longshi", "ORG-CBA-GUANGZHOU", "广州龙狮", "ACTIVE"),
    ("jiangsu_kendiya", "ORG-CBA-JIANGSU", "江苏肯帝亚", "ACTIVE"),
    ("jilin_jiutai", "ORG-CBA-JILIN", "吉林九台农商行", "ACTIVE"),
    ("liaoning_shenyang_sansheng", "ORG-CBA-LIAONING", "辽宁沈阳三生", "ACTIVE"),
    ("nanjing_tongxi", "ORG-CBA-NANJING", "南京同曦", "ACTIVE"),
    ("ningbo_fubang", "ORG-CBA-NINGBO", "宁波富邦", "ACTIVE"),
    ("qingdao_guoxin_haitian", "ORG-CBA-QINGDAO", "青岛国信海天", "ACTIVE"),
    ("shandong_gaosu", "ORG-CBA-SHANDONG", "山东高速", "ACTIVE"),
    ("shanghai_jiushi", "ORG-CBA-SHANGHAI", "上海久事", "ACTIVE"),
    ("shanxi_fenjiu", "ORG-CBA-SHANXI", "山西汾酒", "ACTIVE"),
    ("shenzhen_xinshiji", "ORG-CBA-SHENZHEN", "深圳新世纪", "ACTIVE"),
    ("sichuan_jincheng", "ORG-CBA-SICHUAN", "四川锦城", "ACTIVE"),
    ("tianjin_ronggang", "ORG-CBA-TIANJIN", "天津荣钢", "ACTIVE"),
    ("xinjiang_guanghui", "ORG-CBA-XINJIANG", "新疆广汇", "ACTIVE"),
    ("zhejiang_chouzhou", "ORG-CBA-ZHEJIANG", "浙江稠州", "ACTIVE"),
    ("zhejiang_guangsha", "ORG-CBA-GUANGSHA", "浙江广厦", "ACTIVE"),
]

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
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    path.write_text(text, encoding="utf-8")


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in fieldnames})
    path.write_text(buf.getvalue(), encoding="utf-8-sig")


def _tree_hashes(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _write_evidence(batch: Path, text: str) -> str:
    blob = text.encode("utf-8")
    digest = hashlib.sha256(blob).hexdigest()
    ev_path = batch / "evidence" / f"{digest}.txt"
    ev_path.parent.mkdir(parents=True, exist_ok=True)
    ev_path.write_bytes(blob)
    return digest


def _write_manifest(batch: Path, contract_version: str = "0.2.0") -> None:
    contents = _tree_hashes(batch)
    contents.pop("manifest.json", None)
    _write_json(
        batch / "manifest.json",
        {
            "contract_version": contract_version,
            "batch_id": batch.name,
            "files_sha256": contents,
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


def _base_orgs(include_all_active: bool = False) -> list[dict]:
    if not include_all_active:
        return [
            {
                "organization_id": GD_ORG,
                "canonical_name": "广东东阳光",
                "short_name": "广东",
                "aliases": ["广东宏远", "广东华南虎"],
                "cba_team_id": "29124",
                "seasons": [SEASON_2526, SEASON_2627],
            },
            {
                "organization_id": SZ_ORG,
                "canonical_name": "深圳马可波罗",
                "short_name": "深圳",
                "aliases": ["深圳新世纪", "深圳领航者"],
                "cba_team_id": "29131",
                "seasons": [SEASON_2526, SEASON_2627],
            },
            {
                "organization_id": BJ_ORG,
                "canonical_name": "北京北汽",
                "short_name": "北京",
                "aliases": ["北京首钢"],
                "cba_team_id": "29115",
                "seasons": [SEASON_2526, SEASON_2627],
            },
        ]
    orgs = []
    for idx, (_club_id, org_id, official_name, status) in enumerate(ALL_21_CLUBS):
        if status == "HISTORICAL_DISSOLVED":
            continue
        orgs.append(
            {
                "organization_id": org_id,
                "canonical_name": official_name,
                "short_name": official_name[:2],
                "aliases": [official_name],
                "cba_team_id": str(98000 + idx),
                "seasons": [SEASON_2526, SEASON_2627],
            }
        )
    return orgs


def _init_instance_root(root: Path, release_id: str, *, include_all_active: bool = False) -> Path:
    _write_json(
        root / "organization_profiles.json",
        {"schema": "cba-kb.organization-profiles.v1", "organizations": _base_orgs(include_all_active)},
    )
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "target_season": SEASON_2627,
            "observed_until": "2026-11-28",
        },
    )
    _write_json(
        root / "person_registry.json",
        {"schema": "cba-kb.person-registry.v1", "persons": []},
    )
    return root


def _make_batch_source(instance_root: Path, batch_name: str, *, include_all_active: bool = False) -> Path:
    batch = instance_root / "snapshots" / batch_name
    _init_instance_root(batch, batch_name, include_all_active=include_all_active)
    current_link = instance_root / "current"
    if current_link.exists() or current_link.is_symlink():
        current_link.unlink()
    current_link.symlink_to(f"snapshots/{batch_name}", target_is_directory=True)
    return batch


def _mcp_call(shard_dir: Path, tool: str, arguments: dict, tier: str = "public") -> dict:
    acl = MCPACLConfig(
        anonymous_tier="public",
        bearer_tokens={
            "qa260-club-media": "club_media",
            "qa260-club-scout": "club_scout",
            "qa260-owner": "owner",
        },
    )
    resolved_shard_dir = shard_dir / "shards" if (shard_dir / "shards").is_dir() else shard_dir
    dataset = KnowledgeDataset.from_sharded_dir(resolved_shard_dir)
    server = TieredKnowledgeMCPServer(dataset, acl=acl)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if tier != "public":
        headers["Authorization"] = f"{BEARER_SCHEME} qa260-{tier.replace('_', '-')}"
    status, _, body = handle_mcp_http_request(
        "POST",
        "/mcp",
        headers,
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        ),
        server=server,
        acl=acl,
    )
    assert status == 200, f"MCP HTTP status={status}, body={body}"
    payload = json.loads(body)
    assert "result" in payload, payload
    result = payload["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def _all_public_html_text(out_dir: Path) -> str:
    site_dir = out_dir / "public_site"
    if not site_dir.is_dir():
        return ""
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(site_dir.rglob("*.html")))


# ---------------------------------------------------------------------------
# T-M1: Remove Masking Patches & Single Published Projection (HTML <-> MCP == 0)
# ---------------------------------------------------------------------------


def test_m1_remove_masking_patches_and_display_slot_guardrail(tmp_path: Path) -> None:
    """REQ-260-M1: _normalize_public_html must not mask ORG-CBA-* or UNKNOWN; display slots fail closed."""
    sample = "<p>ORG-CBA-GUANGDONG status=UNKNOWN</p>"
    normalized = static_site_builder._normalize_public_html(sample)
    assert "org-cba-guangdong" not in normalized, (
        "Masking patch still lowercases ORG-CBA-* in _normalize_public_html"
    )
    assert "暂无记录" not in normalized, (
        "Masking patch still replaces UNKNOWN with '暂无记录' in _normalize_public_html"
    )

    # Injecting lowercase org-cba-* or pers-* into a Chinese display slot must be blocked fail-closed.
    inst = tmp_path / "inst_slot_gate"
    batch = _make_batch_source(inst, "batch-req260-m1-slot")
    ev_sha = _write_evidence(batch, "Synthetic polluted display slot evidence")
    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": "PERS-a260m1000001",
                    "canonical_name": "林志远",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "org-cba-guangdong",
                    "role_tenures": [
                        {
                            "organization_id": GD_ORG,
                            "organization_name": "org-cba-guangdong",
                            "season_start": SEASON_2627,
                            "season_end": SEASON_2627,
                            "role": "PLAYER",
                        }
                    ],
                }
            ],
        },
    )
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-260-M1-SLOT-01",
                "person_uid": "PERS-a260m1000001",
                "organization_id": GD_ORG,
                "canonical_name": "pers-a260m1000001",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SOURCE_URL_PRIMARY,
                "raw_sha256": ev_sha,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_slot_gate"
    with pytest.raises(ValueError):
        refresh_instance_shards(inst, out_dir)


def test_m1_single_published_projection_html_mcp_zero_divergence(tmp_path: Path) -> None:
    """REQ-260-M1: HTML and MCP read the same Published Projection View with 0 semantic diff."""
    inst = tmp_path / "inst_m1_proj"
    batch = _make_batch_source(inst, "batch-req260-m1-proj")
    ev_sha = _write_evidence(batch, "Synthetic authoritative registration and career stats evidence")
    uid = "PERS-a260m1000002"

    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": uid,
                    "canonical_name": "陈启明",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:926001", "link_status": "same"}],
                    "role_tenures": [],
                }
            ],
        },
    )
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-260-M1-PROJ-01",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "陈启明",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "registration_status_raw": "注册完成",
                "registration_stage": "常规注册",
                "registration_method": "自行培养",
                "contract_category": "D",
                "contract_expires_on": "2028-07-31",
                "contract_term_raw": "2年（至2028-07-31）",
                "former_club_raw": "",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SOURCE_URL_PRIMARY,
                "raw_sha256": ev_sha,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )
    _write_jsonl(
        batch / "season_stats.jsonl",
        [
            {
                "record_id": "STAT-260-M1-01",
                "person_uid": uid,
                "player_uid": uid,
                "player_name": "陈启明",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2526,
                "match_type": "REGULAR",
                "games_played": 42,
                "points_per_game": 18.6,
                "rebounds_per_game": 5.4,
                "assists_per_game": 4.1,
                "visibility": "public_safe",
                "rights": DEFAULT_STATS_RIGHTS,
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_m1_proj"
    refresh_instance_shards(inst, out_dir)

    # Published Projection View artifact must exist and bind (generation_id, as_of, visibility)
    proj = _read_artifact_json(out_dir, "published_projection_view.json")
    assert proj is not None, "published_projection_view.json missing from refresh output"
    assert proj.get("generation_id"), "published_projection_view.json missing generation_id"
    assert proj.get("as_of"), "published_projection_view.json missing as_of"

    # Compare MCP public response against rendered public HTML
    mcp_roster = _mcp_call(out_dir, "get_club_roster", {"club": GD_ORG, "season": SEASON_2627})
    mcp_dossier = _mcp_call(out_dir, "get_person_dossier", {"person_uid": uid})
    mcp_stats = _mcp_call(out_dir, "query_stats_and_games", {"mode": "season_stats", "person_uid": uid})

    mcp_roster_text = json.dumps(mcp_roster, ensure_ascii=False)
    mcp_dossier_text = json.dumps(mcp_dossier, ensure_ascii=False)
    mcp_stats_text = json.dumps(mcp_stats, ensure_ascii=False)

    person_html_files = [
        p for p in (out_dir / "public_site" / "persons").glob("*.html")
        if "陈启明" in p.read_text(encoding="utf-8")
    ]
    assert len(person_html_files) == 1, f"Expected 1 person HTML for 陈启明, got {len(person_html_files)}"
    person_html = person_html_files[0].read_text(encoding="utf-8")

    club_html_files = [
        p for p in (out_dir / "public_site" / "clubs").glob("*.html")
        if "广东" in p.read_text(encoding="utf-8")
    ]
    assert len(club_html_files) >= 1, "Expected club HTML for 广东"
    club_html = club_html_files[0].read_text(encoding="utf-8")

    # Shared public attributes must match across HTML and MCP (zero divergence)
    for token in ("陈启明", "广东东阳光", "D", "2028-07-31", "注册完成"):
        assert token in person_html or token in club_html, f"Public HTML missing projected field {token!r}"
        assert token in mcp_dossier_text or token in mcp_roster_text, (
            f"Public MCP missing projected field {token!r}"
        )
    assert "42" in person_html, "Public HTML missing career games count 42"
    assert "42" in mcp_stats_text, "Public MCP missing career games count 42"


# ---------------------------------------------------------------------------
# T-M2: Atomic Contract Groups, Multi-Temporal Same-Season & Coach Normalization
# ---------------------------------------------------------------------------


def test_m2_coarse_fine_dedup_and_v077_v078_contract_fields(tmp_path: Path) -> None:
    """REQ-260-M2: Coarse v0.7.7 + complete v0.7.8 same-event rows merge with 0 ghost rows."""
    inst = tmp_path / "inst_m2_dedup"
    batch = _make_batch_source(inst, "batch-req260-m2-dedup")
    ev_coarse = _write_evidence(batch, "v0.7.7 coarse missing-column notice snapshot")
    ev_fine = _write_evidence(batch, "v0.7.8 9-column full notice snapshot")
    uid_merged = "PERS-a260m2000001"
    uid_v077_only = "PERS-a260m2000002"

    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": uid_merged,
                    "canonical_name": "张宇航",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "role_tenures": [],
                },
                {
                    "person_uid": uid_v077_only,
                    "canonical_name": "周明轩",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "role_tenures": [],
                },
            ],
        },
    )
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            # Coarse v0.7.7 row (missing contract columns)
            {
                "record_id": "REG-260-M2-COARSE",
                "person_uid": uid_merged,
                "organization_id": SZ_ORG,
                "canonical_name": "张宇航",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SOURCE_URL_SECONDARY,
                "raw_sha256": ev_coarse,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
            # Complete v0.7.8 9-column row for same event
            {
                "record_id": "REG-260-M2-FINE",
                "person_uid": uid_merged,
                "organization_id": SZ_ORG,
                "canonical_name": "张宇航",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "registration_status_raw": "注册完成",
                "registration_stage": "国内球员注册",
                "registration_method": "转会",
                "contract_category": "C",
                "contract_expires_on": "2027-07-31",
                "contract_term_raw": "1年（至2027-07-31）",
                "former_club_raw": "北京首钢",
                "notice_deadline_raw": "2026-08-31",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SOURCE_URL_PRIMARY,
                "raw_sha256": ev_fine,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
            # Pure v0.7.7 missing-column player (must still be accepted compatibly)
            {
                "record_id": "REG-260-M2-V077-ONLY",
                "person_uid": uid_v077_only,
                "organization_id": SZ_ORG,
                "canonical_name": "周明轩",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "published_at": "2026-09-02T00:00:00Z",
                "effective_at": "2026-09-02T00:00:00Z",
                "source_url": SOURCE_URL_SECONDARY,
                "raw_sha256": ev_coarse,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_m2_dedup"
    refresh_instance_shards(inst, out_dir)

    mcp_roster = _mcp_call(out_dir, "get_club_roster", {"club": SZ_ORG, "season": SEASON_2627})
    roster_text = json.dumps(mcp_roster, ensure_ascii=False)
    # Must contain both players, and 张宇航 must have 0 ghost duplicate entries
    active_domestic = (mcp_roster.get("active_roster") or {}).get("domestic") or []
    matching_rows = [
        item
        for item in active_domestic
        if isinstance(item, dict)
        and (
            item.get("person_uid") == uid_merged
            or item.get("player_uid") == uid_merged
            or item.get("player") == "张宇航"
            or item.get("player_name") == "张宇航"
            or item.get("canonical_name") == "张宇航"
        )
    ]
    assert len(matching_rows) == 1, f"Expected 1 deduplicated roster row for 张宇航, got {len(matching_rows)}"
    assert "周明轩" in roster_text, "v0.7.7 missing-column player 周明轩 must remain compatible"

    # Full contract fields must appear in BOTH MCP and HTML
    mcp_dossier_text = json.dumps(_mcp_call(out_dir, "get_person_dossier", {"person_uid": uid_merged}), ensure_ascii=False)
    all_html = _all_public_html_text(out_dir)
    for field_val in ("C", "2027-07-31", "转会", "北京首钢"):
        assert field_val in roster_text or field_val in mcp_dossier_text, (
            f"MCP missing atomic contract field {field_val!r}"
        )
        assert field_val in all_html, f"Public HTML missing atomic contract field {field_val!r}"


def test_m2_multi_temporal_same_season_as_of_and_cancelled_not_departed(tmp_path: Path) -> None:
    """REQ-260-M2: Same-season 预注册完成 -> 注册完成 -> 取消注册 retained with as_of replay."""
    inst = tmp_path / "inst_m2_temporal"
    batch = _make_batch_source(inst, "batch-req260-m2-temporal")
    ev1 = _write_evidence(batch, "t1 pre-registered notice")
    ev2 = _write_evidence(batch, "t2 registered notice")
    ev3 = _write_evidence(batch, "t3 cancelled registration notice")
    uid = "PERS-a260m2000003"

    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": uid,
                    "canonical_name": "赵天宇",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "role_tenures": [
                        {
                            "organization_id": GD_ORG,
                            "organization_name": "广东东阳光",
                            "season_start": SEASON_2526,
                            "season_end": SEASON_2526,
                            "role": "PLAYER",
                        }
                    ],
                }
            ],
        },
    )
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-260-T1-PRE",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "赵天宇",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "PRE_REGISTERED",
                "registration_status_raw": "预注册完成",
                "contract_category": "A1",
                "contract_expires_on": "2027-07-31",
                "published_at": "2026-08-15T00:00:00Z",
                "effective_at": "2026-08-15T00:00:00Z",
                "source_url": SOURCE_URL_PRIMARY,
                "raw_sha256": ev1,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
            {
                "record_id": "REG-260-T2-REG",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "赵天宇",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "registration_status_raw": "注册完成",
                "contract_category": "A1",
                "contract_expires_on": "2027-07-31",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SOURCE_URL_PRIMARY,
                "raw_sha256": ev2,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
            {
                "record_id": "REG-260-T3-CANCEL",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "赵天宇",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "CANCELLED",
                "registration_status_raw": "取消注册",
                "published_at": "2026-10-15T00:00:00Z",
                "effective_at": "2026-10-15T00:00:00Z",
                "source_url": SOURCE_URL_PRIMARY,
                "raw_sha256": ev3,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_m2_temporal"
    refresh_instance_shards(inst, out_dir)

    # Historical as_of replay: t1 -> 预注册完成, t2 -> 注册完成
    at_t1 = json.dumps(
        _mcp_call(out_dir, "get_person_dossier", {"person_uid": uid, "as_of": "2026-08-20T00:00:00Z"}),
        ensure_ascii=False,
    )
    at_t2 = json.dumps(
        _mcp_call(out_dir, "get_person_dossier", {"person_uid": uid, "as_of": "2026-09-15T00:00:00Z"}),
        ensure_ascii=False,
    )
    at_t3 = json.dumps(
        _mcp_call(out_dir, "get_person_dossier", {"person_uid": uid, "as_of": "2026-11-01T00:00:00Z"}),
        ensure_ascii=False,
    )
    assert "预注册完成" in at_t1, f"as_of t1 must return 预注册完成, got: {at_t1[:400]}"
    assert "注册完成" in at_t2, f"as_of t2 must return 注册完成, got: {at_t2[:400]}"
    assert "取消注册" in at_t3, f"as_of t3 must preserve 取消注册, got: {at_t3[:400]}"
    assert "离队" not in at_t3 and "DEPARTED" not in at_t3, (
        "取消注册 must NOT be rewritten to 离队/DEPARTED"
    )

    # Current active roster at t3 must exclude cancelled player
    current_roster = _mcp_call(
        out_dir,
        "get_club_roster",
        {"club": GD_ORG, "season": SEASON_2627, "as_of": "2026-11-01T00:00:00Z"},
    )
    active_domestic = (current_roster.get("active_roster") or {}).get("domestic") or []
    active_players = [
        item
        for item in active_domestic
        if isinstance(item, dict)
        and (item.get("person_uid") == uid or item.get("player_uid") == uid)
    ]
    assert len(active_players) == 0, "Cancelled player must be excluded from active current roster"


def test_m2_atomic_contract_conflict_no_splicing_and_coach_normalization(tmp_path: Path) -> None:
    """REQ-260-M2: Conflicting sources never splice mixed fields, emit field_conflicts.json; coach normalized."""
    inst = tmp_path / "inst_m2_conflict"
    batch = _make_batch_source(inst, "batch-req260-m2-conflict")
    ev_a = _write_evidence(batch, "Authoritative source A: A1 + 2027-07-31")
    ev_b = _write_evidence(batch, "Secondary source B: B + 2028-07-31")
    ev_coach = _write_evidence(batch, "Head coach official registration notice")
    player_uid = "PERS-a260m2000004"
    coach_uid = "PERS-a260m2000005"

    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": player_uid,
                    "canonical_name": "吴少杰",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "role_tenures": [],
                },
                {
                    "person_uid": coach_uid,
                    "canonical_name": "刘振华",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "HEAD_COACH",
                    "roles": ["HEAD_COACH"],
                    "role_tenures": [],
                },
            ],
        },
    )
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-260-CONFLICT-A",
                "person_uid": player_uid,
                "organization_id": GD_ORG,
                "canonical_name": "吴少杰",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "registration_status_raw": "注册完成",
                "contract_category": "A1",
                "contract_expires_on": "2027-07-31",
                "contract_term_raw": "1年（至2027-07-31）",
                "source_priority": 1,
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SOURCE_URL_PRIMARY,
                "raw_sha256": ev_a,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
            {
                "record_id": "REG-260-CONFLICT-B",
                "person_uid": player_uid,
                "organization_id": GD_ORG,
                "canonical_name": "吴少杰",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "registration_status_raw": "注册完成",
                "contract_category": "B",
                "contract_expires_on": "2028-07-31",
                "contract_term_raw": "2年（至2028-07-31）",
                "source_priority": 2,
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SOURCE_URL_SECONDARY,
                "raw_sha256": ev_b,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
            # Coach registration row with English role HEAD_COACH
            {
                "record_id": "REG-260-COACH-EN",
                "person_uid": coach_uid,
                "organization_id": GD_ORG,
                "canonical_name": "刘振华",
                "season": SEASON_2627,
                "role": "HEAD_COACH",
                "registration_type": "STAFF",
                "status": "REGISTERED",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SOURCE_URL_PRIMARY,
                "raw_sha256": ev_coach,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
        ],
    )
    # Governance staff snapshot with Chinese role 主教练 for the same coach
    _write_jsonl(
        batch / "team_staff_snapshots.jsonl",
        [
            {
                "record_id": "STAFF-260-COACH-ZH",
                "person_uid": coach_uid,
                "person_name": "刘振华",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "role": "主教练",
                "listed_role_raw": "主教练",
                "source_url": SOURCE_URL_PRIMARY,
                "published_at": "2026-09-01T00:00:00Z",
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_m2_conflict"
    refresh_instance_shards(inst, out_dir)

    # 1. field_conflicts.json must record the contract conflict
    conflicts = _read_artifact_json(out_dir, "field_conflicts.json")
    assert conflicts is not None, "field_conflicts.json must be emitted on conflicting contract sources"
    conflict_rows = conflicts.get("conflicts", conflicts) if isinstance(conflicts, dict) else conflicts
    assert isinstance(conflict_rows, list) and len(conflict_rows) >= 1, (
        f"Expected >= 1 conflict record for {player_uid}, got {conflicts}"
    )
    assert any(
        player_uid in json.dumps(row, ensure_ascii=False) for row in conflict_rows
    ), f"Conflict ledger missing entry for {player_uid}"

    # 2. Winning projection must NEVER splice B + 2027-07-31 or A1 + 2028-07-31
    dossier = _mcp_call(out_dir, "get_person_dossier", {"person_uid": player_uid})
    dossier_text = json.dumps(dossier, ensure_ascii=False)
    has_a1 = '"A1"' in dossier_text or "A1类" in dossier_text or "A1" in dossier_text
    has_b_cat = '"contract_category": "B"' in dossier_text or "B类" in dossier_text
    has_2027 = "2027-07-31" in dossier_text
    has_2028 = "2028-07-31" in dossier_text
    assert not (has_b_cat and has_2027 and not has_2028), "Detected spliced fake contract: B + 2027-07-31"
    assert not (has_a1 and has_2028 and not has_2027), "Detected spliced fake contract: A1 + 2028-07-31"

    # 3. Coach HEAD_COACH / 主教练 must be normalized with 0 bilingual duplicate printing
    club_html = "\n".join(
        p.read_text(encoding="utf-8")
        for p in (out_dir / "public_site" / "clubs").glob("*.html")
        if "广东" in p.read_text(encoding="utf-8")
    )
    assert "HEAD_COACH" not in club_html, "Raw English HEAD_COACH leaked into club HTML"
    coach_row_hits = re.findall(r"<tr[^>]*>.*?刘振华.*?</tr>", club_html, flags=re.DOTALL)
    assert len(coach_row_hits) <= 1, f"Duplicate bilingual coach rows found for 刘振华: {len(coach_row_hits)}"


# ---------------------------------------------------------------------------
# T-M3: 10-Year Dual-Track Corpus, Whitelist Seed, Bayi Pavilion & 100% Ledger
# ---------------------------------------------------------------------------


def test_m3_whitelist_seed_assembler_ignores_freeze_dirs(tmp_path: Path) -> None:
    """REQ-260-M3: assemble-history-seed extracts whitelisted assets and ignores *_freeze dirs."""
    raw_data = tmp_path / "raw_data"
    _write_csv(
        raw_data / "CBA_国内球员注册权威总表_2017-2027_CURRENT.csv",
        DOMESTIC_CSV_COLUMNS,
        [
            {
                "record_key": "2018-2019|bayi|01|林志远",
                "season": SEASON_1819,
                "club_id": "bayi",
                "club_official": "八一富邦",
                "sequence": "1",
                "player": "林志远",
                "registration_status": "注册完成",
                "source_url": SOURCE_URL_PRIMARY,
                "coverage_status": "UNKNOWN",
            }
        ],
    )
    _write_csv(
        raw_data / "CBA_外籍球员注册官方快照_CURRENT.csv",
        ["season", "club", "player_en", "player_zh", "registration_status", "source_url"],
        [
            {
                "season": SEASON_2526,
                "club": "广东东阳光",
                "player_en": "Alex Mercer",
                "player_zh": "亚历克斯·默瑟",
                "registration_status": "注册完成",
                "source_url": SOURCE_URL_PRIMARY,
            }
        ],
    )
    _write_json(
        raw_data / "player_identity" / "identity_registry.json",
        {"schema_version": 1, "identity_version": "test", "players": [], "aliases": [], "record_links": []},
    )
    _write_jsonl(raw_data / "overseas_tenures.jsonl", [{"record_id": "OV-1", "player": "林志远"}])
    _write_jsonl(raw_data / "youth_competition_records.jsonl", [{"record_id": "YT-1", "player": "林志远"}])
    _write_jsonl(raw_data / "game_logs" / "gd_2026-2027.jsonl", [{"game_id": "G-1", "season": SEASON_2627}])

    # Poisoned *_freeze archive directories that MUST be ignored
    _write_jsonl(
        raw_data / "REQ190_v2.4_freeze" / "season_stats.jsonl",
        [{"record_id": "POISON-FREEZE-STAT", "player": "POISON_FREEZE_DATA"}],
    )
    _write_csv(
        raw_data / "v2.5.1_freeze" / "CBA_国内球员注册权威总表_2017-2027_CURRENT.csv",
        DOMESTIC_CSV_COLUMNS,
        [{"record_key": "POISON", "player": "POISON_FREEZE_PLAYER"}],
    )

    seed_out = tmp_path / "seed_v260_history"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "cba_kb.cli",
            "assemble-history-seed",
            "--source",
            str(raw_data),
            "--output",
            str(seed_out),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")},
    )
    assert proc.returncode == 0, f"assemble-history-seed failed: {proc.stderr or proc.stdout}"

    manifest_path = seed_out / "seed_manifest.json"
    assert manifest_path.is_file(), "seed_manifest.json missing from assembled seed directory"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_text = json.dumps(manifest, ensure_ascii=False)
    assert "freeze" not in manifest_text.lower(), "seed_manifest.json must not include *_freeze directories"
    assert (seed_out / "CBA_国内球员注册权威总表_2017-2027_CURRENT.csv").is_file()
    assert (seed_out / "player_identity" / "identity_registry.json").is_file()
    assert (seed_out / "game_logs" / "gd_2026-2027.jsonl").is_file()
    assert not any("freeze" in p.as_posix().lower() for p in seed_out.rglob("*")), (
        "Assembled seed directory must ignore *_freeze archive directories"
    )


def test_m3_21_clubs_bayi_pavilion_dual_track_and_four_null_states(tmp_path: Path) -> None:
    """REQ-260-M3/M4: 21 club_ids + ORG-CBA-BAYI pavilion, PERS/UNDECIDED dual-track, 4 null states."""
    seed_dir = _init_instance_root(tmp_path / "seed_10yr", "seed-10yr", include_all_active=True)

    # Build synthetic 10-year domestic CSV covering all 21 clubs + historical sponsor variants
    domestic_rows: list[dict] = []
    for idx, (club_id, _org_id, official_name, _status) in enumerate(ALL_21_CLUBS, start=1):
        domestic_rows.append(
            {
                "record_key": f"2018-2019|{club_id}|{idx:02d}|球员{idx:02d}",
                "season": SEASON_1819,
                "club_id": club_id,
                "club_official": official_name,
                "sequence": str(idx),
                "player": f"历史球员{idx:02d}",
                "registration_stage": "",
                "registration_method": "",
                "contract_category": "",  # 2017-2020 SOURCE_COLUMN_ABSENT -> 当季制度未设
                "contract_term_official": "",
                "former_club": "",
                "notice_deadline": "",
                "registration_status": "",  # SOURCE_CELL_BLANK -> 未记录
                "remarks": "",
                "source_url": SOURCE_URL_PRIMARY,
                "coverage_status": "UNKNOWN",  # UNKNOWN -> 待核实
            }
        )

    # Multi-sponsor historical variants (四川金强, 吉林东北虎, 山东山高, 龙狮)
    domestic_rows.extend(
        [
            {
                "record_key": "2018-2019|bayi|90|陈志强",
                "season": SEASON_1819,
                "club_id": "bayi",
                "club_official": "八一富邦",
                "sequence": "90",
                "player": "陈志强",
                "contract_category": "",
                "registration_status": "注册完成",
                "source_url": SOURCE_URL_PRIMARY,
                "coverage_status": "UNKNOWN",
            },
            {
                "record_key": "2025-2026|guangdong_hongyuan|90|陈志强",
                "season": SEASON_2526,
                "club_id": "guangdong_hongyuan",
                "club_official": "广东宏远",
                "sequence": "90",
                "player": "陈志强",
                "contract_category": "C",
                "contract_term_official": "2027-07-31",
                "former_club": "",  # SOURCE_CELL_BLANK -> 未记录
                "registration_status": "预注册完成",  # Must remain 预注册完成
                "source_url": SOURCE_URL_PRIMARY,
                "coverage_status": "UNKNOWN",
            },
            # Two UNDECIDED homonyms ("王晨曦") in different clubs without strong ID
            {
                "record_key": "2017-2018|bayi|91|王晨曦",
                "season": SEASON_1718,
                "club_id": "bayi",
                "club_official": "八一富邦",
                "sequence": "91",
                "player": "王晨曦",
                "contract_category": "",
                "registration_status": "注册完成",
                "source_url": SOURCE_URL_PRIMARY,
                "coverage_status": "UNKNOWN",
            },
            {
                "record_key": "2019-2020|sichuan_jincheng|91|王晨曦",
                "season": SEASON_1920,
                "club_id": "sichuan_jincheng",
                "club_official": "四川金强",
                "sequence": "91",
                "player": "王晨曦",
                "contract_category": "",
                "registration_status": "注册完成",
                "source_url": SOURCE_URL_PRIMARY,
                "coverage_status": "UNKNOWN",
            },
        ]
    )
    _write_csv(
        seed_dir / "CBA_国内球员注册权威总表_2017-2027_CURRENT.csv",
        DOMESTIC_CSV_COLUMNS,
        domestic_rows,
    )
    # Verified identity registry bridging CBA_OFFICIAL_88001 for 陈志强 across Bayi + Guangdong
    _write_json(
        seed_dir / "player_identity" / "identity_registry.json",
        {
            "schema_version": 1,
            "identity_version": "req260-test",
            "players": [
                {
                    "player_uid": "CBA_OFFICIAL_88001",
                    "cba_player_id": "88001",
                    "canonical_name": "陈志强",
                }
            ],
            "aliases": [],
            "record_links": [
                {
                    "player_uid": "CBA_OFFICIAL_88001",
                    "record_key": "2018-2019|bayi|90|陈志强",
                    "link_status": "same",
                },
                {
                    "player_uid": "CBA_OFFICIAL_88001",
                    "record_key": "2025-2026|guangdong_hongyuan|90|陈志强",
                    "link_status": "same",
                },
            ],
        },
    )

    inst = tmp_path / "inst_10yr"
    batch = _make_batch_source(inst, "batch-req260-10yr", include_all_active=True)
    _write_manifest(batch)

    out_dir = tmp_path / "out_10yr"
    refresh_instance_shards(inst, out_dir, history_dirs=[seed_dir])

    # 1. ORG-CBA-BAYI historical dissolved pavilion exists and is excluded from active 20-club count
    orgs_doc = _read_artifact_json(out_dir, "organization_profiles.json")
    assert orgs_doc is not None
    orgs_by_id = {o["organization_id"]: o for o in orgs_doc.get("organizations", [])}
    assert BAYI_ORG in orgs_by_id, "ORG-CBA-BAYI historical pavilion missing from organization_profiles.json"
    assert orgs_by_id[BAYI_ORG].get("status") == "HISTORICAL_DISSOLVED", (
        f"ORG-CBA-BAYI must have status HISTORICAL_DISSOLVED, got {orgs_by_id[BAYI_ORG].get('status')}"
    )
    active_orgs = [o for o in orgs_by_id.values() if o.get("status", "ACTIVE") != "HISTORICAL_DISSOLVED"]
    assert len(active_orgs) == 20, f"Active club count must remain 20 (excluding Bayi), got {len(active_orgs)}"

    bayi_htmls = [
        p for p in (out_dir / "public_site" / "clubs").glob("*.html")
        if "八一富邦" in p.read_text(encoding="utf-8")
    ]
    assert len(bayi_htmls) == 1, "Expected 1 historical pavilion HTML page for 八一富邦"
    bayi_html = bayi_htmls[0].read_text(encoding="utf-8")

    # 2. Verified CBA_OFFICIAL_88001 (陈志强) merges cross-season into 1 PERS-* page
    verified_pages = [
        p for p in (out_dir / "public_site" / "persons").glob("*.html")
        if "陈志强" in p.read_text(encoding="utf-8")
    ]
    assert len(verified_pages) == 1, f"Expected 1 cross-season person page for 陈志强, got {len(verified_pages)}"
    verified_html = verified_pages[0].read_text(encoding="utf-8")
    assert "八一富邦" in verified_html and "广东" in verified_html, (
        "Verified cross-season player page must include both 八一富邦 and 广东 tenures"
    )

    # 3. UNDECIDED homonyms (王晨曦) -> 0 guessed person pages, plain-text in club historical rosters
    undecided_pages = [
        p for p in (out_dir / "public_site" / "persons").glob("*.html")
        if "王晨曦" in p.read_text(encoding="utf-8")
    ]
    assert len(undecided_pages) == 0, "UNDECIDED historical rows must NOT generate guessed person pages"
    assert "王晨曦" in bayi_html, "UNDECIDED player 王晨曦 must appear in Bayi historical club roster"
    assert not re.search(r'<a\s+href="[^"]*persons/[^"]*">[^<]*王晨曦', bayi_html), (
        "UNDECIDED player 王晨曦 must be plain text, not a guessed person hyperlink"
    )

    # 4. Controlled 4-class null/unknown vocabulary + distinct 预注册完成
    all_html = _all_public_html_text(out_dir)
    assert "当季制度未设" in all_html, "2017-2020 SOURCE_COLUMN_ABSENT must display '当季制度未设'"
    assert "未记录" in all_html, "SOURCE_CELL_BLANK must display '未记录'"
    assert "待核实" in all_html, "UNKNOWN must display '待核实'"
    assert "预注册完成" in all_html, "预注册完成 must be preserved distinctly"
    assert "暂无记录" not in all_html, "UNKNOWN must never be masked as '暂无记录'"


def test_m3_compliance_guardrails_and_bidirectional_lineage_ledger(tmp_path: Path) -> None:
    """REQ-260-M3: story_candidates held, negative_receipts TTL, minor social blocked, 100% ledger."""
    seed_dir = _init_instance_root(tmp_path / "seed_compliance", "seed-compliance")
    minor_uid = "PERS-a260m3000001"
    adult_uid = "PERS-a260m3000002"

    _write_json(
        seed_dir / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": minor_uid,
                    "canonical_name": "刘子涵",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "birth_date": "2010-05-15",  # Minor (age 16 in 2026)
                    "role_tenures": [
                        {
                            "organization_id": GD_ORG,
                            "organization_name": "广东东阳光",
                            "season_start": SEASON_2627,
                            "season_end": SEASON_2627,
                            "role": "PLAYER",
                        }
                    ],
                },
                {
                    "person_uid": adult_uid,
                    "canonical_name": "孙浩然",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "birth_date": "1998-03-10",  # Adult
                    "role_tenures": [],
                },
            ],
        },
    )
    _write_jsonl(
        seed_dir / "story_candidates.jsonl",
        [
            {
                "candidate_id": "CAND-260-01",
                "title": "SYNTHETIC_CANDIDATE_DO_NOT_PUBLISH",
                "summary": "Unverified candidate narrative held from public surface",
                "organization_id": GD_ORG,
                "status": "CANDIDATE",
            }
        ],
    )
    _write_jsonl(
        seed_dir / "negative_receipts.jsonl",
        [
            {
                "receipt_id": "NEG-260-EXPIRED",
                "entity_id": adult_uid,
                "reason": "Expired negative receipt",
                "expires_at": "2025-01-01T00:00:00Z",
            },
            {
                "receipt_id": "NEG-260-ACTIVE",
                "entity_id": "PERS-a260m3999999",
                "reason": "Active negative receipt within TTL",
                "expires_at": "2027-12-31T00:00:00Z",
            },
        ],
    )
    _write_jsonl(
        seed_dir / "social_accounts.jsonl",
        [
            {
                "account_id": "SOC-260-MINOR",
                "person_uid": minor_uid,
                "platform": "weibo",
                "handle": "minor_synthetic_handle",
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )
    _write_jsonl(
        seed_dir / "social_posts.jsonl",
        [
            {
                "post_id": "POST-260-MINOR",
                "account_id": "SOC-260-MINOR",
                "person_uid": minor_uid,
                "content": "SYNTHETIC_MINOR_SOCIAL_PRIVATE_POST",
                "published_at": "2026-10-01T00:00:00Z",
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )

    inst = tmp_path / "inst_compliance"
    batch = _make_batch_source(inst, "batch-req260-compliance")
    ev_sha = _write_evidence(batch, "Adult registration evidence")
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-260-ADULT-01",
                "person_uid": adult_uid,
                "organization_id": GD_ORG,
                "canonical_name": "孙浩然",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SOURCE_URL_PRIMARY,
                "raw_sha256": ev_sha,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_compliance"
    refresh_instance_shards(inst, out_dir, history_dirs=[seed_dir], reference_year=2026)

    # 1. story_candidates and minor athlete social posts MUST NOT leak to public HTML or public MCP
    all_html = _all_public_html_text(out_dir)
    assert "SYNTHETIC_CANDIDATE_DO_NOT_PUBLISH" not in all_html, (
        "story_candidates must never auto-promote to public HTML"
    )
    assert "SYNTHETIC_MINOR_SOCIAL_PRIVATE_POST" not in all_html, (
        "Minor athlete personal social posts must never be exported to public HTML"
    )
    minor_mcp = json.dumps(
        _mcp_call(out_dir, "get_person_dossier", {"person_uid": minor_uid}),
        ensure_ascii=False,
    )
    assert "SYNTHETIC_MINOR_SOCIAL_PRIVATE_POST" not in minor_mcp, (
        "Minor athlete personal social posts must never leak via public MCP"
    )

    # 2. Bidirectional 100% lineage accounting ledger
    ledger = _read_artifact_json(out_dir, "lineage_accounting_ledger.json")
    assert ledger is not None, "lineage_accounting_ledger.json must be emitted by refresh_instance_shards"
    summary = ledger.get("summary") or {}
    assert summary.get("total_inputs", 0) > 0, f"Expected total_inputs > 0, got {summary}"
    assert summary.get("unaccounted_inputs") == 0, f"unaccounted_inputs must be 0, got {summary}"
    assert summary.get("total_outputs", 0) > 0, f"Expected total_outputs > 0, got {summary}"
    assert summary.get("orphan_outputs") == 0, f"orphan_outputs must be 0, got {summary}"
    dispositions = summary.get("disposition_counts") or {}
    assert dispositions.get("CANDIDATE_HELD", 0) >= 1, (
        f"Expected CANDIDATE_HELD >= 1 in disposition_counts, got {dispositions}"
    )
    assert dispositions.get("EXPIRED_TTL", 0) >= 1, (
        f"Expected EXPIRED_TTL >= 1 in disposition_counts, got {dispositions}"
    )
    assert dispositions.get("RESTRICTED", 0) >= 1, (
        f"Expected RESTRICTED >= 1 for blocked minor social post, got {dispositions}"
    )
