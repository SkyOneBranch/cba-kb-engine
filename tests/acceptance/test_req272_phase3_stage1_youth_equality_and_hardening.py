"""REQ-272 (v2.7.2 · Phase 3 Stage 1) Stage A frozen acceptance tests.

100% synthetic/desensitized fixtures. Zero writes to private instance, Oracle, or Google Drive.
Falsifies baseline v2.7.1.post4 (f25380ae179c704602545964674e23a0e73e4011) across ENG-272-E1 ~ E5:
- ENG-272-E1: Lift is_minor restrictions on registered PERS-* / PERS-HIST-* youth players
  (independent HTML person page, PPV & roster exact YYYY-MM-DD birth_date, compliant social
  profiles/posts, manifest-attested public evidence_chunks, sourced relationships) while keeping
  enabled_invariants == 18, INV-17 locked on internal_full combine metrics, and INV-18 refactored
  to unbridged PERS-GRASS-* isolation + MULTI_SPORT expired policy zero over-expiration enforcement.
- ENG-272-E2: Defer veteran_bridges coach seat backfill until after _anchor_ten_year_registrations
  (Tier 2 cross-club anchoring) so cross-club veterans with unbound secondary rows do not suffer
  temporary homonym ambiguity, while true homonyms remain strictly unmerged.
- ENG-272-E3: Refine build_changes_ledger registration cross-generation diff granularity to
  suppress non-core metadata refresh noise during official table expansion while preserving
  substantive business field CORRECTION reporting.
- ENG-272-E4: Align Snowball card projection to modern staging/ & shards/ observed_until, foreign
  PERS-* registrations, and ClubRegistry/alias numeric team_id Chinese club name mapping (zero bare
  numeric opponent IDs like 29118), plus PERS-* duplicate _CURRENT.md & non-player card cleanup
  with zero-write dry-run reporting.
- ENG-272-E5: Package version bumped to 2.7.2 and modularity line ceilings enforced
  (pipeline.py <= 1500, entity_and_roster.py <= 1200).
"""
from __future__ import annotations

import hashlib
import json
import shutil
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

import cba_kb
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.evidence_search import build_changes_ledger
from cba_kb.instance import Instance
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset
from cba_kb.person_card_builder import build_person_card
from cba_kb.semantic_invariants import run_semantic_invariants

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
SX_ORG = "ORG-CBA-SHANXI"
SH_ORG = "ORG-CBA-SHANGHAI"

SEASON_1718 = "2017-2018"
SEASON_1819 = "2018-2019"
SEASON_2021 = "2020-2021"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

PUBLIC_AUTH = AuthContext("public", "test-req272", "test:public", True)
SOURCE_URL_BASE = "https://records.req272.test/official"


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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


def _all_21_orgs() -> List[Dict[str, Any]]:
    orgs: List[Dict[str, Any]] = []
    numeric_ids = {
        GD_ORG: "29124",
        SZ_ORG: "29125",
        SX_ORG: "29126",
        SH_ORG: "29129",
    }
    for spec in _CLUB_SPECS:
        entry: Dict[str, Any] = {
            "organization_id": spec.organization_id,
            "canonical_name": spec.canonical_name,
            "short_name": spec.short_name,
            "aliases": list(
                dict.fromkeys([spec.canonical_name, spec.short_name, *spec.short_names, *spec.predecessors])
            ),
            "status": spec.status,
            "seasons": [SEASON_1718, SEASON_1819]
            if spec.status == "HISTORICAL_DISSOLVED"
            else [SEASON_2526, SEASON_2627],
        }
        if spec.organization_id in numeric_ids:
            entry["cba_team_id"] = numeric_ids[spec.organization_id]
        orgs.append(entry)
    return orgs


def _init_seed(root: Path, *, observed_until: str = "2026-12-10", release_id: str = "seed-272") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "observed_until": observed_until,
            "target_season": SEASON_2627,
            "schema_version": "2.7.2",
        },
    )
    _write_json(root / "organization_profiles.json", {"organizations": _all_21_orgs()})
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


def _rpc_call(server: TieredKnowledgeMCPServer, tool: str, arguments: Dict[str, Any], auth: AuthContext = PUBLIC_AUTH) -> Dict[str, Any]:
    resp = server.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
        auth_context=auth,
    )
    assert "error" not in resp, f"MCP error: {resp}"
    return json.loads(resp["result"]["content"][0]["text"])


# ---------------------------------------------------------------------------
# ENG-272-E1: Youth PERS-* equality + INV-18 refactored to PERS-GRASS-* & MULTI_SPORT
# ---------------------------------------------------------------------------


