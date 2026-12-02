"""REQ-261 (v2.6.1) Stage A frozen acceptance tests (pure synthetic, cleanroom).

Covers Modules A (A1-A5), B (B1-B3), and C (C1-C6) with 9 differential falsification groups.
Zero private data, zero real credentials, zero external network calls.
"""
from __future__ import annotations

import ast
from collections.abc import Mapping
import csv
import hashlib
import html as html_lib
import inspect
import io
import json
from pathlib import Path
import re
import tarfile

import pytest

from cba_kb import canonical_projection, static_site_builder
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_tools import KnowledgeDataset

GD_ORG = "ORG-CBA-GUANGDONG"
SZ_ORG = "ORG-CBA-SHENZHEN"
BJ_ORG = "ORG-CBA-BEIJING"
BK_ORG = "ORG-CBA-BEIKONG"
LN_ORG = "ORG-CBA-LIAONING"
GS_ORG = "ORG-CBA-GUANGSHA"
BAYI_ORG = "ORG-CBA-BAYI"

SEASON_1718 = "2017-2018"
SEASON_2324 = "2023-2024"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

SOURCE_URL_A = "https://records.req261.test/official/source-a"
SOURCE_URL_B = "https://records.req261.test/official/source-b"
PUBLIC_AUTH = AuthContext("public", "test", "test:public", True)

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


