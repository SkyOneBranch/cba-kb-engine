"""REQ-262 (v2.6.2 Phase 1.1) Stage A frozen T1 acceptance tests (100% synthetic/desensitized).

Falsifies v2.6.1-1 (4c28face32da46970298a104193d21b942746799) across all three modules:
- AC-262-M1: Physical true single-source (HTML <-> MCP Shards <-> PPV), sharded veteran career_stats
  retention with audited_shards == True & trusted_seed_attestation.json, and foreign player PPV role fix.
- AC-262-C1_C2_C5: Same-org interval coalescing with evidence union (INV-01), era-aware predecessor
  lineage (INV-02), and full-site predecessor club <a href> linking in prose and <td> cells (INV-04).
- AC-262-C3_C7_C8: Pure Chinese coach institutional discrepancy explanations (INV-05), NATIONAL_TEAM
  in OVERSEAS_TENURE_TYPES & Chinese enum rendering (INV-08), and idempotent evidence_refs/footnote
  deduplication (INV-09).
- AC-262-C4_C6: Unknown != 0 for non-2026-2027 registered players with bidirectional active symmetry
  (INV-03), and regular-season-only lead season count excluding playoffs (INV-06).
- AC-262-INV_GATE_AND_COUNTER_LOCK: semantic_invariants.py INV-01..10 full gate + Anti-Goodhart
  counter-metric lower-bound fail-closed enforcement.
"""
from __future__ import annotations

import hashlib
import json
import re
import tarfile
from pathlib import Path

import pytest

from cba_kb.club_registry import ClubRegistry
from cba_kb.editorial_brief import compose_wiki_lead_paragraph
from cba_kb.instance_refresh import _normalize_role_tenures, refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_tools import KnowledgeDataset
from cba_kb.overseas_tenure import OVERSEAS_TENURE_TYPES, validate_overseas_tenure
from cba_kb.person_card_builder import build_person_card
from cba_kb.role_facets import build_coach_role_facets
from cba_kb.static_site_builder import build_multi_club_public_site

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
BAYI_ORG = "ORG-CBA-BAYI"
SEASON_2627 = "2026-2027"
SEASON_2526 = "2025-2026"
PUBLIC_AUTH = AuthContext("public", "test-req262", "test:public", True)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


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


def _init_synthetic_instance(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": "v2.6.2-synth",
            "code_commit": "4c28face32da46970298a104193d21b942746799",
            "observed_until": "2026-12-02",
            "schema_version": "2.6.2",
        },
    )
    _write_json(
        root / "organization_profiles.json",
        {
            "organizations": [
                {
                    "organization_id": SZ_ORG,
                    "canonical_name": "深圳马可波罗",
                    "short_name": "深圳新世纪",
                    "aliases": ["深圳", "东莞马可波罗", "东莞新世纪"],
                    "seasons": ["2010-2011", "2011-2012", "2012-2013", "2013-2014", "2014-2015", SEASON_2526, SEASON_2627],
                },
                {
                    "organization_id": GD_ORG,
                    "canonical_name": "广东东阳光",
                    "short_name": "广东",
                    "aliases": ["广东宏远"],
                    "seasons": [SEASON_2526, SEASON_2627],
                },
                {
                    "organization_id": BAYI_ORG,
                    "canonical_name": "八一富邦",
                    "short_name": "八一",
                    "aliases": ["八一双鹿"],
                    "status": "HISTORICAL_DISSOLVED",
                    "seasons": ["2018-2019"],
                },
            ]
        },
    )
    _write_json(root / "person_registry.json", {"persons": []})
    _write_json(root / "person_bio_profiles.json", {"profiles": []})
    _write_json(root / "social_profiles.json", {"profiles": []})
    _write_json(root / "career_stats.json", {"season_stats": [], "game_logs": []})
    for fn in (
        "club_season_roster_ledger.json",
        "registration_time_slices.json",
        "staff_snapshots.json",
        "story_records.json",
        "social_posts.json",
        "overseas_tenures.json",
        "youth_national_tenures.json",
        "coverage_ledger.json",
        "coach_role_facets.json",
    ):
        _write_json(root / fn, {"records": []})
    return root


