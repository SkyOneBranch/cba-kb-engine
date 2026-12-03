"""REQ-264 (v2.6.4 Pre-Phase-2 Iteration 1) Stage A frozen T1 acceptance tests (100% synthetic/desensitized).

Falsifies v2.6.3-1 (d56b4fc05eb5237d258a238d9427c847a18f81bf) across all 6 AC groups:
- AC-264-A1: Authoritative observed_until pre-computation before _apply_collector_projection and age
  classification so 2026-11-30 foreign notices are not truncated by stale 2026-11-28 checkpoints.
- AC-264-A2: tool_get_club_roster reads contract_category (excluding STAFF) for contract_distribution
  and supplements active verified foreign players without skipping when domestic ledger is non-empty.
- AC-264-A3: _normalize_role_tenures & 10-year backfill resolve ORG-UNKNOWN placeholders via
  organization_name/club and coalesce duplicate ORG-UNKNOWN + ORG-CBA-* intervals.
- AC-264-B1_B2: Declarative CONSUMABLE_DOMAIN_CONTRACTS (0.2.x), safe in-memory shared_core.tar.gz
  unpacking, incremental retired_jerseys_sourced.jsonl synthesis into club_honors.json, honest
  unsupported_domains reporting, and 4-stage import_stages in refresh_receipt.json.
- AC-264-C1_C2: Operational freshness/heartbeat short-circuit (noop_business_short_circuit=True) vs
  mandatory non-bypass recomputation on public_rights_revocations / source_deletions / unmerge.
- AC-264-D1_D2: Explainable Ratchet (current_count + verified_reduction_count >= baseline_floor) with
  explainable_ratchet_ledger, fail-closed on unverified drops, and 3-batch fixed-SHA drill.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from cba_kb import refresh_inputs
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_tools import KnowledgeDataset

SZ_ORG = "ORG-CBA-SHENZHEN"
BK_ORG = "ORG-CBA-BEIKONG"
BJ_ORG = "ORG-CBA-BEIJING"
SEASON_1718 = "2017-2018"
SEASON_1819 = "2018-2019"
SEASON_1920 = "2019-2020"
SEASON_2021 = "2020-2021"
SEASON_2122 = "2021-2022"
SEASON_2223 = "2022-2023"
SEASON_2324 = "2023-2024"
SEASON_2627 = "2026-2027"
PUBLIC_AUTH = AuthContext("public", "test-req264", "test:public", True)
SOURCE_URL_BASE = "https://records.req264.test/official"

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


def _pack_shared_core(batch: Path, members: dict[str, bytes]) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for arcname, payload in members.items():
            ti = tarfile.TarInfo(name=arcname)
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
    (batch / "shared_core.tar.gz").write_bytes(buf.getvalue())


def _default_orgs() -> list[dict]:
    return [
        {
            "organization_id": SZ_ORG,
            "canonical_name": "深圳马可波罗",
            "short_name": "深圳",
            "aliases": ["深圳新世纪", "深圳烈豹", "东莞马可波罗", "东莞新世纪"],
            "cba_team_id": "29131",
            "seasons": [SEASON_1718, SEASON_1819, SEASON_1920, SEASON_2324, SEASON_2627],
        },
        {
            "organization_id": BK_ORG,
            "canonical_name": "北京控股",
            "short_name": "北控",
            "aliases": ["北京控股", "北京紫禁勇士"],
            "cba_team_id": "29137",
            "seasons": [SEASON_1718, SEASON_2627],
        },
        {
            "organization_id": BJ_ORG,
            "canonical_name": "北京北汽",
            "short_name": "北京首钢",
            "aliases": ["北京首钢", "首钢"],
            "cba_team_id": "29121",
            "seasons": [SEASON_2021, SEASON_2122, SEASON_2223, SEASON_2627],
        },
    ]


def _domain_coverage_payload(ts: str) -> dict:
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


def _init_seed(root: Path, *, observed_until: str = "2026-11-28", release_id: str = "seed-264") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "observed_until": observed_until,
            "target_season": SEASON_2627,
            "schema_version": "2.6.3",
        },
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


def _read_artifact_json(out_dir: Path, filename: str) -> dict | None:
    for candidate in (out_dir / filename, out_dir / "staging" / filename):
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    core_tar = out_dir / "shards" / "shared_core.tar.gz"
    if core_tar.is_file():
        with tarfile.open(core_tar, "r:gz") as tf:
            for member_name in (filename, f"data/{filename}"):
                try:
                    member = tf.extractfile(member_name)
                except KeyError:
                    member = None
                if member is not None:
                    return json.loads(member.read().decode("utf-8"))
    return None


def _stage_passed(stage_val: object) -> bool:
    if stage_val is True:
        return True
    if isinstance(stage_val, dict):
        if stage_val.get("passed") is True:
            return True
        return str(stage_val.get("status") or "").strip().upper() in {"PASSED", "PASS", "COMPLETED", "OK"}
    if isinstance(stage_val, str):
        return stage_val.strip().upper() in {"PASSED", "PASS", "COMPLETED", "OK"}
    return False


# ---------------------------------------------------------------------------
# AC-264-A1: Authoritative observed_until before projection (no 11-30 cutoff)
# ---------------------------------------------------------------------------


def test_ac264_a1_authoritative_observed_until_prevents_foreign_cutoff(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_a1", observed_until="2026-11-28")
    batch_dir = tmp_path / "batch_a1"
    out_dir = tmp_path / "out_a1"
    ev_sha = _write_evidence(batch_dir, "synthetic official foreign registration notices 11-25 and 11-30")

    uid_dom = "PERS-SYN-264-A1-DOM"
    uid_f1 = "PERS-SYN-264-A1-F1"
    uid_f2 = "PERS-SYN-264-A1-F2"
    uid_f3 = "PERS-SYN-264-A1-F3"

    _write_json(batch_dir / "organization_profiles.json", {"organizations": _default_orgs()})
    _write_json(
        batch_dir / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {"person_uid": uid_dom, "canonical_name": "测试国内球员甲", "primary_role": "PLAYER", "roles": ["PLAYER"], "role_tenures": []},
                {"person_uid": uid_f1, "canonical_name": "测试外援帕克", "primary_role": "PLAYER", "roles": ["PLAYER"], "role_tenures": []},
                {"person_uid": uid_f2, "canonical_name": "测试外援巴吉", "primary_role": "PLAYER", "roles": ["PLAYER"], "role_tenures": []},
                {"person_uid": uid_f3, "canonical_name": "测试外援约翰逊", "primary_role": "PLAYER", "roles": ["PLAYER"], "role_tenures": []},
            ],
        },
    )
    _write_jsonl(
        batch_dir / "registration_roster.jsonl",
        [
            {
                "person_uid": uid_dom,
                "canonical_name": "测试国内球员甲",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "status": "REGISTERED",
                "published_at": "2026-09-01",
                "effective_at": "2026-09-01",
                "source_url": f"{SOURCE_URL_BASE}/a1-dom",
                "raw_sha256": ev_sha,
            },
            {
                "person_uid": uid_f1,
                "canonical_name": "测试外援帕克",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "status": "REGISTERED",
                "published_at": "2026-11-25",
                "effective_at": "2026-11-25",
                "source_url": f"{SOURCE_URL_BASE}/a1-f1",
                "raw_sha256": ev_sha,
            },
            {
                "person_uid": uid_f2,
                "canonical_name": "测试外援巴吉",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "status": "REGISTERED",
                "published_at": "2026-11-30",
                "effective_at": "2026-11-30",
                "source_url": f"{SOURCE_URL_BASE}/a1-f2",
                "raw_sha256": ev_sha,
            },
            {
                "person_uid": uid_f3,
                "canonical_name": "测试外援约翰逊",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "status": "REGISTERED",
                "published_at": "2026-11-30",
                "effective_at": "2026-11-30",
                "source_url": f"{SOURCE_URL_BASE}/a1-f3",
                "raw_sha256": ev_sha,
            },
        ],
    )
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-03T06:00:00Z"))
    _write_manifest(batch_dir)

    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], build_single_bundle=False)

    ledger_path = out_dir / "staging" / "club_season_roster_ledger.jsonl"
    assert ledger_path.is_file()
    ledger_rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    ledger_foreign_uids = {
        r.get("person_uid")
        for r in ledger_rows
        if r.get("organization_id") == SZ_ORG
        and r.get("season") == SEASON_2627
        and r.get("registration_type") == "FOREIGN"
        and str(r.get("status") or "").upper() == "ACTIVE"
    }
    assert {uid_f1, uid_f2, uid_f3} <= ledger_foreign_uids

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    roster = ds.tool_get_club_roster({"club": "深圳", "season": SEASON_2627}, PUBLIC_AUTH)
    active_foreign = (roster.get("active_roster") or {}).get("foreign") or []
    active_foreign_uids = {r.get("person_uid") for r in active_foreign}
    assert active_foreign_uids == {uid_f1, uid_f2, uid_f3}


# ---------------------------------------------------------------------------
# AC-264-A2: get_club_roster contract_distribution & foreign supplementation
# ---------------------------------------------------------------------------


def test_ac264_a2_get_club_roster_contract_dist_and_verified_foreign_supplement() -> None:
    files = {
        "organization_profiles.json": json.dumps({"organizations": _default_orgs()}, ensure_ascii=False).encode("utf-8"),
        "person_registry.json": json.dumps(
            {
                "persons": [
                    {"person_uid": "PERS-SYN-A2-D1", "canonical_name": "测试国内一", "current_club": "深圳", "primary_role": "PLAYER", "roles": ["PLAYER"]},
                    {"person_uid": "PERS-SYN-A2-D2", "canonical_name": "测试国内二", "current_club": "深圳", "primary_role": "PLAYER", "roles": ["PLAYER"]},
                    {"person_uid": "PERS-SYN-A2-D3", "canonical_name": "测试国内三", "current_club": "深圳", "primary_role": "PLAYER", "roles": ["PLAYER"]},
                    {"person_uid": "PERS-SYN-A2-D4", "canonical_name": "测试国内四", "current_club": "深圳", "primary_role": "PLAYER", "roles": ["PLAYER"]},
                    {"person_uid": "PERS-SYN-A2-S1", "canonical_name": "测试主教练", "current_club": "深圳", "primary_role": "HEAD_COACH", "roles": ["HEAD_COACH"]},
                    {"person_uid": "PERS-SYN-A2-F1", "canonical_name": "测试外援帕克", "current_club": "深圳", "primary_role": "PLAYER", "roles": ["PLAYER"]},
                    {"person_uid": "PERS-SYN-A2-F2", "canonical_name": "测试外援巴吉", "current_club": "深圳", "primary_role": "PLAYER", "roles": ["PLAYER"]},
                ]
            },
            ensure_ascii=False,
        ).encode("utf-8"),
        "club_season_roster_ledger.jsonl": "\n".join(
            [
                json.dumps({"person_uid": "PERS-SYN-A2-D1", "canonical_name": "测试国内一", "organization_id": SZ_ORG, "season": SEASON_2627, "registration_type": "DOMESTIC", "contract_category": "C类", "status": "ACTIVE", "movement_category": "RETAINED"}, ensure_ascii=False),
                json.dumps({"person_uid": "PERS-SYN-A2-D2", "canonical_name": "测试国内二", "organization_id": SZ_ORG, "season": SEASON_2627, "registration_type": "DOMESTIC", "contract_category": "C类", "status": "ACTIVE", "movement_category": "RETAINED"}, ensure_ascii=False),
                json.dumps({"person_uid": "PERS-SYN-A2-D3", "canonical_name": "测试国内三", "organization_id": SZ_ORG, "season": SEASON_2627, "registration_type": "DOMESTIC", "contract_category": "B类", "status": "ACTIVE", "movement_category": "RETAINED"}, ensure_ascii=False),
                json.dumps({"person_uid": "PERS-SYN-A2-D4", "canonical_name": "测试国内四", "organization_id": SZ_ORG, "season": SEASON_2627, "registration_type": "DOMESTIC", "contract_category": "A1类", "status": "ACTIVE", "movement_category": "JOINED"}, ensure_ascii=False),
                json.dumps({"person_uid": "PERS-SYN-A2-S1", "canonical_name": "测试主教练", "organization_id": SZ_ORG, "season": SEASON_2627, "registration_type": "STAFF", "role": "HEAD_COACH", "status": "ACTIVE", "movement_category": "STAFF"}, ensure_ascii=False),
                json.dumps({"person_uid": "PERS-SYN-A2-F1", "canonical_name": "测试外援帕克", "organization_id": SZ_ORG, "season": SEASON_2627, "registration_type": "FOREIGN", "contract_category": "外援", "status": "ACTIVE", "movement_category": "FOREIGN"}, ensure_ascii=False),
            ]
        ).encode("utf-8"),
        "foreign_rows.jsonl": "\n".join(
            [
                json.dumps({"person_uid": "PERS-SYN-A2-F1", "player_zh": "测试外援帕克", "club": "深圳新世纪", "organization_id": SZ_ORG, "season": SEASON_2627, "status_code": "REGISTERED", "identity_track": "VERIFIED_PERS", "published_at": "2026-11-25"}, ensure_ascii=False),
                json.dumps({"person_uid": "PERS-SYN-A2-F2", "player_zh": "测试外援巴吉", "club": "深圳新世纪", "organization_id": SZ_ORG, "season": SEASON_2627, "status_code": "REGISTERED", "identity_track": "VERIFIED_PERS", "published_at": "2026-11-30"}, ensure_ascii=False),
                json.dumps({"person_uid": None, "player_zh": "测试外援约翰逊", "club": "深圳新世纪", "organization_id": SZ_ORG, "season": SEASON_2627, "status_code": "REGISTERED", "identity_track": "UNDECIDED", "published_at": "2026-11-30"}, ensure_ascii=False),
                json.dumps({"person_uid": "PERS-SYN-A2-F4", "player_zh": "测试已取消外援", "club": "深圳新世纪", "organization_id": SZ_ORG, "season": SEASON_2627, "status_code": "CANCELLED", "identity_track": "VERIFIED_PERS", "published_at": "2026-11-30"}, ensure_ascii=False),
            ]
        ).encode("utf-8"),
    }

    ds = KnowledgeDataset._from_file_map(files)
    res = ds.tool_get_club_roster({"club": "深圳", "season": SEASON_2627}, PUBLIC_AUTH)

    dist = res.get("contract_distribution") or {}
    assert "UNKNOWN" not in dist
    assert dist.get("C类") == 2
    assert dist.get("B类") == 1
    assert dist.get("A1类") == 1
    # STAFF row must be excluded from contract_distribution
    assert sum(dist.values()) <= 5

    foreign_names = {
        str(r.get("player_zh") or r.get("canonical_name") or r.get("player_name") or "").strip()
        for r in ((res.get("active_roster") or {}).get("foreign") or [])
    }
    assert foreign_names == {"测试外援帕克", "测试外援巴吉", "测试外援约翰逊"}
    assert len((res.get("active_roster") or {}).get("foreign") or []) == 3


# ---------------------------------------------------------------------------
# AC-264-A3: role_tenures ORG-UNKNOWN + ORG-CBA-* interval deduplication
# ---------------------------------------------------------------------------


def test_ac264_a3_role_tenures_dedup_org_unknown_with_resolved_club(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_a3", observed_until="2026-12-03")
    batch_dir = tmp_path / "batch_a3"
    out_dir = tmp_path / "out_a3"
    ev_sha = _write_evidence(batch_dir, "synthetic 10y registration and current season batch")

    uid_he = "PERS-SYN-264-A3-HE"
    uid_li = "PERS-SYN-264-A3-LI"

    _write_json(batch_dir / "organization_profiles.json", {"organizations": _default_orgs()})
    _write_json(
        batch_dir / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": uid_he,
                    "canonical_name": "测试球员贺",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:8101", "link_status": "same"}],
                    "role_tenures": [
                        {
                            "organization_id": "ORG-UNKNOWN",
                            "organization_name": "北京控股",
                            "role": "PLAYER",
                            "season_start": SEASON_1718,
                            "season_end": SEASON_1718,
                        },
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳新世纪",
                            "role": "PLAYER",
                            "season_start": SEASON_1819,
                            "season_end": SEASON_2627,
                        },
                    ],
                },
                {
                    "person_uid": uid_li,
                    "canonical_name": "测试球员李",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:8102", "link_status": "same"}],
                    "role_tenures": [
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳新世纪",
                            "role": "PLAYER",
                            "season_start": SEASON_1718,
                            "season_end": SEASON_1920,
                        },
                        {
                            "organization_id": "ORG-UNKNOWN",
                            "organization_name": "北京首钢",
                            "role": "PLAYER",
                            "season_start": SEASON_2021,
                            "season_end": SEASON_2223,
                        },
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳新世纪",
                            "role": "PLAYER",
                            "season_start": SEASON_2324,
                            "season_end": SEASON_2627,
                        },
                    ],
                },
            ],
        },
    )

    csv_rows = [
        {
            "record_key": "a3-he-1718",
            "season": SEASON_1718,
            "club_id": "beikong",
            "club_official": "北京控股",
            "sequence": "1",
            "player": "测试球员贺",
            "registration_stage": "常规注册",
            "registration_method": "首次注册",
            "contract_category": "A1类",
            "contract_term_official": "2年",
            "registration_status": "注册完成",
            "source_url": f"{SOURCE_URL_BASE}/a3-he-1718",
        },
        {
            "record_key": "a3-li-2021",
            "season": SEASON_2021,
            "club_id": "beijing",
            "club_official": "北京首钢",
            "sequence": "1",
            "player": "测试球员李",
            "registration_stage": "常规注册",
            "registration_method": "转会",
            "contract_category": "C类",
            "contract_term_official": "3年",
            "registration_status": "注册完成",
            "source_url": f"{SOURCE_URL_BASE}/a3-li-2021",
        },
        {
            "record_key": "a3-li-2122",
            "season": SEASON_2122,
            "club_id": "beijing",
            "club_official": "北京首钢",
            "sequence": "1",
            "player": "测试球员李",
            "registration_stage": "常规注册",
            "registration_method": "延续合同",
            "contract_category": "C类",
            "contract_term_official": "2年",
            "registration_status": "注册完成",
            "source_url": f"{SOURCE_URL_BASE}/a3-li-2122",
        },
        {
            "record_key": "a3-li-2223",
            "season": SEASON_2223,
            "club_id": "beijing",
            "club_official": "北京首钢",
            "sequence": "1",
            "player": "测试球员李",
            "registration_stage": "常规注册",
            "registration_method": "延续合同",
            "contract_category": "C类",
            "contract_term_official": "1年",
            "registration_status": "注册完成",
            "source_url": f"{SOURCE_URL_BASE}/a3-li-2223",
        },
    ]
    _write_csv(batch_dir / "10年注册权威总表.csv", DOMESTIC_CSV_COLUMNS, csv_rows)
    _write_json(
        batch_dir / "identity_registry.json",
        {
            "schema": "cba-kb.identity-registry.v1",
            "players": [
                {"player_uid": "CBA_OFFICIAL_8101", "cba_player_id": "8101", "canonical_name": "测试球员贺"},
                {"player_uid": "CBA_OFFICIAL_8102", "cba_player_id": "8102", "canonical_name": "测试球员李"},
            ],
            "record_links": [
                {"record_key": "a3-he-1718", "player_uid": "CBA_OFFICIAL_8101", "link_status": "confirmed"},
                {"record_key": "a3-li-2021", "player_uid": "CBA_OFFICIAL_8102", "link_status": "confirmed"},
                {"record_key": "a3-li-2122", "player_uid": "CBA_OFFICIAL_8102", "link_status": "confirmed"},
                {"record_key": "a3-li-2223", "player_uid": "CBA_OFFICIAL_8102", "link_status": "confirmed"},
            ],
        },
    )
    _write_jsonl(
        batch_dir / "registration_roster.jsonl",
        [
            {
                "person_uid": uid_he,
                "canonical_name": "测试球员贺",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "D类",
                "status": "REGISTERED",
                "published_at": "2026-09-01",
                "effective_at": "2026-09-01",
                "source_url": f"{SOURCE_URL_BASE}/a3-he-2627",
                "raw_sha256": ev_sha,
            },
            {
                "person_uid": uid_li,
                "canonical_name": "测试球员李",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "status": "REGISTERED",
                "published_at": "2026-09-01",
                "effective_at": "2026-09-01",
                "source_url": f"{SOURCE_URL_BASE}/a3-li-2627",
                "raw_sha256": ev_sha,
            },
        ],
    )
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-03T06:00:00Z"))
    _write_manifest(batch_dir)

    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], build_single_bundle=False)

    reg_doc = _read_artifact_json(out_dir, "person_registry.json")
    assert reg_doc is not None
    persons_by_uid = {p["person_uid"]: p for p in reg_doc["persons"]}
    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")

    for uid, expected_hist_org in ((uid_he, BK_ORG), (uid_li, BJ_ORG)):
        reg_tenures = persons_by_uid[uid]["role_tenures"]
        assert all(t.get("organization_id") != "ORG-UNKNOWN" for t in reg_tenures)
        reg_keys = [
            (t.get("organization_id"), t.get("role"), t.get("season_start"), t.get("season_end"))
            for t in reg_tenures
        ]
        assert len(reg_keys) == len(set(reg_keys))
        assert any(t.get("organization_id") == expected_hist_org for t in reg_tenures)

        dossier = ds.tool_get_person_dossier({"person_uid": uid}, PUBLIC_AUTH)
        summary_tenures = (dossier.get("summary") or {}).get("role_tenures") or []
        assert all(t.get("organization_id") != "ORG-UNKNOWN" for t in summary_tenures)
        sum_keys = [
            (t.get("organization_id"), t.get("role"), t.get("season_start"), t.get("season_end"))
            for t in summary_tenures
        ]
        assert len(sum_keys) == len(set(sum_keys))
        assert any(t.get("organization_id") == expected_hist_org for t in summary_tenures)


# ---------------------------------------------------------------------------
# AC-264-B1_B2: Declarative contracts, 0.2.x, tar unpack, retired jerseys, 4-stage
# ---------------------------------------------------------------------------


def test_ac264_b1_b2_declarative_contracts_tar_unpack_retired_jerseys_and_4stage_receipt(tmp_path: Path) -> None:
    assert hasattr(refresh_inputs, "CONSUMABLE_DOMAIN_CONTRACTS")
    contracts = getattr(refresh_inputs, "CONSUMABLE_DOMAIN_CONTRACTS")
    assert contracts

    batch_dir = tmp_path / "batch_b1"
    out_dir = tmp_path / "out_b1"
    ev_reg = _write_evidence(batch_dir, "synthetic registration evidence for b1")
    ev_jersey = _write_evidence(batch_dir, "synthetic official retired jersey #9 notice")
    uid_p = "PERS-SYN-264-B1-P1"

    honors_payload = {
        "schema": "cba-kb.club-honors.v1",
        "generated_at": "2026-12-03T06:00:00Z",
        "clubs": {
            SZ_ORG: {
                "organization_id": SZ_ORG,
                "canonical_club_name": "深圳马可波罗",
                "championship_count": 0,
                "championships": [],
                "major_individual_awards": [],
                "retired_jerseys": [],
            }
        },
    }
    standings_payload = "\n".join(
        [
            json.dumps(
                {
                    "schema": "cba-kb.club-season-standing.v1",
                    "organization_id": SZ_ORG,
                    "season": "2024-2025",
                    "wins": 28,
                    "losses": 18,
                    "reg_rank": 7,
                    "playoff_finish": "八强",
                },
                ensure_ascii=False,
            )
        ]
    ).encode("utf-8")
    retired_sourced_payload = (
        json.dumps(
            {
                "schema": "cba-kb.retired-jersey-sourced.v1",
                "organization_id": SZ_ORG,
                "jersey_number": "9",
                "player_name": "测试传奇球星",
                "note": "2024年退役",
                "source_url": f"{SOURCE_URL_BASE}/retired-jersey-9",
                "raw_sha256": ev_jersey,
            },
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")
    future_domain_payload = (
        json.dumps({"schema": "cba-kb.future-domain.v1", "id": "fut-1", "payload": "ok"}, ensure_ascii=False) + "\n"
    ).encode("utf-8")

    _pack_shared_core(
        batch_dir,
        {
            "data/organization_profiles.json": json.dumps({"organizations": _default_orgs()}, ensure_ascii=False).encode("utf-8"),
            "data/person_registry.json": json.dumps(
                {
                    "schema": "cba-kb.person-registry.v1",
                    "persons": [{"person_uid": uid_p, "canonical_name": "测试在册球员", "primary_role": "PLAYER", "roles": ["PLAYER"], "role_tenures": []}],
                },
                ensure_ascii=False,
            ).encode("utf-8"),
            "data/club_honors.json": json.dumps(honors_payload, ensure_ascii=False).encode("utf-8"),
            "data/club_season_standings.jsonl": standings_payload,
            "data/retired_jerseys_sourced.jsonl": retired_sourced_payload,
            "data/future_domain.jsonl": future_domain_payload,
        },
    )
    _write_jsonl(
        batch_dir / "registration_roster.jsonl",
        [
            {
                "person_uid": uid_p,
                "canonical_name": "测试在册球员",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "status": "REGISTERED",
                "published_at": "2026-09-01",
                "effective_at": "2026-09-01",
                "source_url": f"{SOURCE_URL_BASE}/b1-reg",
                "raw_sha256": ev_reg,
            }
        ],
    )
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-03T06:00:00Z"))
    _write_manifest(batch_dir, contract_version="0.2.1")

    receipt = refresh_instance_shards(batch_dir, out_dir, build_single_bundle=False)

    honors_out = _read_artifact_json(out_dir, "club_honors.json")
    assert honors_out is not None
    sz_retired = ((honors_out.get("clubs") or {}).get(SZ_ORG) or {}).get("retired_jerseys") or []
    assert any(str(rj.get("jersey_number")) == "9" and rj.get("player_name") == "测试传奇球星" for rj in sz_retired)

    sz_html = (out_dir / "public_site" / "clubs" / "shenzhen" / "index.html").read_text(encoding="utf-8")
    assert "退役球衣" in sz_html and "测试传奇球星" in sz_html

    assert receipt.get("unsupported_domains") == ["future_domain.jsonl"]
    stages = receipt.get("import_stages") or {}
    for stage_name in ("SAVED_RAW", "CONTRACT_ADMITTED", "PROJECTED", "ACTIVATED"):
        assert stage_name in stages and _stage_passed(stages[stage_name]), f"stage {stage_name} not passed: {stages}"

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    assert ds.tool_get_club_roster({"club": "深圳", "season": SEASON_2627}, PUBLIC_AUTH)["active_roster"]["domestic"]


# ---------------------------------------------------------------------------
# AC-264-C1_C2: No-op business short-circuit vs revocation/deletion/unmerge
# ---------------------------------------------------------------------------


def _write_c_batch(
    batch_dir: Path,
    *,
    ts: str,
    ev_reg_text: str,
    ev_stat_text: str,
    revocations: list[dict] | None = None,
    unmerges: list[dict] | None = None,
    ev_ctrl_text: str = "",
) -> None:
    ev_reg = _write_evidence(batch_dir, ev_reg_text)
    ev_stat = _write_evidence(batch_dir, ev_stat_text)
    uid_c = "PERS-SYN-264-C1-P1"
    _write_json(batch_dir / "organization_profiles.json", {"organizations": _default_orgs()})
    _write_json(
        batch_dir / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [{"person_uid": uid_c, "canonical_name": "测试心跳球员", "primary_role": "PLAYER", "roles": ["PLAYER"], "role_tenures": []}],
        },
    )
    _write_jsonl(
        batch_dir / "registration_roster.jsonl",
        [
            {
                "person_uid": uid_c,
                "canonical_name": "测试心跳球员",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "status": "REGISTERED",
                "published_at": "2026-09-01",
                "effective_at": "2026-09-01",
                "source_url": f"{SOURCE_URL_BASE}/c1-reg",
                "raw_sha256": ev_reg,
            }
        ],
    )
    _write_jsonl(
        batch_dir / "season_stats.jsonl",
        [
            {
                "record_id": "stat-264-c1-1",
                "person_uid": uid_c,
                "player_name": "测试心跳球员",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "match_type": "常规赛",
                "games_played": 10,
                "points": 21.5,
                "rebounds": 5.0,
                "assists": 4.0,
                "source_url": f"{SOURCE_URL_BASE}/c1-stat",
                "raw_sha256": ev_stat,
                "rights": {"public_export_allowed": True},
            }
        ],
    )
    if revocations is not None:
        ev_ctrl = _write_evidence(batch_dir, ev_ctrl_text)
        rows = [{**r, "raw_sha256": ev_ctrl} for r in revocations]
        _write_jsonl(batch_dir / "public_rights_revocations.jsonl", rows)
    if unmerges is not None:
        ev_ctrl = _write_evidence(batch_dir, ev_ctrl_text)
        rows = [{**r, "raw_sha256": ev_ctrl} for r in unmerges]
        _write_jsonl(batch_dir / "identity_unmerge_ledger.jsonl", rows)
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload(ts))
    _write_manifest(batch_dir, contract_version="0.2.0")


def test_ac264_c1_c2_noop_heartbeat_short_circuit_and_revocation_non_bypass(tmp_path: Path) -> None:
    out_dir = tmp_path / "out_c"
    b1 = tmp_path / "batch_c1"
    b2 = tmp_path / "batch_c2"
    b3 = tmp_path / "batch_c3"
    b4 = tmp_path / "batch_c4"

    _write_c_batch(b1, ts="2026-12-03T06:00:00Z", ev_reg_text="c-reg-ev", ev_stat_text="c-stat-ev")
    _write_c_batch(b2, ts="2026-12-04T06:00:00Z", ev_reg_text="c-reg-ev", ev_stat_text="c-stat-ev")
    _write_c_batch(
        b3,
        ts="2026-12-04T07:00:00Z",
        ev_reg_text="c-reg-ev",
        ev_stat_text="c-stat-ev",
        ev_ctrl_text="c3-revoke-stat",
        revocations=[
            {
                "schema": "cba-kb.public-rights-revocation.v1",
                "operation_id": "revoke-264-c3-01",
                "domain": "season_stats",
                "record_id": "stat-264-c1-1",
                "organization_id": SZ_ORG,
                "channels": ["public_site", "mcp_public"],
                "operated_at": "2026-12-04T07:00:00Z",
                "source_url": f"{SOURCE_URL_BASE}/c3-revoke",
            }
        ],
    )
    _write_c_batch(
        b4,
        ts="2026-12-04T08:00:00Z",
        ev_reg_text="c-reg-ev",
        ev_stat_text="c-stat-ev",
        ev_ctrl_text="c4-unmerge",
        unmerges=[
            {
                "schema": "cba-kb.identity-unmerge.v1",
                "operation_id": "unmerge-264-c4-01",
                "external_system": "CBA_PLAYER_ID",
                "external_id": "9888",
                "person_uid": "PERS-SYN-264-C1-P1",
                "target_person_uid": "PERS-SYN-264-C1-P2",
                "operated_at": "2026-12-04T08:00:00Z",
                "source_url": f"{SOURCE_URL_BASE}/c4-unmerge",
            }
        ],
    )

    r1 = refresh_instance_shards(b1, out_dir, build_single_bundle=False)
    assert r1.get("noop_business_short_circuit") is False

    # Heartbeat-only update: short-circuit reuses projection/HTML while advancing freshness & checkpoint
    r2 = refresh_instance_shards(b2, out_dir, build_single_bundle=False)
    assert r2.get("noop_business_short_circuit") is True
    cp2 = _read_artifact_json(out_dir, "operational_checkpoint.json")
    ppv2 = _read_artifact_json(out_dir, "published_projection_view.json")
    assert cp2 is not None and cp2.get("observed_until") == "2026-12-04"
    assert (cp2.get("freshness") or {}).get("last_success_at") == "2026-12-04T06:00:00Z"
    assert (cp2.get("freshness") or {}).get("checked_at") == "2026-12-04T06:00:00Z"
    assert ppv2 is not None and ppv2.get("as_of") == "2026-12-04"
    assert (ppv2.get("freshness") or {}).get("last_success_at") == "2026-12-04T06:00:00Z"

    # Security non-bypass: adding 1 revocation must NEVER short-circuit
    r3 = refresh_instance_shards(b3, out_dir, build_single_bundle=False)
    assert r3.get("noop_business_short_circuit") is False
    ppv3 = _read_artifact_json(out_dir, "published_projection_view.json")
    assert ppv3 is not None and ppv3.get("generation_id") != ppv2.get("generation_id")
    p_html = (out_dir / "public_site" / "persons" / "pers-syn-264-c1-p1.html").read_text(encoding="utf-8")
    assert "21.5" not in p_html
    ds3 = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    mcp_stats = ds3.tool_query_stats_and_games({"person_uid": "PERS-SYN-264-C1-P1", "mode": "season_stats"}, PUBLIC_AUTH)
    assert not mcp_stats.get("records")

    # Security non-bypass: adding 1 unmerge entry on fresh output must also never short-circuit
    out_b4 = tmp_path / "out_c4"
    refresh_instance_shards(b1, out_b4, build_single_bundle=False)
    r4 = refresh_instance_shards(b4, out_b4, build_single_bundle=False)
    assert r4.get("noop_business_short_circuit") is False


# ---------------------------------------------------------------------------
# AC-264-D1_D2: Explainable Ratchet + 3 consecutive batches fixed-SHA drill
# ---------------------------------------------------------------------------


def _build_d1_batch(
    batch_dir: Path,
    *,
    include_person_b: bool,
    with_valid_reductions: bool,
) -> None:
    ev_sha = _write_evidence(batch_dir, "d1 baseline and unmerge evidence")
    persons = [
        {
            "person_uid": "PERS-SYN-264-D1-A",
            "canonical_name": "测试甲",
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "record_links": [{"record_key": "cba_player_id:9901", "link_status": "same"}],
            "role_tenures": [],
        },
        {
            "person_uid": "PERS-SYN-264-D1-C",
            "canonical_name": "测试丙",
            "primary_role": "PLAYER",
            "roles": ["PLAYER"],
            "record_links": [{"record_key": "cba_player_id:9903", "link_status": "same"}],
            "role_tenures": [],
        },
    ]
    reg_rows = [
        {
            "person_uid": "PERS-SYN-264-D1-A",
            "canonical_name": "测试甲",
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "role": "PLAYER",
            "registration_type": "DOMESTIC",
            "contract_category": "C类",
            "status": "REGISTERED",
            "published_at": "2026-09-01",
            "effective_at": "2026-09-01",
            "source_url": f"{SOURCE_URL_BASE}/d1-a",
            "raw_sha256": ev_sha,
        },
        {
            "person_uid": "PERS-SYN-264-D1-C",
            "canonical_name": "测试丙",
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "role": "PLAYER",
            "registration_type": "DOMESTIC",
            "contract_category": "C类",
            "status": "REGISTERED",
            "published_at": "2026-09-01",
            "effective_at": "2026-09-01",
            "source_url": f"{SOURCE_URL_BASE}/d1-c",
            "raw_sha256": ev_sha,
        },
    ]
    if include_person_b:
        persons.append(
            {"person_uid": "PERS-SYN-264-D1-B", "canonical_name": "测试乙", "primary_role": "PLAYER", "roles": ["PLAYER"], "role_tenures": []}
        )
        reg_rows.append(
            {
                "person_uid": "PERS-SYN-264-D1-B",
                "canonical_name": "测试乙",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "status": "REGISTERED",
                "published_at": "2026-09-01",
                "effective_at": "2026-09-01",
                "source_url": f"{SOURCE_URL_BASE}/d1-b",
                "raw_sha256": ev_sha,
            }
        )

    csv_rows = [
        {
            "record_key": "d1-csv-row-1",
            "season": SEASON_2324,
            "club_id": "shenzhen",
            "club_official": "深圳新世纪",
            "sequence": "1",
            "player": "测试甲",
            "registration_stage": "常规注册",
            "registration_method": "延续合同",
            "contract_category": "C类",
            "contract_term_official": "2年",
            "registration_status": "注册完成",
            "source_url": f"{SOURCE_URL_BASE}/d1-csv-1",
        },
        {
            "record_key": "d1-csv-row-2",
            "season": SEASON_2122,
            "club_id": "shenzhen",
            "club_official": "深圳新世纪",
            "sequence": "2",
            "player": "测试甲",
            "registration_stage": "常规注册",
            "registration_method": "延续合同",
            "contract_category": "C类",
            "contract_term_official": "3年",
            "registration_status": "注册完成",
            "source_url": f"{SOURCE_URL_BASE}/d1-csv-2",
        },
        {
            "record_key": "d1-csv-row-3",
            "season": SEASON_2324,
            "club_id": "shenzhen",
            "club_official": "深圳新世纪",
            "sequence": "3",
            "player": "测试丙",
            "registration_stage": "常规注册",
            "registration_method": "延续合同",
            "contract_category": "C类",
            "contract_term_official": "2年",
            "registration_status": "注册完成",
            "source_url": f"{SOURCE_URL_BASE}/d1-csv-3",
        },
    ]
    _write_json(batch_dir / "organization_profiles.json", {"organizations": _default_orgs()})
    _write_json(batch_dir / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    _write_jsonl(batch_dir / "registration_roster.jsonl", reg_rows)
    _write_csv(batch_dir / "10年注册权威总表.csv", DOMESTIC_CSV_COLUMNS, csv_rows)
    _write_json(
        batch_dir / "identity_registry.json",
        {
            "schema": "cba-kb.identity-registry.v1",
            "players": [
                {"player_uid": "CBA_OFFICIAL_9901", "cba_player_id": "9901", "canonical_name": "测试甲"},
                {"player_uid": "CBA_OFFICIAL_9903", "cba_player_id": "9903", "canonical_name": "测试丙"},
            ],
            "record_links": [
                {"record_key": "d1-csv-row-1", "player_uid": "CBA_OFFICIAL_9901", "link_status": "confirmed"},
                {"record_key": "d1-csv-row-2", "player_uid": "CBA_OFFICIAL_9901", "link_status": "confirmed"},
                {"record_key": "d1-csv-row-3", "player_uid": "CBA_OFFICIAL_9903", "link_status": "confirmed"},
            ],
        },
    )
    if with_valid_reductions:
        _write_jsonl(
            batch_dir / "public_rights_revocations.jsonl",
            [
                {
                    "schema": "cba-kb.public-rights-revocation.v1",
                    "operation_id": "revoke-264-d1-person-b",
                    "domain": "person",
                    "record_id": "PERS-SYN-264-D1-B",
                    "organization_id": SZ_ORG,
                    "channels": ["public_site", "mcp_public"],
                    "operated_at": "2026-12-03T08:00:00Z",
                    "source_url": f"{SOURCE_URL_BASE}/d1-revoke-b",
                    "raw_sha256": ev_sha,
                }
            ],
        )
        _write_jsonl(
            batch_dir / "identity_unmerge_ledger.jsonl",
            [
                {
                    "schema": "cba-kb.identity-unmerge.v1",
                    "operation_id": "unmerge-264-d1-row-3",
                    "external_system": "CBA_PLAYER_ID",
                    "external_id": "9903",
                    "record_key": "d1-csv-row-3",
                    "person_uid": "PERS-SYN-264-D1-C",
                    "target_person_uid": "PERS-SYN-264-D1-C-ALT",
                    "operated_at": "2026-12-03T08:00:00Z",
                    "source_url": f"{SOURCE_URL_BASE}/d1-unmerge-c",
                    "raw_sha256": ev_sha,
                }
            ],
        )
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-03T08:00:00Z"))
    _write_manifest(batch_dir, contract_version="0.2.0")


def test_ac264_d1_explainable_ratchet_and_fail_closed(tmp_path: Path) -> None:
    b_base = tmp_path / "batch_d1_base"
    out_base = tmp_path / "out_d1_base"
    _build_d1_batch(b_base, include_person_b=True, with_valid_reductions=False)
    refresh_instance_shards(b_base, out_base, build_single_bundle=False)
    base_report = _read_artifact_json(out_base, "semantic_invariant_report.json")
    assert base_report is not None
    assert base_report["counter_metrics"]["ppv_persons_count"] == 3
    assert base_report["counter_metrics"]["pre2025_bound_registration_rows"] == 3

    strict_baselines = {"ppv_persons_count": 3, "pre2025_bound_registration_rows": 3}

    # Verified reduction: 1 valid revocation + 1 valid unmerge explains actual=2 vs floor=3
    b_valid = tmp_path / "batch_d1_valid"
    out_valid = tmp_path / "out_d1_valid"
    _build_d1_batch(b_valid, include_person_b=False, with_valid_reductions=True)
    refresh_instance_shards(b_valid, out_valid, build_single_bundle=False, counter_baselines=strict_baselines)
    report_valid = _read_artifact_json(out_valid, "semantic_invariant_report.json")
    assert report_valid is not None and report_valid.get("passed") is True
    ledger = report_valid.get("explainable_ratchet_ledger")
    assert isinstance(ledger, dict)
    for metric_key in ("ppv_persons_count", "pre2025_bound_registration_rows"):
        entry = ledger.get(metric_key)
        assert isinstance(entry, dict)
        assert entry.get("actual") == 2
        assert entry.get("baseline_floor") == 3
        assert int(entry.get("verified_reduction_count") or 0) >= 1
        assert entry["actual"] + entry["verified_reduction_count"] >= entry["baseline_floor"]
        assert entry.get("reduction_reasons")

    # Unverified silent drop: must fail closed with SEMANTIC_INVARIANT_GATE_FAILED
    b_unverified = tmp_path / "batch_d1_unverified"
    out_unverified = tmp_path / "out_d1_unverified"
    _build_d1_batch(b_unverified, include_person_b=False, with_valid_reductions=False)
    with pytest.raises(ValueError, match="SEMANTIC_INVARIANT_GATE_FAILED"):
        refresh_instance_shards(b_unverified, out_unverified, build_single_bundle=False, counter_baselines=strict_baselines)


def test_ac264_d2_three_consecutive_batches_fixed_engine(tmp_path: Path) -> None:
    out_dir = tmp_path / "out_d2"
    b1 = tmp_path / "d2_b1"
    b2 = tmp_path / "d2_b2"
    b3 = tmp_path / "d2_b3"

    uid_1 = "PERS-SYN-264-D2-P1"
    uid_2 = "PERS-SYN-264-D2-F1"
    ev_1 = _write_evidence(b1, "d2 batch 1 evidence")
    ev_2 = _write_evidence(b2, "d2 batch 1 evidence")
    ev_3 = _write_evidence(b3, "d2 batch 1 evidence")
    ev_jersey = _write_evidence(b3, "d2 retired jersey 15 evidence")

    def _base_files(batch: Path, ev: str, ts: str, extra_tar: dict[str, bytes] | None = None, extra_reg: list[dict] | None = None, extra_persons: list[dict] | None = None, contract_version: str = "0.2.0") -> None:
        persons = [{"person_uid": uid_1, "canonical_name": "测试连跑球员", "primary_role": "PLAYER", "roles": ["PLAYER"], "role_tenures": []}]
        if extra_persons:
            persons.extend(extra_persons)
        reg = [
            {
                "person_uid": uid_1,
                "canonical_name": "测试连跑球员",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "status": "REGISTERED",
                "published_at": "2026-09-01",
                "effective_at": "2026-09-01",
                "source_url": f"{SOURCE_URL_BASE}/d2-p1",
                "raw_sha256": ev,
            }
        ]
        if extra_reg:
            reg.extend(extra_reg)
        _write_json(batch / "organization_profiles.json", {"organizations": _default_orgs()})
        _write_json(batch / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
        _write_jsonl(batch / "registration_roster.jsonl", reg)
        if extra_tar:
            _pack_shared_core(batch, extra_tar)
        _write_json(batch / "domain_coverage.json", _domain_coverage_payload(ts))
        _write_manifest(batch, contract_version=contract_version)

    _base_files(b1, ev_1, "2026-12-03T06:00:00Z", contract_version="0.2.0")
    _base_files(b2, ev_2, "2026-12-04T06:00:00Z", contract_version="0.2.1")
    _base_files(
        b3,
        ev_3,
        "2026-12-05T06:00:00Z",
        contract_version="0.2.1",
        extra_persons=[{"person_uid": uid_2, "canonical_name": "测试连跑外援", "primary_role": "PLAYER", "roles": ["PLAYER"], "role_tenures": []}],
        extra_reg=[
            {
                "person_uid": uid_2,
                "canonical_name": "测试连跑外援",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "status": "REGISTERED",
                "published_at": "2026-12-05",
                "effective_at": "2026-12-05",
                "source_url": f"{SOURCE_URL_BASE}/d2-f1",
                "raw_sha256": ev_3,
            }
        ],
        extra_tar={
            "data/club_honors.json": json.dumps(
                {
                    "schema": "cba-kb.club-honors.v1",
                    "clubs": {
                        SZ_ORG: {
                            "organization_id": SZ_ORG,
                            "canonical_club_name": "深圳马可波罗",
                            "championship_count": 0,
                            "championships": [],
                            "major_individual_awards": [],
                            "retired_jerseys": [],
                        }
                    },
                },
                ensure_ascii=False,
            ).encode("utf-8"),
            "data/retired_jerseys_sourced.jsonl": (
                json.dumps(
                    {
                        "schema": "cba-kb.retired-jersey-sourced.v1",
                        "organization_id": SZ_ORG,
                        "jersey_number": "15",
                        "player_name": "测试退役名宿",
                        "note": "2025年退役",
                        "source_url": f"{SOURCE_URL_BASE}/d2-jersey-15",
                        "raw_sha256": ev_jersey,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8"),
        },
    )

    r1 = refresh_instance_shards(b1, out_dir, build_single_bundle=False)
    r2 = refresh_instance_shards(b2, out_dir, build_single_bundle=False)
    r3 = refresh_instance_shards(b3, out_dir, build_single_bundle=False)

    assert r1.get("noop_business_short_circuit") is False
    assert r2.get("noop_business_short_circuit") is True
    assert r3.get("noop_business_short_circuit") is False

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    roster = ds.tool_get_club_roster({"club": "深圳", "season": SEASON_2627}, PUBLIC_AUTH)
    assert {r.get("person_uid") for r in (roster.get("active_roster") or {}).get("foreign") or []} == {uid_2}
    honors_out = _read_artifact_json(out_dir, "club_honors.json")
    assert honors_out is not None
    assert any(
        str(rj.get("jersey_number")) == "15"
        for rj in ((honors_out.get("clubs") or {}).get(SZ_ORG) or {}).get("retired_jerseys") or []
    )