def _all_public_html_visible_text(out_dir: Path) -> str:
    site = out_dir / "public_site"
    chunks: list[str] = []
    for p in sorted(site.rglob("*.html")):
        raw = p.read_text(encoding="utf-8")
        no_script = re.sub(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", " ", raw, flags=re.I | re.S)
        chunks.append(html_lib.unescape(re.sub(r"<[^>]+>", " ", no_script)))
    return "\n".join(chunks)


def _default_orgs() -> list[dict]:
    return [
        {
            "organization_id": GD_ORG,
            "canonical_name": "广东东阳光",
            "short_name": "广东",
            "aliases": ["广东宏远", "广东华南虎"],
            "cba_team_id": "29124",
            "seasons": [SEASON_1718, SEASON_2324, SEASON_2526, SEASON_2627],
        },
        {
            "organization_id": SZ_ORG,
            "canonical_name": "深圳马可波罗",
            "short_name": "深圳",
            "aliases": ["深圳新世纪", "深圳烈豹"],
            "cba_team_id": "29131",
            "seasons": [SEASON_1718, SEASON_2324, SEASON_2526, SEASON_2627],
        },
        {
            "organization_id": BJ_ORG,
            "canonical_name": "北京北汽",
            "short_name": "北京首钢",
            "aliases": ["北京首钢", "首钢"],
            "cba_team_id": "29121",
            "seasons": [SEASON_2526, SEASON_2627],
        },
        {
            "organization_id": BK_ORG,
            "canonical_name": "北京控股",
            "short_name": "北控",
            "aliases": ["北京北控", "紫禁勇士"],
            "cba_team_id": "29122",
            "seasons": [SEASON_2526, SEASON_2627],
        },
        {
            "organization_id": LN_ORG,
            "canonical_name": "辽宁本钢",
            "short_name": "辽宁",
            "aliases": ["辽宁沈阳三生", "辽宁飞豹"],
            "cba_team_id": "29126",
            "seasons": [SEASON_2526, SEASON_2627],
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
            "organization_id": BAYI_ORG,
            "canonical_name": "八一富邦",
            "short_name": "八一",
            "aliases": ["八一南昌", "八一双鹿"],
            "status": "HISTORICAL_DISSOLVED",
            "seasons": [SEASON_1718],
        },
    ]


def _init_seed(root: Path, release_id: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {"release_id": release_id, "observed_until": "2026-11-30", "schema_version": "2.6.1"},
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


def _v078_reg_row(
    *,
    canonical_name: str,
    organization_id: str,
    season: str,
    role: str = "PLAYER",
    registration_type: str = "DOMESTIC",
    person_uid: str | None = None,
    provider_player_id: str | None = None,
    contract_category: str = "",
    contract_expires_on: str | None = None,
    contract_term_raw: str = "",
    registration_stage: str = "常规注册",
    registration_method: str = "延续",
    registration_status_raw: str = "注册完成",
    former_club_raw: str = "",
    notice_deadline_raw: str = "",
    remarks: str = "",
    published_at: str = "2026-08-31",
    source_url: str = SOURCE_URL_A,
    evidence_sha256: str = "",
    field_states: dict[str, str] | None = None,
) -> dict:
    """Build a synthetic row matching the exact v0.7.8/v0.7.9 registration JSONL schema."""
    default_states = {
        "contract_category": "PRESENT" if contract_category else "OBSERVED_EMPTY",
        "contract_expires_on": "PRESENT" if contract_expires_on else "OBSERVED_EMPTY",
        "contract_term_raw": "PRESENT" if contract_term_raw else "OBSERVED_EMPTY",
        "former_club_raw": "PRESENT" if former_club_raw else "OBSERVED_EMPTY",
        "notice_deadline_raw": "PRESENT" if notice_deadline_raw else "OBSERVED_EMPTY",
        "registration_method": "PRESENT" if registration_method else "OBSERVED_EMPTY",
        "registration_stage": "PRESENT" if registration_stage else "OBSERVED_EMPTY",
        "registration_status_raw": "PRESENT" if registration_status_raw else "OBSERVED_EMPTY",
        "remarks": "PRESENT" if remarks else "OBSERVED_EMPTY",
    }
    if field_states:
        default_states.update(field_states)
    return {
        "birth_date": None,
        "canonical_name": canonical_name,
        "contract_category": contract_category,
        "contract_expires_on": contract_expires_on,
        "contract_term_raw": contract_term_raw,
        "current_snapshot_evidence": [evidence_sha256] if evidence_sha256 else [],
        "field_states": default_states,
        "former_club_raw": former_club_raw,
        "identity_confidence_tier": "OFFICIAL_ID" if person_uid else "UNDECIDED",
        "identity_evidence_sha256": evidence_sha256,
        "notice_deadline_raw": notice_deadline_raw,
        "organization_id": organization_id,
        "person_uid": person_uid,
        "provider_player_id": provider_player_id,
        "published_at": published_at,
        "raw_sha256": evidence_sha256,
        "registration_method": registration_method,
        "registration_stage": registration_stage,
        "registration_status_raw": registration_status_raw,
        "registration_type": registration_type,
        "remarks": remarks,
        "role": role,
        "season": season,
        "source_url": source_url,
    }


# ---------------------------------------------------------------------------
# AC-261-A1: No cross-source fake contract splicing + conflict drawer output
# ---------------------------------------------------------------------------


def test_ac261_a1_no_cross_source_fake_contract_splicing_and_conflicts() -> None:
    """OBSERVED_EMPTY or disagreeing contract rows must NEVER splice fake contracts across sources."""
    # Case 1: Source A has contract_expires_on=2027-07-31 & OBSERVED_EMPTY category;
    # Source B has contract_category="C类" & different expiry 2028-07-31.
    row_a = {
        "record_key": "src-a-1",
        "organization_id": SZ_ORG,
        "season": SEASON_2526,
        "player": "测试球员甲",
        "person_uid": "PERS-a26100000001",
        "status_code": "REGISTERED",
        "registration_status": "注册完成",
        "contract_category": "",
        "contract_expires_on": "2027-07-31",
        "contract_term_raw": "2027-07-31",
        "field_states": {"contract_category": "OBSERVED_EMPTY", "contract_expires_on": "PRESENT"},
        "published_at": "2025-09-01",
        "source_url": SOURCE_URL_A,
        "collector_registration": True,
    }
    row_b = {
        "record_key": "src-b-1",
        "organization_id": SZ_ORG,
        "season": SEASON_2526,
        "player": "测试球员甲",
        "person_uid": "PERS-a26100000001",
        "status_code": "REGISTERED",
        "registration_status": "注册完成",
        "contract_category": "C类",
        "contract_expires_on": "2028-07-31",
        "contract_term_raw": "2028-07-31",
        "field_states": {"contract_category": "PRESENT", "contract_expires_on": "PRESENT"},
        "published_at": "2025-09-01",
        "source_url": SOURCE_URL_B,
        "collector_registration": False,
    }
    deduped, _absorbed, conflicts = canonical_projection.deduplicate_cross_source_domestic_rows([row_a, row_b])
    assert len(deduped) == 1
    winner = deduped[0]
    # Must NEVER splice Source B's "C类" onto Source A's "2027-07-31" (a fake contract that never existed)
    assert not (
        winner.get("contract_expires_on") == "2027-07-31" and winner.get("contract_category") == "C类"
    ), "Cross-source splicing produced a fake contract combining Source A expiry with Source B category"
    assert len(conflicts) >= 1, "Disagreeing contract fields must be recorded in conflicts"
    # Winner must also surface field_conflicts for the verification drawer
    winner_conflicts = winner.get("field_conflicts") or []
    assert len(winner_conflicts) >= 1, "Winner row must expose field_conflicts for drawer display"

    # Case 2: Source A has OBSERVED_EMPTY category & 2027-07-31; Source B has same expiry 2027-07-31 & C类.
    # Because Source A is OBSERVED_EMPTY (cell physically blank, NOT SOURCE_COLUMN_ABSENT),
    # Source B must NOT silently overwrite Source A's OBSERVED_EMPTY without conflict tracking.
    row_a_blank = dict(row_a, record_key="src-a-blank", contract_category="", field_states={"contract_category": "OBSERVED_EMPTY"})
    row_b_same_exp = dict(row_b, record_key="src-b-same", contract_expires_on="2027-07-31", contract_term_raw="2027-07-31")
    deduped_blank, _, conflicts_blank = canonical_projection.deduplicate_cross_source_domestic_rows(
        [row_a_blank, row_b_same_exp]
    )
    assert len(deduped_blank) == 1
    w_blank = deduped_blank[0]
    if w_blank.get("source_url") == SOURCE_URL_A:
        assert w_blank.get("contract_category") != "C类", (
            "OBSERVED_EMPTY cell in winner must not be silently spliced from challenger"
        )
        assert len(conflicts_blank) >= 1 or len(w_blank.get("field_conflicts") or []) >= 1

    # Case 3: Only when strictly same event AND winner has SOURCE_COLUMN_ABSENT may safe backfill happen
    row_a_absent = dict(
        row_a,
        record_key="src-a-absent",
        contract_category="",
        field_states={"contract_category": "SOURCE_COLUMN_ABSENT", "contract_expires_on": "PRESENT"},
    )
    deduped_ok, _, conflicts_ok = canonical_projection.deduplicate_cross_source_domestic_rows(
        [row_a_absent, row_b_same_exp]
    )
    assert len(deduped_ok) == 1
    assert deduped_ok[0].get("contract_category") == "C类"
    assert deduped_ok[0].get("contract_expires_on") == "2027-07-31"
    assert conflicts_ok == []


# ---------------------------------------------------------------------------
# AC-261-A2: Same-season same-status multi-timestamp timeline retention
# ---------------------------------------------------------------------------


def test_ac261_a2_same_season_same_status_multi_timestamp_timeline_retained() -> None:
    """2025-08-15 REGISTERED -> 2025-09-20 CANCELLED -> 2025-10-12 REGISTERED must retain all 3 rows."""
    uid = "PERS-a26100000002"
    rows = [
        {
            "record_key": "ev-1",
            "organization_id": GD_ORG,
            "season": SEASON_2526,
            "player": "测试球员乙",
            "person_uid": uid,
            "status_code": "REGISTERED",
            "registration_status": "注册完成",
            "contract_category": "C类",
            "contract_expires_on": "2026-07-31",
            "published_at": "2025-08-15",
            "source_url": f"{SOURCE_URL_A}/1",
        },
        {
            "record_key": "ev-2",
            "organization_id": GD_ORG,
            "season": SEASON_2526,
            "player": "测试球员乙",
            "person_uid": uid,
            "status_code": "CANCELLED",
            "registration_status": "取消注册",
            "contract_category": "C类",
            "contract_expires_on": "2026-07-31",
            "published_at": "2025-09-20",
            "source_url": f"{SOURCE_URL_A}/2",
        },
        {
            "record_key": "ev-3",
            "organization_id": GD_ORG,
            "season": SEASON_2526,
            "player": "测试球员乙",
            "person_uid": uid,
            "status_code": "REGISTERED",
            "registration_status": "注册完成",
            "contract_category": "D类",
            "contract_expires_on": "2027-07-31",
            "published_at": "2025-10-12",
            "source_url": f"{SOURCE_URL_A}/3",
        },
    ]
    deduped, _absorbed, _conflicts = canonical_projection.deduplicate_cross_source_domestic_rows(rows)
    assert len(deduped) == 3, (
        f"Expected all 3 temporal registration events retained, got {len(deduped)}"
    )
    dates = {r.get("published_at") for r in deduped}
    assert dates == {"2025-08-15", "2025-09-20", "2025-10-12"}


# ---------------------------------------------------------------------------
# AC-261-A3: ISO date ordering replaces string len() sorting
# ---------------------------------------------------------------------------


def test_ac261_a3_iso_date_ordering_replaces_string_length() -> None:
    """published_at='2025-10-02' (len 10) must beat '2025-8-9 (archived)' (len 19)."""
    uid = "PERS-a26100000003"
    older_longer = {
        "record_key": "date-old",
        "organization_id": SZ_ORG,
        "season": SEASON_2526,
        "player": "测试球员丙",
        "person_uid": uid,
        "status_code": "REGISTERED",
        "registration_status": "注册完成",
        "contract_category": "B类",
        "contract_expires_on": "2027-07-31",
        "contract_term_raw": "2027-07-31",
        "published_at": "2025-8-9 (archived)",
        "source_url": SOURCE_URL_B,
        "collector_registration": True,
    }
    newer_shorter = {
        "record_key": "date-new",
        "organization_id": SZ_ORG,
        "season": SEASON_2526,
        "player": "测试球员丙",
        "person_uid": uid,
        "status_code": "REGISTERED",
        "registration_status": "注册完成",
        "contract_category": "B类",
        "contract_expires_on": "2027-07-31",
        "contract_term_raw": "2027-07-31",
        "published_at": "2025-10-02",
        "source_url": SOURCE_URL_A,
        "collector_registration": True,
    }
    # Force same-event comparison via identical contract atom; newer real ISO date must win
    deduped, _absorbed, _conflicts = canonical_projection.deduplicate_cross_source_domestic_rows(
        [older_longer, newer_shorter]
    )
    assert len(deduped) >= 1
    # Latest/winning row must be 2025-10-02 (either single deduped winner or first/latest ranked)
    winner = deduped[0] if len(deduped) == 1 else next(r for r in deduped if r.get("is_current_active") or r.get("published_at") == "2025-10-02")
    assert winner.get("published_at") == "2025-10-02", (
        f"Expected newer ISO date '2025-10-02' to beat longer legacy string, got {winner.get('published_at')!r}"
    )
    assert winner.get("source_url") == SOURCE_URL_A


# ---------------------------------------------------------------------------
# AC-261-A4: SOURCE_COLUMN_ABSENT institutional era boundary
# ---------------------------------------------------------------------------


def test_ac261_a4_source_column_absent_institutional_era_boundary() -> None:
    """2017-2018 domestic SOURCE_COLUMN_ABSENT -> '当季制度未设'; non-era -> '来源未提供此列'."""
    # Direct helper check with institutional era awareness
    sig = inspect.signature(canonical_projection.null_state_display)
    assert "season" in sig.parameters or hasattr(canonical_projection, "null_state_display_for_field"), (
        "canonical_projection must support season/era-scoped SOURCE_COLUMN_ABSENT rendering"
    )
    if "season" in sig.parameters:
        era_label = canonical_projection.null_state_display(
            "SOURCE_COLUMN_ABSENT", season=SEASON_1718, field_name="contract_category"
        )
        non_era_label = canonical_projection.null_state_display(
            "SOURCE_COLUMN_ABSENT", season=SEASON_2526, field_name="contract_category"
        )
    else:
        era_label = canonical_projection.null_state_display_for_field(
            "SOURCE_COLUMN_ABSENT", season=SEASON_1718, field_name="contract_category"
        )
        non_era_label = canonical_projection.null_state_display_for_field(
            "SOURCE_COLUMN_ABSENT", season=SEASON_2526, field_name="contract_category"
        )
    assert era_label == "当季制度未设", f"2017-2018 domestic contract_category must render '当季制度未设', got {era_label!r}"
    assert non_era_label == "来源未提供此列", (
        f"2025-2026 SOURCE_COLUMN_ABSENT outside institutional era must render '来源未提供此列', got {non_era_label!r}"
    )


# ---------------------------------------------------------------------------
# AC-261-A5: unresolved_registrations.jsonl UNDECIDED intake & 100% ledger
# ---------------------------------------------------------------------------


def test_ac261_a5_unresolved_registrations_undecided_full_accounting(tmp_path: Path) -> None:
    """Sibling unresolved_registrations.jsonl must illuminate outside clubs with 0 orphan PERS-* and 100% ledger."""
    seed_dir = _init_seed(tmp_path / "seed_a5", "seed-a5")
    batch_dir = tmp_path / "batch_a5"
    out_dir = tmp_path / "out_a5"

    ev_reg = _write_evidence(batch_dir, "official registration roster evidence 2026-2027")
    ev_unres = _write_evidence(batch_dir, "official unresolved registrations evidence 2026-2027")

    verified_uid = "PERS-a26100000010"
    _write_json(
        seed_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": verified_uid,
                    "canonical_name": "已核验球员丁",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "广东东阳光",
                    "current_organization_id": GD_ORG,
                }
            ]
        },
    )

    # Historical CSV contains an overlapping row for 深圳新世纪 player "重合球员戊"
    _write_csv(
        seed_dir / "historical_domestic_registrations.csv",
        DOMESTIC_CSV_COLUMNS,
        [
            {
                "record_key": "hist-overlap-1",
                "season": SEASON_2526,
                "club_id": "shenzhen_xinshiji",
                "club_official": "深圳新世纪",
                "sequence": "1",
                "player": "重合球员戊",
                "registration_stage": "常规注册",
                "registration_method": "延续",
                "contract_category": "C类",
                "contract_term_official": "2027年7月31日",
                "former_club": "/",
                "notice_deadline": "",
                "registration_status": "注册完成",
                "remarks": "",
                "source_file_id": "hist-csv-1",
                "source_url": SOURCE_URL_A,
                "source_page": "1",
                "source_type": "official_csv",
                "extraction_method": "table",
                "verification_level": "L1",
                "observed_until": "2026-11-30",
                "coverage_status": "COMPLETE",
            }
        ],
    )

    # registration_roster.jsonl (strong identity)
    _write_jsonl(
        batch_dir / "registration_roster.jsonl",
        [
            _v078_reg_row(
                canonical_name="已核验球员丁",
                organization_id=GD_ORG,
                season=SEASON_2627,
                role="PLAYER",
                registration_type="DOMESTIC",
                person_uid=verified_uid,
                provider_player_id="990001",
                contract_category="D类",
                contract_expires_on="2028-07-31",
                contract_term_raw="2028-07-31",
                published_at="2026-08-30",
                evidence_sha256=ev_reg,
            )
        ],
    )

    # unresolved_registrations.jsonl (sibling file: 1 overlap + 1 LN head coach + 1 GS assistant + 1 LN foreigner)
    _write_jsonl(
        batch_dir / "unresolved_registrations.jsonl",
        [
            _v078_reg_row(
                canonical_name="重合球员戊",
                organization_id=SZ_ORG,
                season=SEASON_2526,
                role="PLAYER",
                registration_type="DOMESTIC",
                person_uid=None,
                contract_category="C类",
                contract_expires_on="2027-07-31",
                contract_term_raw="2027-07-31",
                published_at="2025-08-31",
                evidence_sha256=ev_unres,
            ),
            _v078_reg_row(
                canonical_name="辽篮未决主帅",
                organization_id=LN_ORG,
                season=SEASON_2627,
                role="HEAD_COACH",
                registration_type="COACH",
                person_uid=None,
                registration_status_raw="注册完成",
                published_at="2026-09-01",
                evidence_sha256=ev_unres,
            ),
            _v078_reg_row(
                canonical_name="广厦未决助教",
                organization_id=GS_ORG,
                season=SEASON_2627,
                role="ASSISTANT_COACH",
                registration_type="COACH",
                person_uid=None,
                registration_status_raw="注册完成",
                published_at="2026-09-01",
                evidence_sha256=ev_unres,
            ),
            _v078_reg_row(
                canonical_name="辽篮阶段外援",
                organization_id=LN_ORG,
                season=SEASON_2627,
                role="PLAYER",
                registration_type="FOREIGN",
                person_uid=None,
                registration_status_raw="注册完成",
                published_at="2026-10-01",
                evidence_sha256=ev_unres,
            ),
        ],
    )
    _write_manifest(batch_dir)

    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # 1. Outside club HTML must contain net-new coaches & stage foreign player as plain text
    ln_html = (out_dir / "public_site" / "clubs" / "org-cba-liaoning.html").read_text(encoding="utf-8")
    gs_html = (out_dir / "public_site" / "clubs" / "org-cba-guangsha.html").read_text(encoding="utf-8")
    assert "辽篮未决主帅" in ln_html, "UNDECIDED outside-club head coach must appear on Liaoning club page"
    assert "辽篮阶段外援" in ln_html, "UNDECIDED outside-club foreign player must appear on Liaoning club page"
    assert "广厦未决助教" in gs_html, "UNDECIDED outside-club assistant coach must appear on Guangsha club page"

    # 2. Zero guessed PERS-* orphan person pages for UNDECIDED names
    persons_dir = out_dir / "public_site" / "persons"
    for undecided_name in ("辽篮未决主帅", "广厦未决助教", "辽篮阶段外援", "重合球员戊"):
        if persons_dir.is_dir():
            guessed = [p for p in persons_dir.glob("*.html") if undecided_name in p.read_text(encoding="utf-8")]
            assert len(guessed) == 0, f"UNDECIDED name {undecided_name!r} must NOT generate a guessed person page"
        assert not re.search(rf'<a\s+href="[^"]*persons/[^"]*">[^<]*{re.escape(undecided_name)}', ln_html + gs_html)

    # 3. Bidirectional 100% lineage accounting ledger conservation
    ledger = _read_artifact_json(out_dir, "lineage_accounting_ledger.json")
    assert ledger is not None
    summary = ledger.get("summary") or {}
    assert summary.get("unaccounted_inputs") == 0
    assert summary.get("orphan_outputs") == 0
    dispositions = summary.get("disposition_counts") or {}
    assert int(dispositions.get("ABSORBED_SAME_EVENT") or 0) >= 1, (
        "Overlapping unresolved_registrations row must be accounted under ABSORBED_SAME_EVENT"
    )