def _build_m1_synthetic_fixture(tmp_path: Path) -> tuple[Path, Path, str]:
    """Create synthetic instance + collector batch for AC-262-M1 and AC-262-INV_GATE."""
    inst = _init_synthetic_instance(tmp_path / "instance")
    seed_sha = _write_evidence(inst, "synthetic private seed identity link evidence for veteran")
    vet_uid = "PERS-SYNTH-262-VET"
    for_uid = "PERS-SYNTH-262-FOR"
    dep1_uid = "PERS-SYNTH-262-DEP1"
    dep2_uid = "PERS-SYNTH-262-DEP2"

    # Private instance seed identity_links.jsonl
    _write_jsonl(
        inst / "identity_links.jsonl",
        [
            {
                "schema": "cba-kb.identity-link.v1",
                "person_uid": vet_uid,
                "system": "CBA_PLAYER_ID",
                "external_id": "SYNTH-CBA-VET-001",
                "evidence_sha256": seed_sha,
                "valid_from": "2010-2011",
                "source_url": "https://example.org/cba/seed/vet-001",
            }
        ],
    )

    _write_json(
        inst / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": vet_uid,
                    "canonical_name": "合成老将甲",
                    "entity_role": "PLAYER",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [],
                },
                {
                    "person_uid": for_uid,
                    "canonical_name": "合成外援乙",
                    "entity_role": "PLAYER",
                    # Intentionally empty roles=[] as seen in v2.6.1-1 foreign player records
                    "roles": [],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [],
                },
                {
                    "person_uid": dep1_uid,
                    "canonical_name": "合成离队外援丙",
                    "entity_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [],
                },
                {
                    "person_uid": dep2_uid,
                    "canonical_name": "合成离队外援丁",
                    "entity_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "role_tenures": [],
                },
            ]
        },
    )

    _write_json(
        inst / "person_bio_profiles.json",
        {
            "profiles": [
                {
                    "person_uid": vet_uid,
                    "canonical_name": "合成老将甲",
                    "current_club": "深圳马可波罗",
                    "position": "中锋",
                    "nationality": "中国",
                    "evidence_refs": [
                        {"source_url": "https://example.org/bio/vet", "source_kind": "OFFICIAL_BIO", "fields": ["position"]},
                        {"source_url": "https://example.org/bio/vet", "source_kind": "OFFICIAL_BIO", "fields": ["position"]},
                    ],
                },
                {
                    "person_uid": for_uid,
                    "canonical_name": "合成外援乙",
                    "current_club": "深圳马可波罗",
                    "position": "后卫",
                    "nationality": "美国",
                },
                {
                    "person_uid": dep1_uid,
                    "canonical_name": "合成离队外援丙",
                    # Legacy v0.7.9 shape: stale bio.current_club
                    "current_club": "深圳马可波罗",
                    "position": "前锋",
                    "nationality": "美国",
                },
                {
                    "person_uid": dep2_uid,
                    "canonical_name": "合成离队外援丁",
                    # COL v0.7.9-1 shape: api_reported_club without active 2026-2027 registration
                    "api_reported_club": "深圳马可波罗",
                    "position": "中锋",
                    "nationality": "塞内加尔",
                },
            ]
        },
    )

    seasons = [f"{y}-{y+1}" for y in range(2010, 2021)]
    _write_json(
        inst / "career_stats.json",
        {
            "season_stats": [
                {
                    "person_uid": vet_uid,
                    "cba_player_id": "SYNTH-CBA-VET-001",
                    "player_name": "合成老将甲",
                    "organization_id": SZ_ORG,
                    "club": "东莞马可波罗" if int(s[:4]) < 2015 else "深圳马可波罗",
                    "season": s,
                    "phase": "REGULAR",
                    "games_played": 30,
                    "points_per_game": 10.5,
                    "rebounds_per_game": 6.2,
                    "assists_per_game": 1.1,
                }
                for s in seasons
            ],
            "game_logs": [],
        },
    )

    # Collector batch
    batch = tmp_path / "batch_001"
    batch.mkdir(parents=True, exist_ok=True)
    reg_ev = _write_evidence(batch, "synthetic registration evidence 2026-2027")
    _write_jsonl(
        batch / "club_season_roster_ledger.jsonl",
        [
            {
                "person_uid": vet_uid,
                "canonical_name": "合成老将甲",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "ACTIVE",
                "display_status": "注册完成",
                "source_url": "https://example.org/cba/reg/2627/vet",
                "evidence_sha256": reg_ev,
            },
            {
                "person_uid": for_uid,
                "canonical_name": "合成外援乙",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "status": "ACTIVE",
                "display_status": "外援注册完成",
                "source_url": "https://example.org/cba/reg/2627/for",
                "evidence_sha256": reg_ev,
            },
            {
                "person_uid": dep1_uid,
                "canonical_name": "合成离队外援丙",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2526,
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "status": "ACTIVE",
                "display_status": "外援注册完成",
                "source_url": "https://example.org/cba/reg/2526/dep1",
                "evidence_sha256": reg_ev,
            },
            {
                "person_uid": dep2_uid,
                "canonical_name": "合成离队外援丁",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2526,
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "status": "ACTIVE",
                "display_status": "外援注册完成",
                "source_url": "https://example.org/cba/reg/2526/dep2",
                "evidence_sha256": reg_ev,
            },
        ],
    )
    _write_manifest(batch)
    return inst, batch, vet_uid


