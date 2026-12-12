"""REQ-274 (v2.7.4 · Phase 3 Stage 2.1) Stage A frozen acceptance tests.

100% synthetic/desensitized fixtures. Zero writes to private instance, Oracle, or Google Drive.
Falsifies Release v2.7.3.post1 (fe484dceca1296bd54feadeb26de3e1f309e02e3) across ENG-274-E1 ~ E5:
- T274-01 (E1): Deterministic 4-tier authority grading for evidence_chunks (OFFICIAL_CBA /
  STATE_MEDIA / CLUB_OFFICIAL / MEDIA_CHRONICLER / PREGAME_CONSENSUS_SNAPSHOT / SELF_STATEMENT),
  fixing mislabeled [D·当事人自述] on 2025 5v5/3x3 registration notices and preserving 100% youth equality.
- T274-02 (E2): Physical split of physical_combine_metrics.jsonl and internal_full / non-PUBLIC_QUOTE_ALLOWED
  evidence_chunks/content_envelopes into HMAC-attested optional internal_overlay.tar.gz while
  shared_core.tar.gz stays strictly zero-byte for combine & internal_full rows; dual-mode load
  (with valid overlay for internal tiers, without overlay for public tier, and fail-closed on tamper).
- T274-03 (E3): get_club_roster & get_game_dossier light up ruleset_version (raw_sha256/ruleset_id/
  effective_from/is_primary_cba_ruleset/CBA_5V5 priority) + active_rulesets[]; identity resolution
  transparently splits minted_historical_seed_count, bridged_existing_pers_count, grassroots_bridged_count
  and signing_audit_summary across refresh_receipt.json & kb_status; COL v1.0.3 sourced
  person_relationships.jsonl (adult & youth equality) and supplying_unit != native_place verified.
- T274-04 (E4): kb_status and HTTP /healthz expose desensitized domain_slo (row_count, row_delta,
  zero_growth_days, shenzhen_orthogonal_net_7d, slo_warnings), support approved/ sibling fallback
  probe & CBA_KB_APPROVED_RUNTIME_DIR priority, and deploy/oracle/ declares CBA_KB_APPROVED_RUNTIME_DIR.
- T274-05 (E5): docs/contracts/cross_repo_contract_v3.json + stdlib validator, test_req269 line-count
  ceilings & naming hard locks, 11-tool lock, and package version >= (2, 7, 4).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import tarfile
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

import cba_kb
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.club_sharding import build_sharded_bundle, find_shard_attestation_key
from cba_kb.evidence_search import build_evidence_corpus_records, classify_evidence_grade_and_badge, search_evidence_corpus
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import TIERED_TOOL_DEFINITIONS, KnowledgeDataset, probe_upstream_collector_health

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
SEASON_2627 = "2026-2027"
SEASON_2526 = "2025-2026"
PUBLIC_AUTH = AuthContext("public", "test-req274-pub", "test:public", True)
SCOUT_AUTH = AuthContext("club_scout", "test-req274-scout", "test:scout", True)
OWNER_AUTH = AuthContext("owner", "test-req274-owner", "test:owner", True)

_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")


def _ver_tuple(v: str) -> Tuple[int, ...]:
    parts = [int(x) for x in re.findall(r"\d+", str(v or ""))]
    return tuple(parts)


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


def _all_21_orgs() -> List[Dict[str, Any]]:
    orgs: List[Dict[str, Any]] = []
    for spec in _CLUB_SPECS:
        entry: Dict[str, Any] = {
            "organization_id": spec.organization_id,
            "canonical_name": spec.canonical_name,
            "short_name": spec.short_name,
            "aliases": list(
                dict.fromkeys([spec.canonical_name, spec.short_name, *spec.short_names, *spec.predecessors])
            ),
            "status": spec.status,
            "seasons": [SEASON_2627] if spec.status != "HISTORICAL_DISSOLVED" else [SEASON_2526],
        }
        if spec.organization_id == SZ_ORG:
            entry["cba_team_id"] = "29120"
        elif spec.organization_id == GD_ORG:
            entry["cba_team_id"] = "29124"
        orgs.append(entry)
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


def _rpc_call(server: TieredKnowledgeMCPServer, tool_name: str, arguments: Dict[str, Any], *, auth: AuthContext = PUBLIC_AUTH) -> Dict[str, Any]:
    return server.dataset.call_tool(tool_name, arguments, auth_context=auth)


# ---------------------------------------------------------------------------
# T274-01 (E1): evidence_chunks 4-tier authority grading & youth equality
# ---------------------------------------------------------------------------
def test_req274_e1_evidence_chunks_four_tier_authority_grading_and_youth_equality() -> None:
    # Direct classification across all 4 tiers + pregame consensus
    g_reg, b_reg, ep_reg = classify_evidence_grade_and_badge(
        {
            "source_kind": "evidence_chunk",
            "authority_tier": "OFFICIAL_CBA",
            "title": "2025年全国五人制与三人制运动员注册公示（含深圳青年梯队）",
            "epistemic_status": "OFFICIAL_FACT",
        },
        domain="evidence_chunks",
    )
    assert g_reg == "A"
    assert b_reg in ("[A·官方注册公示]", "[A·CBA注册公示]")
    assert ep_reg == "OFFICIAL_FACT"

    g_doc, b_doc, ep_doc = classify_evidence_grade_and_badge(
        {
            "source_kind": "evidence_chunk",
            "authority_tier": "OFFICIAL_CBA",
            "title": "CBA联赛2026-2027赛季球员注册与薪资管理规定白皮书",
            "epistemic_status": "OFFICIAL_FACT",
        },
        domain="evidence_chunks",
    )
    assert g_doc == "A"
    assert b_doc in ("[A·官方文献]", "[A·CBA注册公示]", "[A·官方注册公示]")
    assert ep_doc == "OFFICIAL_FACT"

    g_state, b_state, ep_state = classify_evidence_grade_and_badge(
        {
            "source_kind": "evidence_chunk",
            "authority_tier": "STATE_MEDIA",
            "title": "新华社：深圳新世纪青训体系新赛季观察",
        },
        domain="evidence_chunks",
    )
    assert (g_state, b_state, ep_state) == ("B", "[B·权威央媒]", "AUTHORITATIVE_MEDIA_REPORT")

    g_club, b_club, ep_club = classify_evidence_grade_and_badge(
        {
            "source_kind": "evidence_chunk",
            "authority_tier": "CLUB_OFFICIAL",
            "title": "深圳新世纪烈豹俱乐部官方训练营通告",
        },
        domain="evidence_chunks",
    )
    assert (g_club, b_club, ep_club) == ("C", "[C·俱乐部官方]", "ATTRIBUTED_REPORT")

    g_media, b_media, ep_media = classify_evidence_grade_and_badge(
        {
            "source_kind": "evidence_chunk",
            "authority_tier": "MEDIA_CHRONICLER",
            "title": "专业篮球媒体深度复盘：季后赛防守轮转",
        },
        domain="evidence_chunks",
    )
    assert (g_media, b_media, ep_media) == ("C", "[C·专业媒体]", "ATTRIBUTED_REPORT")

    g_cons, b_cons, ep_cons = classify_evidence_grade_and_badge(
        {
            "source_kind": "evidence_chunk",
            "content_kind": "PREGAME_CONSENSUS_SNAPSHOT",
            "title": "赛前一致预期快照：深圳对广东",
        },
        domain="evidence_chunks",
    )
    assert (g_cons, b_cons, ep_cons) == ("C", "[C·赛前一致预期]", "REFERENCE_BENCHMARK")

    g_self, b_self, ep_self = classify_evidence_grade_and_badge(
        {
            "source_kind": "social_post",
            "post_id": "POST-274-SELF",
            "person_uid": "PERS-274-ADULT",
            "account_type": "PERSONAL",
            "title": "球员个人社媒动态",
        },
        domain="social_posts",
    )
    assert (g_self, b_self, ep_self) == ("D", "[D·当事人自述]", "SELF_STATEMENT")

    # End-to-end corpus indexing + public search for 2025 5v5/3x3 youth registration chunk
    reg_text = "2025全国五人制注册公示：青年梯队注册球员林青苗（PERS-274-YOUTH，2009-05-14出生）完成深圳梯队注册。"
    reg_sha = hashlib.sha256(reg_text.encode("utf-8")).hexdigest()
    state_text = "权威央媒专访报道：深圳青年梯队与一队联动备战新赛季。"
    state_sha = hashlib.sha256(state_text.encode("utf-8")).hexdigest()

    docs = build_evidence_corpus_records(
        stories=[],
        evidence_files={f"evidence/{reg_sha}.txt": reg_text.encode("utf-8"), f"evidence/{state_sha}.txt": state_text.encode("utf-8")},
        evidence_chunks=[
            {
                "chunk_id": "CHK-274-YOUTH-REG",
                "doc_uid": "DOC-274-YOUTH-REG",
                "title": "2025全国五人/三人制运动员注册公示",
                "text": reg_text,
                "raw_sha256": reg_sha,
                "text_sha256": reg_sha,
                "authority_tier": "OFFICIAL_CBA",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "epistemic_status": "OFFICIAL_FACT",
                "organization_ids": [SZ_ORG],
                "person_uids": ["PERS-274-YOUTH"],
                "published_at": "2025-09-01",
            },
            {
                "chunk_id": "CHK-274-STATE-MEDIA",
                "doc_uid": "DOC-274-STATE-MEDIA",
                "title": "央媒赛季前瞻报道",
                "text": state_text,
                "raw_sha256": state_sha,
                "text_sha256": state_sha,
                "authority_tier": "STATE_MEDIA",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "organization_ids": [SZ_ORG],
                "published_at": "2026-10-10",
            },
        ],
        verified_shas={reg_sha, state_sha},
    )

    pub_res = search_evidence_corpus(docs, "林青苗", tier="public")
    assert pub_res["total_matches"] >= 1
    hit = pub_res["matches"][0]
    assert hit["evidence_grade"] == "A"
    assert hit["source_badge"] == "[A·官方注册公示]"
    assert hit["source_badge"] != "[D·当事人自述]"
    assert "林青苗" in hit["snippet"] and "2009-05-14" in hit["snippet"]

    state_res = search_evidence_corpus(docs, "权威央媒专访", tier="public")
    assert state_res["total_matches"] >= 1
    assert state_res["matches"][0]["evidence_grade"] == "B"
    assert state_res["matches"][0]["source_badge"] == "[B·权威央媒]"


# ---------------------------------------------------------------------------
# T274-02 (E2): Physical split into public shared_core + internal_overlay.tar.gz
# ---------------------------------------------------------------------------
def test_req274_e2_physical_internal_overlay_split_and_dual_mode_load(tmp_path: Path) -> None:
    src = tmp_path / "staging_src"
    out = tmp_path / "shards_out"
    src.mkdir(parents=True)

    pub_text = "2025全国五人制注册公示：青年球员赵星河（2009-08-21）公开注册信息。"
    pub_sha = _write_evidence(src, pub_text)
    priv_text = "内部体测机密备忘录：禁止公开外传的体脂率复测记录 8.4%。"
    priv_sha = _write_evidence(src, priv_text)

    _write_json(src / "operational_checkpoint.json", {
        "release_id": "rel-274-e2",
        "observed_until": "2026-12-10",
        "target_season": SEASON_2627,
        "verified_evidence_shas": [pub_sha, priv_sha],
    })
    _write_json(src / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(src / "person_registry.json", {
        "persons": [
            {
                "person_uid": "PERS-274-YOUTH-E2",
                "canonical_name": "赵星河",
                "birth_date": "2009-08-21",
                "primary_organization_id": SZ_ORG,
                "current_club": "深圳新世纪",
                "role_tenures": [{"organization_id": SZ_ORG, "season": SEASON_2627, "role": "PLAYER"}],
            }
        ]
    })
    _write_json(src / "person_bio_profiles.json", {
        "profiles": [{"person_uid": "PERS-274-YOUTH-E2", "birth_date": "2009-08-21"}]
    })
    _write_jsonl(src / "physical_combine_metrics.jsonl", [
        {
            "record_id": "COMB-274-1",
            "person_uid": "PERS-274-YOUTH-E2",
            "season": SEASON_2627,
            "height_cm": 196.5,
            "wingspan_cm": 204.0,
            "body_fat_pct": 8.4,
            "visibility": "internal_full",
        }
    ])
    _write_jsonl(src / "evidence_chunks.jsonl", [
        {
            "chunk_id": "CHK-274-PUB",
            "doc_uid": "DOC-274-PUB",
            "title": "2025全国五人制注册公示",
            "text": pub_text,
            "raw_sha256": pub_sha,
            "text_sha256": pub_sha,
            "authority_tier": "OFFICIAL_CBA",
            "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
            "epistemic_status": "OFFICIAL_FACT",
            "organization_ids": [SZ_ORG],
            "person_uids": ["PERS-274-YOUTH-E2"],
        },
        {
            "chunk_id": "CHK-274-PRIV",
            "doc_uid": "DOC-274-PRIV",
            "title": "内部体测机密备忘录",
            "text": priv_text,
            "raw_sha256": priv_sha,
            "text_sha256": priv_sha,
            "authority_tier": "CLUB_OFFICIAL",
            "visibility": "internal_full",
            "usage_rights_stage": "INTERNAL_MODEL_ALLOWED",
            "organization_ids": [SZ_ORG],
            "person_uids": ["PERS-274-YOUTH-E2"],
        },
    ])
    _write_jsonl(src / "content_envelopes.jsonl", [
        {
            "envelope_id": "ENV-274-PUB",
            "title": "公开赛事快讯",
            "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
            "excerpt": "深圳青年梯队公开赛事简报。",
        },
        {
            "envelope_id": "ENV-274-PRIV",
            "title": "内部球探私密笔记",
            "visibility": "internal_full",
            "usage_rights_stage": "INTERNAL_MODEL_ALLOWED",
            "excerpt": "球探内部私密评估：严禁公开。",
        },
    ])

    key = hashlib.sha256(b"req274-test-attestation-key-material").digest()
    key_file = tmp_path / ".shards_out.shard-attestation-key"
    key_file.write_bytes(key)
    os.chmod(key_file, 0o600)

    manifest = build_sharded_bundle(src, out, attestation_key=key)

    # 1. Verify internal_overlay.tar.gz exists and is attested in shard_manifest.json
    overlay_path = out / "internal_overlay.tar.gz"
    assert overlay_path.is_file(), "internal_overlay.tar.gz must be created"
    assert "internal_overlay" in manifest
    ov_meta = manifest["internal_overlay"]
    assert ov_meta["path"] == "internal_overlay.tar.gz"
    assert re.fullmatch(r"[0-9a-f]{64}", str(ov_meta["sha256"]))
    assert int(ov_meta["size_bytes"]) == overlay_path.stat().st_size
    assert isinstance(ov_meta.get("member_row_counts"), dict)
    assert ov_meta["member_row_counts"].get("physical_combine_metrics.jsonl", 0) == 1
    assert re.fullmatch(r"[0-9a-f]{64}", str(ov_meta.get("hmac_sha256") or ""))

    # 2. Verify shared_core.tar.gz has ZERO bytes of combine metrics or internal_full rows on disk
    with tarfile.open(out / "shared_core.tar.gz", "r:gz") as tf:
        core_names = set(tf.getnames())
        assert "physical_combine_metrics.jsonl" not in core_names
        assert "person_registry.json" in core_names
        reg_bytes = tf.extractfile("person_registry.json").read().decode("utf-8")
        assert "赵星河" in reg_bytes and "2009-08-21" in reg_bytes
        if "evidence_chunks.jsonl" in core_names:
            chunk_bytes = tf.extractfile("evidence_chunks.jsonl").read().decode("utf-8")
            assert "CHK-274-PUB" in chunk_bytes
            assert "CHK-274-PRIV" not in chunk_bytes
            assert "内部体测机密备忘录" not in chunk_bytes
        if "content_envelopes.jsonl" in core_names:
            env_bytes = tf.extractfile("content_envelopes.jsonl").read().decode("utf-8")
            assert "ENV-274-PUB" in env_bytes
            assert "ENV-274-PRIV" not in env_bytes

    # 3. Dual-mode load WITH valid overlay: internal tier sees combine & internal chunk; public blocks both
    ds_full = KnowledgeDataset.from_shards(out)
    assert len(ds_full.physical_combine_metrics) == 1
    pub_search = ds_full.call_tool("search_evidence", {"query": "内部体测机密备忘录"}, auth_context=PUBLIC_AUTH)
    assert pub_search["total_matches"] == 0
    owner_search = ds_full.call_tool("search_evidence", {"query": "内部体测机密备忘录"}, auth_context=OWNER_AUTH)
    assert owner_search["total_matches"] >= 1
    pub_dossier = ds_full.call_tool("get_person_dossier", {"person_uid": "PERS-274-YOUTH-E2"}, auth_context=PUBLIC_AUTH)
    assert pub_dossier["person"]["birth_date"] == "2009-08-21"
    assert not pub_dossier.get("physical_combine_metrics")

    # 4. Tampered overlay MUST fail closed!
    orig_overlay_bytes = overlay_path.read_bytes()
    overlay_path.write_bytes(orig_overlay_bytes + b"TAMPER")
    with pytest.raises(ValueError):
        KnowledgeDataset.from_shards(out)

    # 5. Physically delete internal_overlay.tar.gz -> public mode still loads 100% cleanly!
    overlay_path.unlink()
    ds_pub_only = KnowledgeDataset.from_shards(out)
    assert len(ds_pub_only.physical_combine_metrics) == 0
    pub_dossier2 = ds_pub_only.call_tool("get_person_dossier", {"person_uid": "PERS-274-YOUTH-E2"}, auth_context=PUBLIC_AUTH)
    assert pub_dossier2["person"]["canonical_name"] == "赵星河"
    assert pub_dossier2["person"]["birth_date"] == "2009-08-21"
    pub_reg_search = ds_pub_only.call_tool("search_evidence", {"query": "赵星河"}, auth_context=PUBLIC_AUTH)
    assert pub_reg_search["total_matches"] >= 1
    assert pub_reg_search["matches"][0]["source_badge"] == "[A·官方注册公示]"


# ---------------------------------------------------------------------------
# T274-03 (E3): ruleset_version + active_rulesets + 3 transparent identity metrics + COL v1.0.3
# ---------------------------------------------------------------------------
def test_req274_e3_ruleset_version_identity_metrics_and_col103_relationships_supplying_unit(tmp_path: Path) -> None:
    inst = tmp_path / "instance"
    out = tmp_path / "engine_out"
    inst.mkdir(parents=True)

    # Evidence files
    rs_primary_sha = _write_evidence(inst, "CBA 2026-2027 5V5 主规章：球员注册、工资帽与外援出场规则。")
    rs_aux_sha = _write_evidence(inst, "2026-2027 纪律处罚补充细则。")
    rel_adult_sha = _write_evidence(inst, "俱乐部官方公告：成人球员陈大勇与主教练陈建国系父子关系。")
    rel_youth_sha = _write_evidence(inst, "俱乐部官方公告：青年梯队球员周小满（2009-03-18）系前球员周志强之子。")
    dec_sha = _write_evidence(inst, "2019-2020及2026-2027注册公示对照：确认老将与草根升一队身份。")

    _write_json(inst / "operational_checkpoint.json", {
        "release_id": "rel-274-e3",
        "observed_until": "2026-12-10",
        "target_season": SEASON_2627,
        "schema_version": "2.7.4",
    })
    _write_json(inst / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(inst / "person_registry.json", {
        "persons": [
            {
                "person_uid": "PERS-274-ADULT",
                "canonical_name": "陈大勇",
                "birth_date": "1998-04-12",
                "primary_organization_id": SZ_ORG,
                "current_club": "深圳新世纪",
                "role_tenures": [{"organization_id": SZ_ORG, "season": SEASON_2627, "role": "PLAYER"}],
            },
            {
                "person_uid": "PERS-274-COACH",
                "canonical_name": "陈建国",
                "birth_date": "1972-11-05",
                "primary_organization_id": SZ_ORG,
                "current_club": "深圳新世纪",
                "role_tenures": [{"organization_id": SZ_ORG, "season": SEASON_2627, "role": "HEAD_COACH"}],
            },
            {
                "person_uid": "PERS-274-YOUTH",
                "canonical_name": "周小满",
                "birth_date": "2009-03-18",
                "primary_organization_id": SZ_ORG,
                "current_club": "深圳新世纪",
                "role_tenures": [{"organization_id": SZ_ORG, "season": SEASON_2627, "role": "PLAYER"}],
            },
            {
                "person_uid": "PERS-274-VETERAN",
                "canonical_name": "刘远山",
                "birth_date": "1995-07-07",
                "primary_organization_id": SZ_ORG,
                "current_club": "深圳新世纪",
                "role_tenures": [{"organization_id": SZ_ORG, "season": SEASON_2627, "role": "PLAYER"}],
            },
        ]
    })
    _write_json(inst / "person_bio_profiles.json", {
        "profiles": [
            {
                "person_uid": "PERS-274-YOUTH",
                "birth_date": "2009-03-18",
                "native_place": "黑龙江哈尔滨",
                "supplying_unit": "深圳新世纪青年队",
            }
        ]
    })
    _write_json(inst / "club_season_roster_ledger.json", {
        "records": [
            {
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "person_uid": "PERS-274-ADULT",
                "player_name": "陈大勇",
                "contract_type": "C",
            },
            {
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "person_uid": "PERS-274-YOUTH",
                "player_name": "周小满",
                "contract_type": "A1",
            },
            {
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "person_uid": "PERS-274-VETERAN",
                "player_name": "刘远山",
                "contract_type": "D",
            },
        ]
    })
    _write_json(inst / "registration_time_slices.json", {"records": []})
    _write_json(inst / "staff_snapshots.json", {"records": []})
    _write_json(inst / "story_records.json", {"records": []})
    _write_json(inst / "social_profiles.json", {"profiles": []})
    _write_json(inst / "social_posts.json", {"records": []})
    _write_json(inst / "career_stats.json", {"season_stats": [], "game_logs": []})
    _write_json(inst / "overseas_tenures.json", {"records": []})
    _write_json(inst / "domain_coverage.json", _domain_coverage_payload("2026-12-10T06:00:00Z"))

    # Multiple rulesets in same season using raw_sha256 + ruleset_id + effective_from + is_primary_cba_ruleset
    _write_jsonl(inst / "ruleset_versions.jsonl", [
        {
            "ruleset_id": "RULE-2627-DISCIPLINE",
            "ruleset_version": "CBA-DISCIPLINE-2026-v1",
            "season": SEASON_2627,
            "effective_from": "2026-09-01",
            "is_primary_cba_ruleset": False,
            "raw_sha256": rs_aux_sha,
            "title": "2026-2027赛季纪律准则",
        },
        {
            "ruleset_id": "RULE-2627-CBA_5V5-MAIN",
            "ruleset_version": "CBA-5V5-2026-2027-v2",
            "season": SEASON_2627,
            "effective_from": "2026-09-01",
            "is_primary_cba_ruleset": True,
            "raw_sha256": rs_primary_sha,
            "title": "2026-2027赛季CBA联赛主规章",
        },
    ])

    # Match result for get_game_dossier ruleset_version test
    _write_jsonl(inst / "match_results.jsonl", [
        {
            "game_id": "GAME-274-SZ-GD",
            "season": SEASON_2627,
            "game_date": "2026-11-15",
            "status": "FINAL",
            "home_team": SZ_ORG,
            "away_team": GD_ORG,
            "home_score": 102,
            "away_score": 98,
            "captured_at": "2026-11-15T14:30:00Z",
        }
    ])

    # COL v1.0.3 sourced person_relationships.jsonl (adult & youth equality)
    _write_jsonl(inst / "person_relationships.jsonl", [
        {
            "relationship_id": "REL-274-ADULT",
            "person_uid": "PERS-274-ADULT",
            "related_person_uid": "PERS-274-COACH",
            "related_name": "陈建国",
            "relation_type": "FATHER",
            "source_type": "OFFICIAL_ANNOUNCEMENT",
            "raw_sha256": rel_adult_sha,
            "quote_span": "成人球员陈大勇与主教练陈建国系父子关系",
            "visibility": "public_safe",
        },
        {
            "relationship_id": "REL-274-YOUTH",
            "person_uid": "PERS-274-YOUTH",
            "related_name": "周志强",
            "relation_type": "FATHER",
            "source_type": "OFFICIAL_ANNOUNCEMENT",
            "raw_sha256": rel_youth_sha,
            "quote_span": "青年梯队球员周小满系前球员周志强之子",
            "visibility": "public_safe",
        },
    ])

    # Historical master rows + signed resolver_decisions (1 minted PERS-HIST-*, 1 bridged existing PERS-*, 1 grassroots bridge)
    # Include same-second batch timestamp + individual timestamp to verify signing_audit_summary
    _write_jsonl(inst / "master_rows.jsonl", [
        {
            "record_key": "RK-274-ACT-ADULT",
            "season": SEASON_2627,
            "organization_id": SZ_ORG,
            "club_official": "深圳新世纪",
            "player_name": "陈大勇",
            "person_uid": "PERS-274-ADULT",
            "contract_category": "C",
            "identity_track": "VERIFIED_PERS",
        },
        {
            "record_key": "RK-274-ACT-YOUTH",
            "season": SEASON_2627,
            "organization_id": SZ_ORG,
            "club_official": "深圳新世纪",
            "player_name": "周小满",
            "person_uid": "PERS-274-YOUTH",
            "contract_category": "A1",
            "identity_track": "VERIFIED_PERS",
        },
        {
            "record_key": "RK-274-ACT-VET",
            "season": SEASON_2627,
            "organization_id": SZ_ORG,
            "club_official": "深圳新世纪",
            "player_name": "刘远山",
            "person_uid": "PERS-274-VETERAN",
            "contract_category": "D",
            "identity_track": "VERIFIED_PERS",
        },
        {
            "record_key": "RK-274-HIST-1",
            "season": "2018-2019",
            "organization_id": SZ_ORG,
            "club_official": "深圳新世纪",
            "player_name": "宋老将",
            "person_uid": None,
            "identity_track": "UNDECIDED",
        },
        {
            "record_key": "RK-274-EXIST-1",
            "season": "2019-2020",
            "organization_id": SZ_ORG,
            "club_official": "深圳新世纪",
            "player_name": "刘远山",
            "person_uid": None,
            "identity_track": "UNDECIDED",
        },
    ])
    _write_jsonl(inst / "resolver_decisions.jsonl", [
        {
            "decision_id": "DEC-274-MINT-1",
            "bridge_scope": "HISTORICAL_SHENZHEN_SINGLE_CLUB",
            "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
            "record_key": "RK-274-HIST-1",
            "target_uid": "PERS-HIST-27400001",
            "player_name": "宋老将",
            "organization_id": SZ_ORG,
            "season": "2018-2019",
            "evidence_sha256": dec_sha,
            "signed_by": "reviewer_alpha",
            "signed_at": "2026-12-10T10:00:00Z",
        },
        {
            "decision_id": "DEC-274-EXIST-1",
            "bridge_scope": "EXISTING_REGISTRY_PERS",
            "decision": "BRIDGE_EXISTING_PERS",
            "record_key": "RK-274-EXIST-1",
            "target_uid": "PERS-274-VETERAN",
            "player_name": "刘远山",
            "organization_id": SZ_ORG,
            "season": "2019-2020",
            "evidence_sha256": dec_sha,
            "signed_by": "reviewer_alpha",
            "signed_at": "2026-12-10T10:00:00Z",
        },
        {
            "decision_id": "DEC-274-GRASS-1",
            "decision": "CONFIRMED_SAME_PERSON",
            "source_uid": "PERS-GRASS-27400001",
            "target_uid": "PERS-274-YOUTH",
            "evidence_sha256": dec_sha,
            "signed_by": "reviewer_beta",
            "signed_at": "2026-12-10T10:05:12Z",
        },
    ])

    _write_manifest(inst)
    receipt = refresh_instance_shards(inst, out, build_single_bundle=False, local_archive_viewer=False)

    # 1. Verify 3 transparent identity resolution metrics in refresh_receipt.json
    assert receipt.get("minted_historical_seed_count") == 1
    assert receipt.get("bridged_existing_pers_count") == 1
    assert receipt.get("grassroots_bridged_count") == 1
    id_metrics = receipt.get("identity_resolution_metrics") or {}
    assert id_metrics.get("minted_historical_seed_count") == 1
    assert id_metrics.get("bridged_existing_pers_count") == 1
    assert id_metrics.get("grassroots_bridged_count") == 1
    audit_sum = id_metrics.get("signing_audit_summary") or {}
    assert audit_sum.get("same_second_batch_count", 0) >= 2
    assert audit_sum.get("per_row_signed_count", 0) >= 1

    # 2. Load via MCP shards and verify kb_status, get_club_roster, get_game_dossier, get_person_dossier
    ds = KnowledgeDataset.from_shards(out / "shards")
    server = TieredKnowledgeMCPServer(ds)

    status = _rpc_call(server, "kb_status", {})
    st_id_metrics = status.get("identity_resolution_metrics") or {}
    assert st_id_metrics.get("minted_historical_seed_count") == 1
    assert st_id_metrics.get("bridged_existing_pers_count") == 1
    assert st_id_metrics.get("grassroots_bridged_count") == 1

    roster = _rpc_call(server, "get_club_roster", {"club": SZ_ORG, "season": SEASON_2627})
    assert roster["ruleset_version"] == "CBA-5V5-2026-2027-v2"
    active_rs = roster.get("active_rulesets") or []
    assert len(active_rs) == 2
    assert active_rs[0]["ruleset_version"] == "CBA-5V5-2026-2027-v2"
    assert active_rs[0]["is_primary_cba_ruleset"] is True

    game = _rpc_call(server, "get_game_dossier", {"game_id": "GAME-274-SZ-GD"})
    assert game["ruleset_version"] == "CBA-5V5-2026-2027-v2"

    # 3. Verify COL v1.0.3 sourced relationships (adult & youth equality) and supplying_unit != native_place
    adult_dos = _rpc_call(server, "get_person_dossier", {"person_uid": "PERS-274-ADULT"})
    assert any(r.get("related_person_uid") == "PERS-274-COACH" for r in (adult_dos.get("relationships") or []))

    youth_dos = _rpc_call(server, "get_person_dossier", {"person_uid": "PERS-274-YOUTH"})
    assert youth_dos["person"]["birth_date"] == "2009-03-18"
    assert any(r.get("related_name") == "周志强" for r in (youth_dos.get("relationships") or []))
    origins = youth_dos.get("origins") or {}
    assert origins.get("native_place") == "黑龙江哈尔滨"
    assert origins.get("supplying_unit") == "深圳新世纪青年队"
    assert origins.get("native_place") != origins.get("supplying_unit")


# ---------------------------------------------------------------------------
# T274-04 (E4): kb_status & /healthz desensitized domain_slo + approved/ fallback + Oracle mcp.env
# ---------------------------------------------------------------------------
def test_req274_e4_domain_slo_healthz_approved_fallback_and_oracle_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = tmp_path / "runtime"
    approved = runtime / "approved"
    shards = runtime / "engine_current" / "shards"
    approved.mkdir(parents=True)
    shards.mkdir(parents=True)

    _write_json(approved / "source_health.json", {
        "last_status": "SUCCEEDED",
        "consecutive_failures": 0,
        "last_attempt_at": "2026-12-10T08:00:00Z",
        "last_success_at": "2026-12-10T08:00:00Z",
        "domain_slo": {
            "domains": {
                "match_results": {"row_count": 420, "row_delta": 12, "zero_growth_days": 0},
                "news_articles": {"row_count": 980, "row_delta": 0, "zero_growth_days": 4},
            },
            "shenzhen_orthogonal_net_7d": 15,
            "slo_warnings": [
                "ZERO_GROWTH_WARNING: news_articles /opt/private/secret/collector.log",
                "SHENZHEN_SLO_OK",
            ],
        },
    })
    _write_jsonl(approved / "runs.jsonl", [
        {"status": "SUCCEEDED", "finished_at": "2026-12-10T08:00:00Z"}
    ])

    # 1. Sibling fallback from engine_current/shards -> ../approved/
    monkeypatch.delenv("CBA_KB_APPROVED_RUNTIME_DIR", raising=False)
    probed = probe_upstream_collector_health(shard_dir=shards)
    assert probed["last_status"] == "SUCCEEDED"
    slo = probed.get("domain_slo")
    assert isinstance(slo, dict)
    assert slo["domains"]["match_results"]["row_count"] == 420
    assert slo["domains"]["match_results"]["row_delta"] == 12
    assert slo["domains"]["news_articles"]["zero_growth_days"] == 4
    assert slo["shenzhen_orthogonal_net_7d"] == 15
    warnings = slo.get("slo_warnings") or []
    assert len(warnings) >= 1
    for w in warnings:
        assert "/opt/private" not in w
        assert "collector.log" not in w

    # 2. Priority override via CBA_KB_APPROVED_RUNTIME_DIR
    env_approved = tmp_path / "env_approved"
    env_approved.mkdir(parents=True)
    _write_json(env_approved / "source_health.json", {
        "last_status": "SUCCEEDED",
        "consecutive_failures": 0,
        "domain_slo": {
            "domains": {"match_results": {"row_count": 500, "row_delta": 80, "zero_growth_days": 0}},
            "shenzhen_orthogonal_net_7d": 22,
            "slo_warnings": [],
        },
    })
    monkeypatch.setenv("CBA_KB_APPROVED_RUNTIME_DIR", str(env_approved))
    probed_env = probe_upstream_collector_health(shard_dir=shards)
    assert probed_env["domain_slo"]["shenzhen_orthogonal_net_7d"] == 22
    assert probed_env["domain_slo"]["domains"]["match_results"]["row_count"] == 500

    # 3. Verify kb_status and HTTP /healthz both expose desensitized domain_slo
    src = tmp_path / "mini_src"
    src.mkdir(parents=True)
    _write_json(src / "operational_checkpoint.json", {"release_id": "rel-274-e4", "observed_until": "2026-12-10"})
    _write_json(src / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(src / "person_registry.json", {"persons": []})
    ds = KnowledgeDataset.from_data_dir(src)
    ds._shard_dir = shards
    server = TieredKnowledgeMCPServer(ds)

    kb_st = _rpc_call(server, "kb_status", {})
    assert kb_st["upstream_collector_health"]["domain_slo"]["shenzhen_orthogonal_net_7d"] == 22
    assert kb_st.get("domain_slo", {}).get("shenzhen_orthogonal_net_7d") == 22

    code, _hdrs, body = handle_mcp_http_request(server, "GET", "/healthz", {}, b"")
    assert code == 200
    hz = json.loads(body.decode("utf-8"))
    assert hz["upstream_collector_health"]["domain_slo"]["shenzhen_orthogonal_net_7d"] == 22
    assert hz.get("domain_slo", {}).get("shenzhen_orthogonal_net_7d") == 22

    # 4. Oracle deploy templates declare CBA_KB_APPROVED_RUNTIME_DIR=/opt/cba-kb/instance/runtime/approved
    oracle_dir = REPO_ROOT / "deploy" / "oracle"
    oracle_texts = "\n".join(p.read_text(encoding="utf-8") for p in sorted(oracle_dir.iterdir()) if p.is_file())
    assert "CBA_KB_APPROVED_RUNTIME_DIR=/opt/cba-kb/instance/runtime/approved" in oracle_texts


# ---------------------------------------------------------------------------
# T274-05 (E5): cross_repo_contract_v3.json + stdlib validator + line/tool locks + version >= 2.7.4
# ---------------------------------------------------------------------------
def test_req274_e5_cross_repo_contract_v3_module_ceilings_and_version_lock() -> None:
    contract_path = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3.json"
    assert contract_path.is_file(), "docs/contracts/cross_repo_contract_v3.json must exist"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))

    from cba_kb.mcp_domains.rulesets_and_slo import validate_cross_repo_contract_v3

    errors = validate_cross_repo_contract_v3(contract)
    assert errors == [], f"cross_repo_contract_v3.json validation failed: {errors}"
    assert _ver_tuple(contract["upstream_collector_min_version"]) >= (1, 0, 3)
    assert _ver_tuple(contract["engine_min_version"]) >= (2, 7, 4)

    # Negative check on validator
    bad_errors = validate_cross_repo_contract_v3({"contract_version": "0.0.0"})
    assert len(bad_errors) >= 1

    # Line count ceilings & T2 naming guardrails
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

    # 11-tool hard lock & zero third-party runtime dependencies
    assert len(TIERED_TOOL_DEFINITIONS) == 11
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"].get("dependencies", []) == []

    # Monotonic version assertion >= (2, 7, 4)
    assert _ver_tuple(pyproject["project"]["version"]) >= (2, 7, 4)
    assert _ver_tuple(cba_kb.__version__) >= (2, 7, 4)