# ---------------------------------------------------------------------------
# AC-261-B: Unified ClubRegistry (6 classes + ambiguity refusal + search fix)
# ---------------------------------------------------------------------------


def test_ac261_b_unified_club_registry_strict_ambiguous_and_search_correction() -> None:
    """Single ClubRegistry enforces strict ingestion, hard AMBIGUOUS refusal, and search-layer typo/pinyin fix."""
    from cba_kb.club_registry import ClubRegistry

    reg = ClubRegistry()

    # 1. Strict mode: all 6 classes (legal full, city short, mascot, season sponsor, predecessor)
    assert reg.resolve_strict("广东宏远篮球俱乐部").organization_id == GD_ORG
    assert reg.resolve_strict("深圳").organization_id == SZ_ORG
    assert reg.resolve_strict("深圳烈豹").organization_id == SZ_ORG
    assert reg.resolve_strict("东莞银行", season="2018-2019").organization_id == GD_ORG
    assert reg.resolve_strict("广东昊铂", season="2023-2024").organization_id == GD_ORG
    assert reg.resolve_strict("东莞新世纪").organization_id == SZ_ORG
    assert reg.resolve_strict("八一双鹿").organization_id == BAYI_ORG

    # 2. Strict mode rejects bidirectional substring noise & typos
    noise = reg.resolve_strict("广东路体育馆观众席")
    assert noise.status != "RESOLVED" and noise.organization_id is None, (
        "Strict mode must reject non-club noise containing club substring"
    )
    typo_strict = reg.resolve_strict("深圳猎豹")
    assert typo_strict.status != "RESOLVED" and typo_strict.organization_id is None, (
        "Strict ingestion mode must NEVER silently absorb typo '深圳猎豹'"
    )

    # 3. Hard AMBIGUOUS refusal for bare '北京' in both strict and search modes
    for mode_name, res in [("strict", reg.resolve_strict("北京")), ("search", reg.resolve_search("北京"))]:
        assert res.status == "AMBIGUOUS", f"Bare '北京' must return AMBIGUOUS in {mode_name} mode, got {res.status!r}"
        assert res.organization_id is None
        cand_ids = {c["organization_id"] if isinstance(c, Mapping) else getattr(c, "organization_id", None) for c in res.candidates}
        assert {BJ_ORG, BK_ORG}.issubset(cand_ids), f"AMBIGUOUS '北京' must list both Beijing clubs, got {cand_ids}"

    # 4. Search mode: typo '深圳猎豹' & static pinyin resolve to ORG-CBA-SHENZHEN with explicit correction notice
    typo_search = reg.resolve_search("深圳猎豹")
    assert typo_search.status == "RESOLVED"
    assert typo_search.organization_id == SZ_ORG
    assert typo_search.correction_notice, "Search-layer typo resolution must return an explicit correction notice"
    assert "烈豹" in typo_search.correction_notice or "深圳" in typo_search.correction_notice

    pinyin_search = reg.resolve_search("shenzhen")
    assert pinyin_search.status == "RESOLVED"
    assert pinyin_search.organization_id == SZ_ORG