def test_ac262_m1_sharded_veteran_stats_true_single_source_and_foreign_role(tmp_path: Path) -> None:
    """AC-262-M1: Sharded audited_shards=True retains veteran stats + attestation + PPV foreign role."""
    inst, batch, vet_uid = _build_m1_synthetic_fixture(tmp_path)
    out = tmp_path / "refresh_out"
    refresh_instance_shards(inst, out, history_dirs=[batch], reject_synthetic_stubs=False)

    # 1. Verify verified_originals.json stays strict list[str] of hex64 & trusted_seed_attestation.json exists
    shards_root = out / "shards" if (out / "shards" / "shared_core.tar.gz").is_file() else out
    shared_tar = shards_root / "shared_core.tar.gz"
    assert shared_tar.is_file()
    with tarfile.open(shared_tar, "r:gz") as tf:
        names = {Path(m.name).name: m for m in tf.getmembers() if m.isfile()}
        assert "verified_originals.json" in names
        vo = json.loads(tf.extractfile(names["verified_originals.json"]).read().decode("utf-8"))
        assert isinstance(vo, list) and vo and all(isinstance(x, str) and _HEX64_RE.fullmatch(x) for x in vo)
        assert "trusted_seed_attestation.json" in names
        att = json.loads(tf.extractfile(names["trusted_seed_attestation.json"]).read().decode("utf-8"))
        assert "collector_raw_verified" in att and "instance_seed_verified" in att
        assert att["instance_seed_verified"], "Private seed hashes must be attested in instance_seed_verified"

    # 2. Load sharded dataset with audited_shards == True and verify veteran career_stats != 0
    ds = KnowledgeDataset.from_sharded_dir(shards_root)
    assert ds.audited_shards is True
    dossier = ds.tool_get_person_dossier({"person_uid": vet_uid}, PUBLIC_AUTH)
    mcp_seasons = (dossier.get("career_stats") or {}).get("season_stats") or []
    assert len(mcp_seasons) >= 11, f"Expected >= 11 veteran seasons in MCP sharded mode, got {len(mcp_seasons)}"

    # 3. Verify PPV foreign player role == '球员' (never '工作人员') and dynamic current_club consistency
    ppv = json.loads((out / "published_projection_view.json").read_text(encoding="utf-8"))
    by_uid = {p["person_uid"]: p for p in ppv.get("persons", [])}
    assert by_uid["PERS-SYNTH-262-FOR"]["display_role"] == "球员"
    assert by_uid["PERS-SYNTH-262-DEP1"]["current_club"] is None
    assert by_uid["PERS-SYNTH-262-DEP2"]["current_club"] is None

    # 4. Verify MCP dossier summary == bio and matches PPV current_club
    dep1_dossier = ds.tool_get_person_dossier({"person_uid": "PERS-SYNTH-262-DEP1"}, PUBLIC_AUTH)
    assert dep1_dossier["summary"]["current_club"] is None
    assert (dep1_dossier.get("bio") or {}).get("current_club") is None