def test_req272_e1_youth_pers_equality_and_inv18_grassroots_multisport_gate(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_e1")
    youth_uid = "PERS-272YOUTH0001"
    adult_uid = "PERS-272ADULT0001"
    grass_uid = "PERS-GRASS-27200001"

    _write_json(
        seed_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": youth_uid,
                    "canonical_name": "合成青年小将",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "primary_organization_id": GD_ORG,
                    "current_club": "广东东阳光",
                    "birth_date": "2009-06-15",
                    "is_minor": True,
                    "role_tenures": [
                        {
                            "organization_id": GD_ORG,
                            "organization_name": "广东东阳光",
                            "season_start": SEASON_2627,
                            "season_end": SEASON_2627,
                            "role": "PLAYER",
                            "status": "ACTIVE",
                        }
                    ],
                },
                {
                    "person_uid": adult_uid,
                    "canonical_name": "合成一线主力",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "primary_organization_id": GD_ORG,
                    "current_club": "广东东阳光",
                    "birth_date": "1998-03-20",
                    "is_minor": False,
                    "role_tenures": [
                        {
                            "organization_id": GD_ORG,
                            "organization_name": "广东东阳光",
                            "season_start": SEASON_2627,
                            "season_end": SEASON_2627,
                            "role": "PLAYER",
                            "status": "ACTIVE",
                        }
                    ],
                },
            ]
        },
    )
    _write_json(
        seed_dir / "person_bio_profiles.json",
        {
            "profiles": [
                {
                    "person_uid": youth_uid,
                    "canonical_name": "合成青年小将",
                    "birth_date": "2009-06-15",
                    "height_cm": 196,
                    "weight_kg": 86,
                    "visibility": "public_safe",
                    "rights": {"public_export_allowed": True},
                },
                {
                    "person_uid": adult_uid,
                    "canonical_name": "合成一线主力",
                    "birth_date": "1998-03-20",
                    "height_cm": 202,
                    "weight_kg": 95,
                    "visibility": "public_safe",
                    "rights": {"public_export_allowed": True},
                },
            ]
        },
    )

    batch = tmp_path / "batch_e1"
    ev = _write_evidence(batch, "req272 e1 youth equality and inv18 evidence")
    youth_chunk_text = "广东青年梯队在册球员合成青年小将入选青年队集训并出战当季比赛。"
    grass_chunk_text = "合成草根未签字桥接球员 PERS-GRASS-27200001 仅用于内部查重隔离。"
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-272-e1", "observed_until": "2026-12-10", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-10T06:00:00Z"))
    _write_jsonl(
        batch / "club_season_roster_ledger.jsonl",
        [
            {
                "record_id": "rl-e1-youth",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "person_uid": youth_uid,
                "player_name": "合成青年小将",
                "birth_date": "2009-06-15",
                "is_minor": True,
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "effective_at": "2026-09-01",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
                "raw_sha256": ev,
            }
        ],
    )
    _write_json(
        batch / "social_profiles.json",
        {
            "profiles": [
                {
                    "person_uid": youth_uid,
                    "platform": "WEIBO",
                    "account_handle_or_id": "youth_verified_272",
                    "clean_profile_url": "https://weibo.com/u/youth272",
                    "account_status": "HUMAN_VERIFIED",
                    "operator_type": "SELF_MANAGED",
                    "visibility": "public_safe",
                    "rights": {"public_export_allowed": True},
                }
            ]
        },
    )
    _write_jsonl(
        batch / "social_posts.jsonl",
        [
            {
                "schema": "cba-kb.social-post.v1",
                "post_id": "POST-272-YOUTH-01",
                "organization_id": GD_ORG,
                "person_uid": youth_uid,
                "platform": "WEIBO",
                "clean_post_url": "https://weibo.com/u/youth272/status/1",
                "epistemic_source_kind": "SELF_STATEMENT",
                "topic_category": "TRAINING_MATCH",
                "summary_or_quote": "REQ272_YOUTH_COMPLIANT_SOCIAL_POST",
                "published_at": "2026-12-05T10:00:00Z",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            }
        ],
    )
    _write_jsonl(
        batch / "person_relationships.jsonl",
        [
            {
                "record_id": "rel-272-youth-1",
                "person_uid": adult_uid,
                "related_person_uid": youth_uid,
                "related_person_name": "合成青年小将",
                "related_is_minor": True,
                "relation_type": "BROTHER",
                "source_type": "OFFICIAL_ANNOUNCEMENT",
                "quote_span": "俱乐部官方公告确认二人为兄弟关系。",
                "raw_sha256": ev,
            },
            {
                "record_id": "rel-272-grass-1",
                "person_uid": adult_uid,
                "related_person_uid": grass_uid,
                "related_person_name": "合成草根未桥接",
                "relation_type": "BROTHER",
                "source_type": "OFFICIAL_ANNOUNCEMENT",
                "quote_span": "草根未桥接不应公开暴露。",
                "raw_sha256": ev,
            },
        ],
    )
    _write_jsonl(
        batch / "grassroots_registrations_2025.jsonl",
        [
            {
                "record_id": "grass-272-1",
                "person_uid": grass_uid,
                "canonical_name": "合成草根未桥接",
                "gender": "M",
                "birth_year": 2010,
                "birth_date": None,
                "is_minor": True,
                "discipline": "5x5",
                "season": "2025",
                "registering_unit": "合成草根体校",
                "visibility": "internal_full",
                "raw_sha256": ev,
                "source_page": 7,
            }
        ],
    )
    _write_jsonl(
        batch / "physical_combine_metrics.jsonl",
        [
            {
                "record_id": "comb-272-1",
                "person_uid": adult_uid,
                "canonical_name": "合成一线主力",
                "season": SEASON_2627,
                "wingspan_cm": 215.0,
                "body_fat_pct": 6.5,
                "visibility": "internal_full",
                "raw_sha256": ev,
            }
        ],
    )
    _write_jsonl(
        batch / "evidence_chunks.jsonl",
        [
            {
                "chunk_id": "CHK-272-YOUTH-PUB",
                "doc_uid": "DOC-272-YOUTH",
                "title": "广东青年梯队官方简报",
                "text": youth_chunk_text,
                "text_sha256": _sha256_text(youth_chunk_text),
                "raw_sha256": _sha256_text("raw-272-youth"),
                "authority_tier": "OFFICIAL_CBA",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "person_uids": [youth_uid],
                "is_minor": True,
                "source_page": 3,
            },
            {
                "chunk_id": "CHK-272-GRASS-ISO",
                "doc_uid": "DOC-272-GRASS",
                "title": "草根隔离切片",
                "text": grass_chunk_text,
                "text_sha256": _sha256_text(grass_chunk_text),
                "raw_sha256": _sha256_text("raw-272-grass"),
                "authority_tier": "OFFICIAL_CBA",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "person_uids": [grass_uid],
            },
        ],
    )
    _write_jsonl(
        batch / "rulesets.jsonl",
        [
            {
                "policy_id": "pol-ms-272-expired",
                "applicable_domains": ["MULTI_SPORT"],
                "effective_from": "2020-01-01",
                "effective_to": "2023-12-31",
                "status": "EXPIRED",
                "title": "过期跨项注册旧规",
            },
            {
                "policy_id": "pol-ms-272-active",
                "applicable_domains": ["MULTI_SPORT"],
                "effective_from": "2026-01-01",
                "effective_to": "2027-12-31",
                "status": "ACTIVE",
                "title": "现行跨项注册政策",
            },
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_e1"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    report = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert report["counter_metrics"]["enabled_invariants"] == 18
    assert "INV-17" in report["invariants"] and "INV-18" in report["invariants"]
    assert report["passed"] is True and report["total_violations"] == 0, f"Unexpected violations: {report.get('violations')}"

    # 1. Registered youth PERS-* gets independent HTML person page & exact YYYY-MM-DD birth_date
    youth_html_path = out_dir / "public_site" / "persons" / f"{youth_uid.lower()}.html"
    assert youth_html_path.is_file(), "Registered youth PERS-* must have an independent public HTML page"
    assert "2009-06-15" in youth_html_path.read_text(encoding="utf-8")

    # 2. PPV preserves exact YYYY-MM-DD birth_date for registered youth PERS-*
    ppv_doc = json.loads((out_dir / "shards" / "public_projection_view.json").read_text(encoding="utf-8"))
    ppv_youth = next(p for p in ppv_doc.get("persons", []) if p.get("person_uid") == youth_uid)
    assert "2009-06-15" in json.dumps(ppv_youth, ensure_ascii=False)

    # 3. MCP preserves exact birth_date in club roster, compliant social profile/post, sourced youth relationship, and youth public chunk
    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    server = TieredKnowledgeMCPServer(ds)

    roster_res = _rpc_call(server, "get_club_roster", {"club": GD_ORG})
    assert "2009-06-15" in json.dumps(roster_res, ensure_ascii=False)

    youth_dossier = _rpc_call(server, "get_person_dossier", {"person_uid": youth_uid, "sections": ["summary", "social"]})
    youth_dossier_json = json.dumps(youth_dossier, ensure_ascii=False)
    assert "youth_verified_272" in youth_dossier_json
    assert "REQ272_YOUTH_COMPLIANT_SOCIAL_POST" in youth_dossier_json

    adult_dossier = _rpc_call(server, "get_person_dossier", {"person_uid": adult_uid, "sections": ["summary"]})
    adult_rels = adult_dossier.get("relationships") or []
    assert any(r.get("related_person_uid") == youth_uid for r in adult_rels), "Sourced youth PERS-* relationship must be exposed"
    assert not any(r.get("related_person_uid") == grass_uid for r in adult_rels), "Unbridged PERS-GRASS-* relationship must stay blocked"
    assert "215.0" not in json.dumps(adult_dossier, ensure_ascii=False)

    ev_youth = _rpc_call(server, "search_evidence", {"query": "合成青年小将"})
    assert ev_youth.get("total_matches", 0) >= 1, "Manifest-attested public youth PERS-* chunk must be recalled in public search"
    ev_grass = _rpc_call(server, "search_evidence", {"query": "PERS-GRASS-27200001"})
    assert ev_grass.get("total_matches", 0) == 0, "Unbridged PERS-GRASS-* chunk must stay isolated"

    # 4. Adversarial INV-18: bare pers-grass-*.html fails closed
    tampered_grass = tmp_path / "tampered_grass_html"
    shutil.copytree(out_dir, tampered_grass)
    (tampered_grass / "public_site" / "persons" / f"{grass_uid.lower()}.html").write_text(
        "<html><body><h1>合成草根未桥接</h1></body></html>", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="SEMANTIC_INVARIANT_GATE_FAILED") as exc_g:
        run_semantic_invariants(tampered_grass, fail_closed=True)
    assert "INV-18" in str(exc_g.value)

    # 5. Adversarial INV-18: expired MULTI_SPORT policy marked ACTIVE fails closed
    tampered_ms = tmp_path / "tampered_ms_policy"
    shutil.copytree(out_dir, tampered_ms)
    rules_path = tampered_ms / "shards" / "rulesets.jsonl"
    tampered_rules = [
        {
            "policy_id": "pol-ms-272-expired",
            "applicable_domains": ["MULTI_SPORT"],
            "effective_from": "2020-01-01",
            "effective_to": "2023-12-31",
            "status": "ACTIVE",
            "title": "越期生效的跨项旧规",
        }
    ]
    _write_jsonl(rules_path, tampered_rules)
    with pytest.raises(ValueError, match="SEMANTIC_INVARIANT_GATE_FAILED") as exc_ms:
        run_semantic_invariants(tampered_ms, fail_closed=True)
    assert "INV-18" in str(exc_ms.value)


# ---------------------------------------------------------------------------
# ENG-272-E2: Deferred coach seat backfill after Tier 2 cross-club anchoring
# ---------------------------------------------------------------------------


def test_req272_e2_veteran_bridges_deferred_coach_backfill_after_tier2_anchoring(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_e2")
    vet_uid = "PERS-1e53686404125e05"
    hom_uid_1 = "PERS-272HOMONYM01"
    hom_uid_2 = "PERS-272HOMONYM02"

    _write_json(
        seed_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": vet_uid,
                    "canonical_name": "合成老将任",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "COACH",
                    "roles": ["PLAYER", "COACH"],
                    "primary_organization_id": SZ_ORG,
                    "current_club": "深圳马可波罗",
                    "role_tenures": [
                        {
                            "organization_id": SX_ORG,
                            "organization_name": "山西汾酒",
                            "season_start": SEASON_1819,
                            "season_end": SEASON_1819,
                            "role": "PLAYER",
                            "status": "HISTORICAL",
                        },
                        {
                            "organization_id": SH_ORG,
                            "organization_name": "上海久事",
                            "season_start": SEASON_2021,
                            "season_end": SEASON_2021,
                            "role": "PLAYER",
                            "status": "HISTORICAL",
                        },
                    ],
                },
                {
                    "person_uid": hom_uid_1,
                    "canonical_name": "合成同名教练",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "primary_organization_id": GD_ORG,
                    "current_club": "广东东阳光",
                    "role_tenures": [],
                },
                {
                    "person_uid": hom_uid_2,
                    "canonical_name": "合成同名教练",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "COACH",
                    "roles": ["COACH"],
                    "primary_organization_id": SZ_ORG,
                    "current_club": "深圳马可波罗",
                    "role_tenures": [],
                },
            ]
        },
    )

    batch = tmp_path / "batch_e2"
    ev = _write_evidence(batch, "req272 e2 deferred coach backfill evidence")
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-272-e2", "observed_until": "2026-12-10", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-10T06:00:00Z"))

    # Shenzhen row bound by signed resolver_decisions; Shanxi & Shanghai rows initially unbound
    # so only Tier 2 _anchor_ten_year_registrations binds them.
    _write_jsonl(
        batch / "master_rows.jsonl",
        [
            {
                "record_key": "DOM-2017-2018-SZ-REN",
                "season": SEASON_1718,
                "organization_id": SZ_ORG,
                "club_official": "深圳新世纪",
                "player_name": "合成老将任",
                "person_uid": None,
                "identity_track": "UNDECIDED",
                "raw_sha256": ev,
            },
            {
                "record_key": "DOM-2018-2019-SX-REN",
                "season": SEASON_1819,
                "organization_id": SX_ORG,
                "club_official": "山西汾酒",
                "player_name": "合成老将任",
                "person_uid": None,
                "identity_track": "UNDECIDED",
                "raw_sha256": ev,
            },
            {
                "record_key": "DOM-2020-2021-SH-REN",
                "season": SEASON_2021,
                "organization_id": SH_ORG,
                "club_official": "上海久事",
                "player_name": "合成老将任",
                "person_uid": None,
                "identity_track": "UNDECIDED",
                "raw_sha256": ev,
            },
        ],
    )
    _write_jsonl(
        batch / "resolver_decisions.jsonl",
        [
            {
                "decision_id": "DEC-272-E2-REN-01",
                "bridge_scope": "EXISTING_REGISTRY_PERS",
                "decision": "BRIDGE_EXISTING_PERS",
                "record_key": "DOM-2017-2018-SZ-REN",
                "target_uid": vet_uid,
                "player_name": "合成老将任",
                "organization_id": SZ_ORG,
                "season": SEASON_1718,
                "evidence_sha256": ev,
                "signed_by": "human_reviewer",
                "signed_at": "2026-12-10T01:00:00Z",
            }
        ],
    )
    _write_jsonl(
        batch / "team_staff_snapshots.jsonl",
        [
            {
                "record_id": "staff-272-ren",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "person_name": "合成老将任",
                "person_uid": None,
                "role_code": "ASSISTANT_COACH",
                "raw_sha256": ev,
            },
            {
                "record_id": "staff-272-homonym",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "person_name": "合成同名教练",
                "person_uid": None,
                "role_code": "ASSISTANT_COACH",
                "raw_sha256": ev,
            },
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_e2"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    staff_out = [
        json.loads(line)
        for line in (out_dir / "staging" / "team_staff_snapshots.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    by_id = {r["record_id"]: r for r in staff_out}
    assert by_id["staff-272-ren"].get("person_uid") == vet_uid, (
        "Deferred coach backfill after Tier 2 anchoring must bind veteran coach seat unambiguously"
    )
    assert not by_id["staff-272-homonym"].get("person_uid"), (
        "True homonym must never be auto-backfilled into coach seat snapshot"
    )


# ---------------------------------------------------------------------------
# ENG-272-E3: Registration bulk expansion correction_count diff granularity
# ---------------------------------------------------------------------------


def test_req272_e3_registration_bulk_expansion_correction_diff_granularity(tmp_path: Path) -> None:
    prev_dir = tmp_path / "gen1"
    (prev_dir / "staging").mkdir(parents=True, exist_ok=True)
    _write_json(
        prev_dir / "shards" / "shard_manifest.json",
        {"schema": "cba-kb.shard-manifest.v1", "observed_until": "2026-12-09"},
    )
    _write_json(
        prev_dir / "staging" / "operational_checkpoint.json",
        {"release_id": "gen-272-prev", "observed_until": "2026-12-09"},
    )
    _write_jsonl(
        prev_dir / "staging" / "master_rows.jsonl",
        [
            {
                "record_key": "DOM-2627-P1",
                "person_uid": "PERS-272E30001",
                "player_zh": "合成球员甲",
                "organization_id": GD_ORG,
                "club_official": "广东东阳光",
                "season": SEASON_2627,
                "contract_category": "C",
                "contract_expires_on": "2028-07-31",
                "registration_status": "REGISTERED",
                "captured_at": "2026-12-09T01:00:00Z",
                "source_row": 10,
                "batch_id": "batch-549",
                "raw_sha256": _sha256_text("snap-549"),
            },
            {
                "record_key": "DOM-2627-P2",
                "person_uid": "PERS-272E30002",
                "player_zh": "合成球员乙",
                "organization_id": SZ_ORG,
                "club_official": "深圳马可波罗",
                "season": SEASON_2627,
                "contract_category": "B",
                "contract_expires_on": "2027-07-31",
                "registration_status": "REGISTERED",
                "captured_at": "2026-12-09T01:00:00Z",
                "source_row": 20,
                "batch_id": "batch-549",
                "raw_sha256": _sha256_text("snap-549"),
            },
        ],
    )
    _write_jsonl(
        prev_dir / "staging" / "foreign_rows.jsonl",
        [
            {
                "record_key": "FOR-2627-F1",
                "person_uid": "PERS-272E3FOR01",
                "player_zh": "合成外援甲",
                "organization_id": GD_ORG,
                "club_official": "广东东阳光",
                "season": SEASON_2627,
                "registration_status": "REGISTERED",
                "captured_at": "2026-12-09T01:00:00Z",
                "source_row": 5,
                "raw_sha256": _sha256_text("for-snap-1"),
            }
        ],
    )

    cur_master = [
        # Row 1: ONLY non-core metadata refreshed during 549 -> 1,047 table expansion
        {
            "record_key": "DOM-2627-P1",
            "person_uid": "PERS-272E30001",
            "player_zh": "合成球员甲",
            "organization_id": GD_ORG,
            "club_official": "广东东阳光",
            "season": SEASON_2627,
            "contract_category": "C",
            "contract_expires_on": "2028-07-31",
            "registration_status": "REGISTERED",
            "captured_at": "2026-12-10T02:00:00Z",
            "ingested_at": "2026-12-10T02:05:00Z",
            "source_row": 118,
            "batch_id": "batch-1047",
            "table_row_count": 1047,
            "raw_sha256": _sha256_text("snap-1047"),
        },
        # Row 2: REAL substantive contract change
        {
            "record_key": "DOM-2627-P2",
            "person_uid": "PERS-272E30002",
            "player_zh": "合成球员乙",
            "organization_id": SZ_ORG,
            "club_official": "深圳马可波罗",
            "season": SEASON_2627,
            "contract_category": "C",
            "contract_expires_on": "2029-07-31",
            "registration_status": "REGISTERED",
            "captured_at": "2026-12-10T02:00:00Z",
            "source_row": 220,
            "batch_id": "batch-1047",
            "raw_sha256": _sha256_text("snap-1047"),
        },
    ] + [
        {
            "record_key": f"DOM-2627-NEW-{i:03d}",
            "person_uid": f"PERS-272E3NEW{i:03d}",
            "player_zh": f"扩容新增球员{i}",
            "organization_id": GD_ORG,
            "club_official": "广东东阳光",
            "season": SEASON_2627,
            "contract_category": "A1",
            "registration_status": "REGISTERED",
            "occurred_at": "2026-12-10",
            "ingested_at": "2026-12-10T02:05:00Z",
        }
        for i in range(10)
    ]
    cur_foreign = [
        # Foreign row 1: ONLY non-core metadata refreshed
        {
            "record_key": "FOR-2627-F1",
            "person_uid": "PERS-272E3FOR01",
            "player_zh": "合成外援甲",
            "organization_id": GD_ORG,
            "club_official": "广东东阳光",
            "season": SEASON_2627,
            "registration_status": "REGISTERED",
            "captured_at": "2026-12-10T02:00:00Z",
            "source_row": 19,
            "raw_sha256": _sha256_text("for-snap-2"),
        }
    ]

    ledger = build_changes_ledger(
        current_observed_until="2026-12-10",
        current_public_rights_generation=None,
        previous_dir=prev_dir,
        current_stories=[],
        current_official_events=[],
        current_master_rows=cur_master,
        current_foreign_rows=cur_foreign,
    )
    all_entries = [
        *(ledger.get("newly_occurred_changes") or ()),
        *(ledger.get("historical_backfills_and_corrections") or ()),
    ]
    corrections = [e for e in all_entries if e.get("change_type") == "CORRECTION"]
    added_dom = [e for e in all_entries if e.get("change_type") == "ADDED" and e.get("domain") == "domestic_registrations"]

    assert len(corrections) == 1, f"Expected exactly 1 substantive correction, got {len(corrections)}: {[c.get('item_id') for c in corrections]}"
    assert corrections[0]["item_id"] == "DOM-2627-P2"
    assert len(added_dom) == 10
    assert ledger.get("suppressed_metadata_refreshes_count") == 2


# ---------------------------------------------------------------------------
# ENG-272-E4: Snowball modern projection, numeric team_id -> Chinese name, & Drive cleanup
# ---------------------------------------------------------------------------


def test_req272_e4_snowball_modern_projection_numeric_team_mapping_and_drive_cleanup(tmp_path: Path) -> None:
    from cba_kb.drive import plan_and_clean_snowball_duplicates

    # Part A: Modern staging/ & shards/ projection + foreign PERS-* + numeric opponent 29118 -> 江苏肯帝亚
    inst_root = tmp_path / "inst_e4"
    data_root = inst_root / "data"
    staging_dir = data_root / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    _write_json(inst_root / "instance.json", {"schema_version": 1, "name": "syn-e4", "data_root": "data"})

    # Stale legacy coverage_ledger.json vs modern staging/operational_checkpoint.json
    _write_json(
        data_root / "coverage_ledger.json",
        {
            "schema": "cba-kb.coverage-ledger.v1",
            "as_of": "2025-10-01",
            "observed_until": "2025-10-01",
            "clubs": [],
        },
    )
    _write_json(
        staging_dir / "operational_checkpoint.json",
        {"release_id": "gen-272-e4", "observed_until": "2026-12-10", "target_season": SEASON_2627},
    )
    foreign_uid = "PERS-272FOR0001"
    _write_json(
        staging_dir / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": foreign_uid,
                    "canonical_name": "合成外援萨林",
                    "aliases": ["SYN_FOREIGN_SAL"],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "primary_organization_id": GD_ORG,
                    "current_club": "广东东阳光",
                    "nationality": "USA",
                }
            ]
        },
    )
    _write_jsonl(
        staging_dir / "foreign_registrations.jsonl",
        [
            {
                "record_key": "FOR-2627-SAL",
                "person_uid": foreign_uid,
                "player_zh": "合成外援萨林",
                "player_en": "SYN_FOREIGN_SAL",
                "organization_id": GD_ORG,
                "club_official": "广东东阳光",
                "season": SEASON_2627,
                "status": "REGISTERED",
                "registration_type": "FOREIGN",
            }
        ],
    )
    _write_jsonl(
        staging_dir / "game_logs" / "season_2026_2027.jsonl",
        [
            {
                "record_id": "gl-272-for-1",
                "game_id": "G-272-01",
                "game_date": "2026-12-08",
                "round_label": "第10轮",
                "season": SEASON_2627,
                "person_uid": foreign_uid,
                "player_name": "合成外援萨林",
                "team_id": "29124",
                "opponent_team_id": "29118",
                "visibility": "public_safe",
                "metrics": {
                    "minutes_played": 32.5,
                    "points": 24,
                    "rebounds": 11,
                    "assists": 4,
                    "field_goals_made": 9,
                    "field_goals_attempted": 16,
                    "three_point_made": 2,
                    "three_point_attempted": 5,
                    "free_throws_made": 4,
                    "free_throws_attempted": 5,
                },
                "provenance": {"doc_id": "cba_game_G27201"},
            }
        ],
    )

    instance = Instance(
        root=inst_root,
        config_root=inst_root / "config",
        credentials_store=inst_root / "creds",
        real_fixture_root=inst_root / "fixtures",
        data_root=data_root,
    )
    for style in ("classic", "wiki_v241"):
        res = build_person_card(
            foreign_uid,
            season=SEASON_2627,
            instance=instance,
            card_style=style,
            visibility="public_safe",
        )
        assert res.get("status") == "BUILT", f"Failed to build {style} card for foreign PERS-*: {res}"
        md = str(res.get("markdown") or "")
        assert "2026-12-10" in json.dumps(res, ensure_ascii=False), (
            f"Snowball card ({style}) must prefer modern staging observed_until 2026-12-10 over stale coverage_ledger"
        )
        assert "江苏肯帝亚" in md, f"Numeric opponent_team_id 29118 must resolve to 江苏肯帝亚 in {style} card"
        assert "| 29118 |" not in md and " 29118 " not in md, f"Bare numeric team_id 29118 leaked into {style} card"

    # Part B: Drive duplicate _CURRENT.md & non-player misbuilt card cleanup (dry-run 0 writes + execute trash)
    class _FakeDrive:
        def __init__(self, items: List[Dict[str, Any]], contents: Dict[str, bytes]) -> None:
            self._items = list(items)
            self._contents = dict(contents)
            self.trashed_ids: List[str] = []
            self.deleted_ids: List[str] = []

        def list(self, folder_id: str) -> List[Dict[str, Any]]:
            return [dict(i) for i in self._items if i.get("id") not in self.trashed_ids]

        def get_bytes(self, file_id: str) -> bytes:
            return self._contents.get(file_id, b"")

        def trash(self, file_id: str) -> None:
            self.trashed_ids.append(file_id)

        def delete(self, file_id: str) -> None:
            self.deleted_ids.append(file_id)

    folder_items = [
        {"id": "f-dup-old", "name": "研究卡_合成外援萨林_旧队名_2026-2027_CURRENT.md", "modifiedTime": "2026-11-01T00:00:00Z"},
        {"id": "f-dup-new", "name": "研究卡_合成外援萨林_广东东阳光_2026-2027_CURRENT.md", "modifiedTime": "2026-12-10T00:00:00Z"},
        {"id": "f-reporter", "name": "研究卡_合成记者甲_媒体_2026-2027_CURRENT.md", "modifiedTime": "2026-12-01T00:00:00Z"},
        {"id": "f-clean", "name": "研究卡_合成正常球员_深圳马可波罗_2026-2027_CURRENT.md", "modifiedTime": "2026-12-10T00:00:00Z"},
    ]
    file_contents = {
        "f-dup-old": f"# 合成外援萨林\nperson_uid: {foreign_uid}\n".encode("utf-8"),
        "f-dup-new": f"# 合成外援萨林\nperson_uid: {foreign_uid}\n".encode("utf-8"),
        "f-reporter": b"# \xe5\x90\x88\xe6\x88\x90\xe8\xae\xb0\xe8\x80\x85\xe7\x94\xb2\nperson_uid: PERS-272CHR0001\n",
        "f-clean": b"# \xe5\x90\x88\xe6\x88\x90\xe6\xad\xa3\xe5\xb8\xb8\xe7\x90\x83\xe5\x91\x98\nperson_uid: PERS-272PLR0002\n",
    }
    registry_persons = [
        {"person_uid": foreign_uid, "canonical_name": "合成外援萨林", "primary_role": "PLAYER", "roles": ["PLAYER"]},
        {"person_uid": "PERS-272CHR0001", "canonical_name": "合成记者甲", "primary_role": "CHRONICLER", "roles": ["CHRONICLER"]},
        {"person_uid": "PERS-272PLR0002", "canonical_name": "合成正常球员", "primary_role": "PLAYER", "roles": ["PLAYER"]},
    ]
    fake_drive = _FakeDrive(folder_items, file_contents)

    # Dry-run: zero writes/trashes, returns full planned_archives
    plan = plan_and_clean_snowball_duplicates(
        fake_drive,
        folder_id="folder-snowball-25",
        persons=registry_persons,
        canonical_filenames_by_uid={foreign_uid: "研究卡_合成外援萨林_广东东阳光_2026-2027_CURRENT.md"},
        execute=False,
    )
    assert plan["executed"] is False
    assert fake_drive.trashed_ids == [] and fake_drive.deleted_ids == []
    planned_ids = {item["id"] for item in plan["planned_archives"]}
    assert planned_ids == {"f-dup-old", "f-reporter"}, f"Unexpected dry-run archive plan: {plan}"

    # Execute: trashes only duplicate & non-player cards, never hard-deletes
    exec_res = plan_and_clean_snowball_duplicates(
        fake_drive,
        folder_id="folder-snowball-25",
        persons=registry_persons,
        canonical_filenames_by_uid={foreign_uid: "研究卡_合成外援萨林_广东东阳光_2026-2027_CURRENT.md"},
        execute=True,
    )
    assert exec_res["executed"] is True
    assert set(fake_drive.trashed_ids) == {"f-dup-old", "f-reporter"}
    assert fake_drive.deleted_ids == []


# ---------------------------------------------------------------------------
# ENG-272-E5: Version bump 2.7.2 & modularity line ceilings
# ---------------------------------------------------------------------------


def test_req272_e5_version_and_module_line_ceiling_guard() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == cba_kb.__version__
    assert tuple(int(x) for x in cba_kb.__version__.split(".")[:3]) >= (2, 8, 1)

    pipeline_lines = len((SRC_PKG / "refresh_stages" / "pipeline.py").read_text(encoding="utf-8").splitlines())
    entity_lines = len((SRC_PKG / "mcp_domains" / "entity_and_roster.py").read_text(encoding="utf-8").splitlines())
    assert pipeline_lines <= 1500, f"pipeline.py exceeded 1500-line ceiling: {pipeline_lines}"
    assert entity_lines <= 1200, f"entity_and_roster.py exceeded 1200-line ceiling: {entity_lines}"