# ---------------------------------------------------------------------------
# AC-261-C1/C2: True single projection, no .replace() masks, 0 English enums
# ---------------------------------------------------------------------------


def test_ac261_c1_c2_true_single_projection_no_replace_masks_zero_english_enums(tmp_path: Path) -> None:
    """_normalize_public_html has no enum .replace() masks; HTML & MCP emit Chinese discrepancy labels with 0 raw enums."""
    # 1. Source/AST check: _normalize_public_html must NOT contain trailing .replace() masks for internal enums
    src_text = inspect.getsource(static_site_builder._normalize_public_html)
    tree = ast.parse(src_text)
    forbidden_replace_targets = {"OBSERVED_EMPTY", "overall_verification_status", "overall_verification_status:", "NEEDS_SOURCE"}
    found_masks: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "replace":
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                if node.args[0].value in forbidden_replace_targets:
                    found_masks.append(node.args[0].value)
    assert found_masks == [], f"_normalize_public_html still contains forbidden trailing .replace() masks: {found_masks}"

    # 2. End-to-end HTML + MCP consistency with LEAGUE_VS_CLUB_ROLE_DISCREPANCY & CHRONICLER role
    seed_dir = _init_seed(tmp_path / "seed_c12", "seed-c12")
    batch_dir = tmp_path / "batch_c12"
    out_dir = tmp_path / "out_c12"
    ev = _write_evidence(batch_dir, "coach discrepancy evidence")

    coach_uid = "PERS-a26100000020"
    chronicler_uid = "PERS-a26100000021"
    _write_json(
        seed_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": coach_uid,
                    "canonical_name": "测试教练己",
                    "primary_role": "HEAD_COACH",
                    "roles": ["HEAD_COACH", "ASSISTANT_COACH"],
                    "current_club": "深圳马可波罗",
                    "current_organization_id": SZ_ORG,
                },
                {
                    "person_uid": chronicler_uid,
                    "canonical_name": "测试编年史官庚",
                    "primary_role": "CHRONICLER",
                    "roles": ["CHRONICLER"],
                    "current_club": "深圳马可波罗",
                    "current_organization_id": SZ_ORG,
                },
            ]
        },
    )
    _write_json(
        seed_dir / "coach_role_facets.json",
        {
            "facets": [
                {
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "person_uid": coach_uid,
                    "person_name": "测试教练己",
                    "league_listed_role": "ASSISTANT_COACH",
                    "club_appointed_role": "HEAD_COACH",
                    "gameday_acting_role": "OBSERVED_EMPTY",
                    "has_institutional_discrepancy": True,
                    "discrepancy_code": "LEAGUE_VS_CLUB_ROLE_DISCREPANCY",
                    "discrepancy_explanation": "联赛注册为助理教练，俱乐部任命为主教练。",
                }
            ]
        },
    )
    _write_jsonl(
        batch_dir / "registration_roster.jsonl",
        [
            _v078_reg_row(
                canonical_name="测试教练己",
                organization_id=SZ_ORG,
                season=SEASON_2627,
                role="ASSISTANT_COACH",
                registration_type="COACH",
                person_uid=coach_uid,
                provider_player_id="990020",
                evidence_sha256=ev,
            )
        ],
    )
    _write_manifest(batch_dir)

    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # Check public HTML visible text
    visible_html = _all_public_html_visible_text(out_dir)
    assert "联赛注册与俱乐部任命口径差异" in visible_html, (
        "Public HTML must render Chinese discrepancy label '联赛注册与俱乐部任命口径差异'"
    )
    forbidden_public_enums = (
        "LEAGUE_VS_CLUB_ROLE_DISCREPANCY",
        "OBSERVED_EMPTY",
        "SOURCE_COLUMN_ABSENT",
        "NEEDS_SOURCE",
        "HEAD_COACH",
        "ASSISTANT_COACH",
        "CHRONICLER",
    )
    for token in forbidden_public_enums:
        assert token not in visible_html, f"Raw English enum token {token!r} leaked into public HTML"

    # Check public MCP from the same PublishedProjectionView
    ds = KnowledgeDataset.load_from_shards(out_dir / "shards")
    club_resp = ds.tool_get_club_roster({"club": "深圳", "season": SEASON_2627}, PUBLIC_AUTH)
    resp_text = json.dumps(club_resp, ensure_ascii=False)
    assert "联赛注册与俱乐部任命口径差异" in resp_text, (
        "Public MCP club roster must emit Chinese discrepancy label '联赛注册与俱乐部任命口径差异'"
    )
    # Public markdown/display text in MCP must also be free of raw discrepancy/empty enum codes
    md_text = str(club_resp.get("markdown") or club_resp.get("summary_markdown") or "")
    for token in ("LEAGUE_VS_CLUB_ROLE_DISCREPANCY", "OBSERVED_EMPTY", "NEEDS_SOURCE"):
        assert token not in md_text, f"Raw enum token {token!r} leaked into public MCP markdown"