def test_ac262_c1_c2_c5_tenure_coalescing_predecessor_lineage_and_full_club_links(tmp_path: Path) -> None:
    """AC-262-C1_C2_C5: Interval coalescing, era-aware Dongguan lineage, and full-site <a> links."""
    # C1: Coalesce overlapping/adjacent same-org same-role tenures and union evidence_refs
    person = {
        "person_uid": "PERS-SYNTH-262-C1",
        "role_tenures": [
            {
                "organization_id": SZ_ORG,
                "organization_name": "深圳马可波罗",
                "role": "PLAYER",
                "season_start": "2025-2026",
                "season_end": "2025-2026",
                "evidence_refs": [{"source_url": "https://example.org/ev/1", "label": "25-26注册"}],
            },
            {
                "organization_id": SZ_ORG,
                "organization_name": "深圳新世纪",
                "role": "PLAYER",
                "season_start": "2025-2026",
                "season_end": "2026-2027",
                "evidence_refs": [{"source_url": "https://example.org/ev/2", "label": "25-27跨季"}],
            },
            {
                "organization_id": SZ_ORG,
                "organization_name": "深圳马可波罗",
                "role": "PLAYER",
                "season_start": "2026-2027",
                "season_end": "2026-2027",
                "evidence_refs": [{"source_url": "https://example.org/ev/3", "label": "26-27注册"}],
            },
        ],
    }
    _normalize_role_tenures(person)
    assert len(person["role_tenures"]) == 1, f"Expected 1 coalesced interval, got {len(person['role_tenures'])}"
    coalesced = person["role_tenures"][0]
    assert coalesced["season_start"] == "2025-2026"
    assert coalesced["season_end"] == "2026-2027"
    assert len(coalesced.get("evidence_refs") or []) == 3

    # C2 & C5: Era-aware predecessor display + full-site <a> linking in prose and <td>
    registry = ClubRegistry.builtin()
    assert hasattr(registry, "resolve_era_name") or any(
        "东莞马可波罗" in str(spec) for spec in getattr(registry, "_specs", ())
    )
    card = build_person_card(
        "合成老将甲",
        person_registry={
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": "PERS-SYNTH-262-VET",
                    "canonical_name": "合成老将甲",
                    "entity_role": "PLAYER",
                    "current_club": "深圳马可波罗",
                    "role_tenures": [
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳马可波罗",
                            "role": "PLAYER",
                            "season_start": "2010-2011",
                            "season_end": "2014-2015",
                            "evidence_refs": [{"source_url": "https://example.org/ev/stats-2010", "label": "2010-2015历史统计"}],
                        }
                    ],
                }
            ]
        },
        season_stats_records=[
            {
                "person_uid": "PERS-SYNTH-262-VET",
                "organization_id": SZ_ORG,
                "club": "东莞马可波罗",
                "season": "2012-2013",
                "phase": "REGULAR",
                "games_played": 32,
                "points_per_game": 9.8,
                "rebounds_per_game": 5.5,
                "assists_per_game": 0.9,
            },
            {
                "person_uid": "PERS-SYNTH-262-VET",
                "organization_id": BAYI_ORG,
                "club": "八一双鹿",
                "season": "2013-2014",
                "phase": "REGULAR",
                "games_played": 28,
                "points_per_game": 8.4,
                "rebounds_per_game": 4.9,
                "assists_per_game": 0.8,
            },
        ],
        visibility="public_safe",
        card_style="wiki_v241",
    )
    assert "东莞马可波罗（今深圳新世纪）" in card["markdown"]

    site_dir = tmp_path / "site"
    build_multi_club_public_site(
        output_dir=site_dir,
        club_entries=[
            {"club_card": {"organization_id": SZ_ORG, "club": "深圳马可波罗", "short_name": "深圳新世纪", "visibility": "public_safe", "status": "BUILT", "markdown": "# 深圳马可波罗", "citations": []}, "active_person_uids": []},
            {"club_card": {"organization_id": BAYI_ORG, "club": "八一富邦", "short_name": "八一", "visibility": "public_safe", "status": "BUILT", "markdown": "# 八一富邦", "citations": []}, "active_person_uids": []},
        ],
        person_cards=[card],
    )
    person_html = next((site_dir / "persons").glob("*.html")).read_text(encoding="utf-8")
    assert re.search(r'<td[^>]*>.*?<a\s+href="[^"]*clubs/[^"]+">东莞马可波罗</a>.*?</td>', person_html, re.S)
    assert re.search(r'<td[^>]*>.*?<a\s+href="[^"]*clubs/[^"]+">八一双鹿</a>.*?</td>', person_html, re.S)


def test_ac262_c3_c7_c8_chinese_facets_national_team_and_footnote_dedup(tmp_path: Path) -> None:
    """AC-262-C3_C7_C8: Pure Chinese facets, NATIONAL_TEAM overseas type, and footnote dedup."""
    # C3: Pure Chinese institutional discrepancy explanation
    facets = build_coach_role_facets(
        person_uid="PERS-SYNTH-262-COACH",
        person_name="合成助教丁",
        organization_id=SZ_ORG,
        season=SEASON_2627,
        league_listed_role="ASSISTANT_COACH",
        club_appointed_role="HEAD_COACH",
    )
    exp = facets.discrepancy_explanation or ""
    assert "助理教练" in exp and "主教练" in exp
    assert "League registration" not in exp
    assert "ASSISTANT_COACH" not in exp and "HEAD_COACH" not in exp

    # C7: NATIONAL_TEAM in OVERSEAS_TENURE_TYPES + Chinese rendering
    assert "NATIONAL_TEAM" in OVERSEAS_TENURE_TYPES
    validated = validate_overseas_tenure(
        {
            "schema": "cba-kb.person-overseas-tenure.v1",
            "person_uid": "PERS-SYNTH-262-OT",
            "season_span": "2023-2024",
            "organization_name": "Senegal National Team",
            "league_name": "FIBA World Cup",
            "tenure_type": "PRO_CLUB",
            "evidence_ref": {
                "source_url": "https://example.org/fiba/senegal",
                "source_kind": "OFFICIAL_BOXSCORE",
                "published_at": "2023-09-01",
            },
        }
    )
    assert validated["tenure_type"] == "NATIONAL_TEAM"

    # C8: Duplicate citations / footnotes on same page reuse single [k]
    card = build_person_card(
        "合成外援戊",
        person_registry={
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": "PERS-SYNTH-262-OT",
                    "canonical_name": "合成外援戊",
                    "entity_role": "PLAYER",
                    "current_club": "深圳马可波罗",
                    "role_tenures": [
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳马可波罗",
                            "role": "PLAYER",
                            "season_start": SEASON_2627,
                            "season_end": SEASON_2627,
                            "evidence_refs": [
                                {"source_url": "https://example.org/cba/shared", "label": "CBA官方公示"},
                                {"source_url": "https://example.org/cba/shared", "label": "CBA官方公示"},
                            ],
                        }
                    ],
                }
            ]
        },
        overseas_tenures=[validated],
        visibility="public_safe",
        card_style="wiki_v241",
    )
    assert "国家队" in card["markdown"]
    assert "PRO_CLUB" not in card["markdown"]
    assert "NATIONAL_TEAM" not in card["markdown"]
    cites = card.get("citations") or []
    urls = [c.get("source_url") for c in cites if isinstance(c, dict)]
    assert urls.count("https://example.org/cba/shared") <= 1