# ---------------------------------------------------------------------------
# AC-261-C3: CSV column-bleed validator intercepts malformed contract term
# ---------------------------------------------------------------------------


def test_ac261_c3_csv_column_bleed_validator_intercepts_malformed_term(tmp_path: Path) -> None:
    """Column bleed like contract_term_official='1年6个月+1年（俱乐部选项）浙江广厦' + former_club='' must be flagged."""
    seed_dir = _init_seed(tmp_path / "seed_c3", "seed-c3")
    batch_dir = tmp_path / "batch_c3"
    out_dir = tmp_path / "out_c3"
    ev = _write_evidence(batch_dir, "column bleed test batch")

    _write_csv(
        seed_dir / "historical_domestic_registrations.csv",
        DOMESTIC_CSV_COLUMNS,
        [
            {
                "record_key": "bleed-2324-1",
                "season": SEASON_2324,
                "club_id": "shenzhen_xinshiji",
                "club_official": "深圳新世纪",
                "sequence": "9",
                "player": "测试串味球员辛",
                "registration_stage": "常规注册",
                "registration_method": "转会",
                "contract_category": "C类",
                "contract_term_official": "1年6个月+1年（俱乐部选项）浙江广厦",
                "former_club": "",
                "notice_deadline": "",
                "registration_status": "注册完成",
                "remarks": "",
                "source_file_id": "hist-csv-bleed",
                "source_url": SOURCE_URL_A,
                "source_page": "3",
                "source_type": "official_csv",
                "extraction_method": "table",
                "verification_level": "L1",
                "observed_until": "2026-11-30",
                "coverage_status": "COMPLETE",
            }
        ],
    )
    _write_jsonl(batch_dir / "registration_roster.jsonl", [])
    _write_manifest(batch_dir)

    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    sz_html = (out_dir / "public_site" / "clubs" / "org-cba-shenzhen.html").read_text(encoding="utf-8")
    assert "原表格式异常待核" in sz_html, (
        "Column-bleed CSV row must be intercepted and rendered as '原表格式异常待核'"
    )

    # Structured projection / canonical state must carry FORMAT_ANOMALY_PENDING_CHECK
    ppv = _read_artifact_json(out_dir, "published_projection_view.json")
    facts = _read_artifact_json(out_dir, "canonical_facts.json")
    combined_json = json.dumps({"ppv": ppv, "facts": facts}, ensure_ascii=False)
    assert "FORMAT_ANOMALY_PENDING_CHECK" in combined_json, (
        "Structured projection/facts must tag column-bleed row with FORMAT_ANOMALY_PENDING_CHECK"
    )