def test_ac262_c4_c6_non_active_unknown_not_zero_and_regular_season_purity(tmp_path: Path) -> None:
    """AC-262-C4_C6: Non-2026-2027 active displays '未见在册' and lead counts REGULAR seasons only."""
    # C4: Departed/unregistered in 2026-2027 -> never show 现效力球队
    card = build_person_card(
        "合成离队外援丙",
        person_registry={
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": "PERS-SYNTH-262-DEP1",
                    "canonical_name": "合成离队外援丙",
                    "entity_role": "PLAYER",
                    "current_club": None,
                    "last_registered_season": SEASON_2526,
                    "last_registered_club": "深圳新世纪",
                    "role_tenures": [
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳新世纪",
                            "role": "PLAYER",
                            "season_start": SEASON_2526,
                            "season_end": SEASON_2526,
                        }
                    ],
                }
            ]
        },
        person_bio_profiles={
            "profiles": [
                {
                    "person_uid": "PERS-SYNTH-262-DEP1",
                    "canonical_name": "合成离队外援丙",
                    "current_club": "深圳马可波罗",
                    "position": "前锋",
                }
            ]
        },
        managed_current_club="",
        visibility="public_safe",
        card_style="wiki_v241",
    )
    site_dir = tmp_path / "site_c4"
    build_multi_club_public_site(
        output_dir=site_dir,
        club_entries=[
            {"club_card": {"organization_id": SZ_ORG, "club": "深圳马可波罗", "short_name": "深圳新世纪", "visibility": "public_safe", "status": "BUILT", "markdown": "# 深圳", "citations": []}, "active_person_uids": []},
        ],
        person_cards=[card],
    )
    html_text = next((site_dir / "persons").glob("*.html")).read_text(encoding="utf-8")
    assert "<th>现效力球队</th>" not in html_text
    assert "未见在册" in html_text
    assert "最近一次 CBA 注册" in html_text

    # C6: 1 REGULAR season + 1 PLAYOFF season -> lead must say 1个赛季 (or not 2个赛季)
    lead = compose_wiki_lead_paragraph(
        person_name="合成外援己",
        career_season_stats=[
            {
                "season": SEASON_2526,
                "phase": "REGULAR",
                "games_played": 20,
                "points_per_game": 15.0,
                "rebounds_per_game": 8.0,
                "assists_per_game": 2.0,
            },
            {
                "season": SEASON_2526,
                "phase": "PLAYOFF",
                "games_played": 4,
                "points_per_game": 12.0,
                "rebounds_per_game": 6.0,
                "assists_per_game": 1.0,
            },
        ],
    )
    assert "2个赛季" not in lead["lead_paragraph"]


def test_ac262_inv_gate_and_counter_lock(tmp_path: Path) -> None:
    """AC-262-INV_GATE_AND_COUNTER_LOCK: INV-01..10 full gate + Anti-Goodhart counter-metric lock."""
    from cba_kb.semantic_invariants import run_semantic_invariants

    inst, batch, _ = _build_m1_synthetic_fixture(tmp_path)
    out = tmp_path / "refresh_out"
    refresh_instance_shards(inst, out, history_dirs=[batch], reject_synthetic_stubs=False)

    report_path = out / "semantic_invariant_report.json"
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["passed"] is True
    for idx in range(1, 11):
        key = f"INV-{idx:02d}"
        assert key in report["invariants"]
        assert report["invariants"][key]["violations"] == 0

    # Adversarial tampering: drop counter metrics below baseline -> must fail closed
    tampered = json.loads(json.dumps(report))
    with pytest.raises(Exception):
        run_semantic_invariants(
            output_dir=out,
            counter_baselines={
                "valid_person_org_season_triples": 999999,
                "total_club_hyperlinks": 999999,
                "mcp_sharded_career_stats_persons": 999999,
            },
            fail_closed=True,
        )
    assert tampered is not None