# ---------------------------------------------------------------------------
# AC-261-C4/C5/C6: Memory indexes, runs.jsonl freshness, demand_ledger writes
# ---------------------------------------------------------------------------


def test_ac261_c4_c5_c6_memory_indexes_runs_freshness_and_demand_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify KnowledgeDataset pre-built indexes, runs.jsonl freshness/stale notice, and demand_ledger writes."""
    seed_dir = _init_seed(tmp_path / "seed_c456", "seed-c456")
    batch_dir = tmp_path / "batch_c456"
    out_dir = tmp_path / "out_c456"
    ev = _write_evidence(batch_dir, "freshness and index test")

    p_uid = "PERS-a26100000030"
    _write_json(
        seed_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": p_uid,
                    "canonical_name": "测试索引球员壬",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "广东东阳光",
                    "current_organization_id": GD_ORG,
                }
            ]
        },
    )
    _write_jsonl(
        batch_dir / "registration_roster.jsonl",
        [
            _v078_reg_row(
                canonical_name="测试索引球员壬",
                organization_id=GD_ORG,
                season=SEASON_2627,
                person_uid=p_uid,
                provider_player_id="990030",
                contract_category="C类",
                contract_expires_on="2028-07-31",
                contract_term_raw="2028-07-31",
                evidence_sha256=ev,
            )
        ],
    )
    # runs.jsonl matching v0.7.8 + v0.7.9 health keys showing stale/failing upstream source
    _write_jsonl(
        batch_dir / "runs.jsonl",
        [
            {
                "batch_id": "batch-c456",
                "checked_at": "2026-11-30T08:00:00Z",
                "changed": False,
                "business_added": 0,
                "demand_rejected": 0,
                "downstream_status": "STALE",
                "manifest_sha256": "0" * 64,
                "shard_manifest_sha256": "1" * 64,
                "identity_accounting": {},
                "registration_field_audit": {},
                "source_health": "STALE",
                "last_success_at": "2026-10-01T00:00:00Z",
                "consecutive_failures": 3,
            }
        ],
    )
    _write_manifest(batch_dir)

    refresh_instance_shards(batch_dir, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # C5: Public HTML surfaces freshness as_of and stale-source notice
    visible_html = _all_public_html_visible_text(out_dir)
    assert "2026-10-01" in visible_html or "2026-11-30" in visible_html
    assert "暂未更新" in visible_html, "Stale runs.jsonl must surface an honest '暂未更新' freshness notice in HTML"

    # C6: Configure CBA_KB_DEMAND_LEDGER_PATH and load shards
    ledger_file = tmp_path / "runtime_demand" / "demand_ledger.jsonl"
    monkeypatch.setenv("CBA_KB_DEMAND_LEDGER_PATH", str(ledger_file))
    ds = KnowledgeDataset.load_from_shards(out_dir / "shards")

    # C4: Pre-built in-memory indexes on KnowledgeDataset
    assert isinstance(getattr(ds, "by_person_uid", None), Mapping), "KnowledgeDataset must expose pre-built by_person_uid"
    assert isinstance(getattr(ds, "by_org_id", None), Mapping), "KnowledgeDataset must expose pre-built by_org_id"
    assert isinstance(getattr(ds, "by_org_season", None), Mapping), "KnowledgeDataset must expose pre-built by_org_season"
    assert p_uid in ds.by_person_uid
    assert GD_ORG in ds.by_org_id

    # C5: MCP response metadata exposes freshness / stale notice
    club_resp = ds.tool_get_club_roster({"club": "广东", "season": SEASON_2627}, PUBLIC_AUTH)
    club_resp_str = json.dumps(club_resp, ensure_ascii=False)
    assert "暂未更新" in club_resp_str or (club_resp.get("freshness") or {}).get("is_stale") is True, (
        "MCP response must expose runs.jsonl freshness / stale status"
    )

    # C6: Missing entity, AMBIGUOUS club, and secret-shaped query write redacted, deduplicated demand_ledger.jsonl
    ds.tool_resolve_entity({"query": "不存在的冷门球员癸", "entity_kind": "person"}, PUBLIC_AUTH)
    ds.tool_resolve_entity({"query": "不存在的冷门球员癸", "entity_kind": "person"}, PUBLIC_AUTH)
    ds.tool_resolve_entity({"query": "北京", "entity_kind": "organization"}, PUBLIC_AUTH)
    ds.tool_resolve_entity({"query": "ghp_synthetic_secret_token_do_not_persist_12345", "entity_kind": "person"}, PUBLIC_AUTH)

    assert ledger_file.is_file(), "MCP misses/ambiguities must append to configured CBA_KB_DEMAND_LEDGER_PATH"
    raw_ledger_text = ledger_file.read_text(encoding="utf-8")
    assert "ghp_synthetic_secret_token" not in raw_ledger_text, "Secret-shaped query must be redacted in demand_ledger.jsonl"
    entries = [json.loads(ln) for ln in raw_ledger_text.splitlines() if ln.strip()]
    miss_entries = [e for e in entries if e.get("query_key_normalized") == "不存在的冷门球员癸"]
    assert len(miss_entries) == 1, "Repeated identical demand misses must be deduplicated into 1 ledger entry"
    amb_entries = [e for e in entries if e.get("query_key_normalized") == "北京"]
    assert len(amb_entries) == 1, "AMBIGUOUS club query '北京' must also be recorded in demand_ledger.jsonl"
