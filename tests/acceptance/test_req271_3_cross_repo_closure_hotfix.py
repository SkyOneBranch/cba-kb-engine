"""REQ-271-3 (v2.7.1-3 / Tag v2.7.1.post3) Stage A frozen acceptance tests.

100% cleanroom synthetic fixtures in tmp_path. Zero private paths, real IPs, or network calls.
Falsifies baseline v2.7.1-1 (b68dcc2a229de6747cd09e4e2c7d9b219b2413d6) across ENG-2713-M1 ~ M3:
- M1: Manifest-attested public evidence_chunks admission (text_sha256 + authority_tier whitelist +
  revocation enforcement + KnowledgeDataset fallback) & fail-closed privacy/tamper/revocation gates.
- M2: get_game_dossier match_header.{phase, round} dual-key support, enrich_standing_context
  reg_wins/reg_losses/reg_rank/regular_season.* (0 wins != None), and causal FINAL-match fallback
  without leaking restricted standings (v2.6.8 B2).
- M3: Gate A resolver_decisions.draft.jsonl enum compatibility (BRIDGE_EXISTING_PERS /
  MINT_HISTORICAL_SEED_AND_BRIDGE + EXISTING_REGISTRY_PERS / HISTORICAL_VETERAN_CROSS_CLUB_OR_COACH /
  HISTORICAL_SHENZHEN_SINGLE_CLUB), bidirectional coach backfill, and unmerge revocation.
- Parity: Youth league (CBDL) and young-player competitive sports data 100% unrestricted.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from cba_kb.evidence_search import build_evidence_corpus_records
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
SD_ORG = "ORG-CBA-SHANDONG"
LN_ORG = "ORG-CBA-LIAONING"
SEASON_2627 = "2026-2027"
SEASON_1718 = "2017-2018"
SEASON_1819 = "2018-2019"
SOURCE_URL_BASE = "https://records.req2713.test/official"

PUBLIC_AUTH = AuthContext("public", "test-req271-3", "test:public", True)
CLUB_MEDIA_AUTH = AuthContext("club_media", "test-req271-3", "test:media", True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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


def _default_orgs() -> List[Dict[str, Any]]:
    return [
        {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "short_name": "深圳", "aliases": ["深圳马可波罗"]},
        {"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "aliases": ["广东东阳光"]},
        {"organization_id": SD_ORG, "canonical_name": "山东高速", "short_name": "山东", "aliases": ["山东男篮"]},
        {"organization_id": LN_ORG, "canonical_name": "辽宁沈阳三生", "short_name": "辽宁", "aliases": ["辽宁本钢"]},
    ]


def _mcp_call(server: TieredKnowledgeMCPServer, tool_name: str, arguments: Dict[str, Any], auth: AuthContext) -> Dict[str, Any]:
    resp = server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        auth_context=auth,
    )
    assert resp is not None and "result" in resp, f"MCP call {tool_name} failed: {resp}"
    content = resp["result"].get("content") or []
    assert content and isinstance(content[0], dict)
    return json.loads(content[0]["text"])


def _init_seed(seed_dir: Path) -> None:
    seed_dir.mkdir(parents=True, exist_ok=True)
    _write_json(seed_dir / "organization_profiles.json", {"organizations": _default_orgs()})
    _write_json(seed_dir / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": []})
    _write_json(seed_dir / "seed_manifest.json", {"seed_version": "v2.6.0-syn", "schema_version": "2.7.1"})


def _make_dataset(**overrides: Any) -> KnowledgeDataset:
    defaults: Dict[str, Any] = {
        "persons": [],
        "bio_profiles": [],
        "organizations": _default_orgs(),
        "master_rows": [],
        "season_stats": [],
        "game_logs": [],
        "stories": [],
        "roster_ledger": [],
        "registration_time_slices": [],
        "coach_role_facets": [],
        "overseas_tenures": [],
        "youth_tenures": [],
        "coverage_ledger": {},
        "operational_checkpoint": {},
        "shenzhen_pilot_context": {},
    }
    defaults.update(overrides)
    return KnowledgeDataset(**defaults)


# ---------------------------------------------------------------------------
# M1: Manifest-attested public evidence_chunks admission & fail-closed gates
# ---------------------------------------------------------------------------


def test_m1_manifest_attested_public_evidence_chunks_searchable_and_dataset_fallback(tmp_path: Path) -> None:
    """M1-A: Attested public_safe evidence_chunks light up in public search_evidence & dataset fallback."""
    wp_text = "CBA官方白皮书明确规定国内球员工资帽与新秀合同标准条款。"
    media_text = "联赛纪实报道记录了深圳队十年青训梯队与选秀大会历史。"
    wp_raw_sha = _sha256_text("raw-pdf-whitepaper-bytes")
    media_raw_sha = _sha256_text("raw-media-chronicle-bytes")

    chunks = [
        {
            "chunk_id": "CHK-WP-001",
            "doc_uid": "DOC-WP-2025",
            "title": "2025-2026赛季CBA联赛官方白皮书",
            "text": wp_text,
            "text_sha256": _sha256_text(wp_text),
            "raw_sha256": wp_raw_sha,
            "authority_tier": "OFFICIAL_CBA",
            "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
            "source_page": 18,
            "paragraph_index": 3,
            "published_at": "2025-10-01",
            "source_url": f"{SOURCE_URL_BASE}/whitepaper-2025",
        },
        {
            "chunk_id": "CHK-MEDIA-002",
            "doc_uid": "DOC-MEDIA-2025",
            "title": "联赛深度纪实报道",
            "text": media_text,
            "text_sha256": _sha256_text(media_text),
            "raw_sha256": media_raw_sha,
            "authority_tier": "MEDIA_CHRONICLER",
            "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
            "source_page": None,
            "paragraph_index": 5,
            "published_at": "2025-11-01",
            "source_url": f"{SOURCE_URL_BASE}/media-chronicle",
        },
    ]

    # 1) Direct corpus build with chunks_manifest_attested=True (no evidence/<sha>.txt)
    docs = build_evidence_corpus_records(
        evidence_chunks=chunks,
        chunks_manifest_attested=True,
    )
    by_id = {d["source_id"]: d for d in docs}
    assert by_id["chunk:CHK-WP-001"]["visibility"] == "public_safe"
    assert by_id["chunk:CHK-MEDIA-002"]["visibility"] == "public_safe"

    # 2) KnowledgeDataset._from_file_map fallback (no prebuilt evidence_corpus.jsonl, only manifest + evidence_chunks.jsonl)
    manifest_payload = {
        "contract_version": "0.2.0",
        "batch_id": "batch-m1-fallback",
        "files_sha256": {
            "evidence_chunks.jsonl": _sha256_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in chunks)),
        },
    }
    chunks_bytes = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in chunks).encode("utf-8")
    file_map: Dict[str, bytes] = {
        "organization_profiles.json": json.dumps({"organizations": _default_orgs()}, ensure_ascii=False).encode("utf-8"),
        "person_registry.json": json.dumps({"schema": "cba-kb.person-registry.v1", "persons": []}, ensure_ascii=False).encode("utf-8"),
        "evidence_chunks.jsonl": chunks_bytes,
        "manifest.json": json.dumps(manifest_payload, ensure_ascii=False).encode("utf-8"),
    }
    ds = KnowledgeDataset._from_file_map(file_map, audited_shards=True)
    server = TieredKnowledgeMCPServer(ds)

    res_wp = _mcp_call(server, "search_evidence", {"query": "白皮书"}, PUBLIC_AUTH)
    assert res_wp.get("total_matches", 0) >= 1, f"Expected public search hit for 白皮书, got {res_wp}"
    hit_wp = next(h for h in (res_wp.get("results") or []) if h.get("source_id") == "chunk:CHK-WP-001")
    assert hit_wp.get("source_page") == 18
    assert hit_wp.get("paragraph_index") == 3

    res_cap = _mcp_call(server, "search_evidence", {"query": "工资帽"}, PUBLIC_AUTH)
    assert res_cap.get("total_matches", 0) >= 1


def test_m1_fail_closed_blocks_internal_tampered_unattested_minor_grass_and_revoked_chunks(tmp_path: Path) -> None:
    """M1-B: Internal, tampered, unattested, minor/grassroots, and revoked chunks stay 100% blocked."""
    ok_text = "常规公开白皮书片段：包含合规赛制说明。"
    tampered_text = "篡改后的白皮书正文：摘要不匹配。"
    revoked_text = "已被权利人撤权的官方白皮书正文。"
    grass_text = "青少年选拔营小将 PERS-GRASS-1122334455667788 公开报道片段。"
    ops_text = "俱乐部内部运营会议纪要，包含工资帽测算。"

    base_chunks = [
        {
            "chunk_id": "CHK-OPS",
            "doc_uid": "DOC-OPS",
            "title": "内部运营纪要",
            "text": ops_text,
            "text_sha256": _sha256_text(ops_text),
            "raw_sha256": _sha256_text("raw-ops"),
            "authority_tier": "CLUB_INTERNAL_OPS",
            "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
        },
        {
            "chunk_id": "CHK-INT",
            "doc_uid": "DOC-INT",
            "title": "受限内部片段",
            "text": ok_text,
            "text_sha256": _sha256_text(ok_text),
            "raw_sha256": _sha256_text("raw-int"),
            "authority_tier": "OFFICIAL_CBA",
            "visibility": "internal_full",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
        },
        {
            "chunk_id": "CHK-TAMPER",
            "doc_uid": "DOC-TAMPER",
            "title": "被篡改切片",
            "text": tampered_text,
            "text_sha256": _sha256_text("original-unmodified-text"),
            "raw_sha256": _sha256_text("raw-tamper"),
            "authority_tier": "OFFICIAL_CBA",
            "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
        },
        {
            "chunk_id": "CHK-GRASS",
            "doc_uid": "DOC-GRASS",
            "title": "草根隐私切片",
            "text": grass_text,
            "text_sha256": _sha256_text(grass_text),
            "raw_sha256": _sha256_text("raw-grass"),
            "authority_tier": "MEDIA_CHRONICLER",
            "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
            "person_uids": ["PERS-GRASS-1122334455667788"],
            "is_minor": True,
        },
        {
            "chunk_id": "CHK-REVOKED",
            "doc_uid": "DOC-REVOKED-01",
            "title": "已撤权白皮书",
            "text": revoked_text,
            "text_sha256": _sha256_text(revoked_text),
            "raw_sha256": _sha256_text("raw-revoked"),
            "authority_tier": "OFFICIAL_CBA",
            "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
        },
    ]

    revocations = [
        {"operation_id": "REV-2713-1", "doc_uid": "DOC-REVOKED-01", "scope": "public"},
    ]

    docs_attested = build_evidence_corpus_records(
        evidence_chunks=base_chunks,
        revocations=revocations,
        chunks_manifest_attested=True,
    )
    for d in docs_attested:
        assert d["visibility"] == "internal_full", f"Blocked chunk leaked visibility={d['visibility']}: {d['source_id']}"

    # Unattested call must block even a valid OFFICIAL_CBA public_safe chunk
    valid_chunk = {
        "chunk_id": "CHK-VALID-UNATTESTED",
        "doc_uid": "DOC-VALID-UNATTESTED",
        "title": "未验签目录切片",
        "text": ok_text,
        "text_sha256": _sha256_text(ok_text),
        "raw_sha256": _sha256_text("raw-valid-unattested"),
        "authority_tier": "OFFICIAL_CBA",
        "visibility": "public_safe",
        "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
    }
    docs_unattested = build_evidence_corpus_records(
        evidence_chunks=[valid_chunk],
        chunks_manifest_attested=False,
    )
    assert docs_unattested[0]["visibility"] == "internal_full"

    # End-to-end MCP search check for public & club_media
    ds = _make_dataset(evidence_docs=docs_attested)
    server = TieredKnowledgeMCPServer(ds)
    for tier_auth in (PUBLIC_AUTH, CLUB_MEDIA_AUTH):
        for q in ("内部运营纪要", "被篡改切片", "PERS-GRASS", "已撤权白皮书"):
            res = _mcp_call(server, "search_evidence", {"query": q}, tier_auth)
            assert res.get("total_matches", 0) == 0, f"Leak for {q} in tier {tier_auth.tier}: {res}"


# ---------------------------------------------------------------------------
# M2: get_game_dossier phase/round & standings_context schema + causal fallback
# ---------------------------------------------------------------------------


def test_m2_game_dossier_phase_round_and_reg_standings_schema_handshake(tmp_path: Path) -> None:
    """M2-A: match_header.{phase,round} & enrich_standing_context read upstream reg_*/regular_season.* without swallowing 0."""
    ds = _make_dataset(
        persons=[
            {"person_uid": "PERS-YOUTH-19", "canonical_name": "合成年轻球员", "birth_year": 2007, "primary_organization_id": SZ_ORG},
        ],
        match_results=[
            {
                "game_id": "100110619",
                "season": SEASON_2627,
                "phase": "REGULAR_SEASON",
                "round": 10,
                "game_date": "2026-12-05",
                "status": "FINAL",
                "home_org_id": SZ_ORG,
                "away_org_id": GD_ORG,
                "home_score": 98,
                "away_score": 104,
            }
        ],
        game_logs=[
            {
                "game_id": "100110619",
                "season": SEASON_2627,
                "game_date": "2026-12-05",
                "person_uid": "PERS-YOUTH-19",
                "organization_id": SZ_ORG,
                "points": 16,
                "rebounds": 4,
                "assists": 3,
                "minutes_played": 24.5,
            }
        ],
        club_season_standings=[
            {
                "season": SEASON_2627,
                "organization_id": SZ_ORG,
                "reg_wins": 0,
                "reg_losses": 4,
                "reg_rank": 18,
                "streak_label": "4连败",
            },
            {
                "season": SEASON_2627,
                "organization_id": GD_ORG,
                "regular_season": {
                    "wins": 8,
                    "losses": 2,
                    "rank": 3,
                    "streak_label": "3连胜",
                },
            },
        ],
    )
    server = TieredKnowledgeMCPServer(ds)
    dossier = _mcp_call(server, "get_game_dossier", {"game_id": "100110619", "recipient_tier": "public"}, PUBLIC_AUTH)

    mh = dossier.get("match_header") or {}
    assert mh.get("phase") == "REGULAR_SEASON"
    assert mh.get("round") == 10

    sc = dossier.get("standings_context") or {}
    home_sc = sc.get("home")
    away_sc = sc.get("away")
    assert isinstance(home_sc, dict) and isinstance(away_sc, dict)
    assert home_sc.get("wins") == 0, f"0 wins must not be swallowed: {home_sc}"
    assert home_sc.get("losses") == 4
    assert home_sc.get("rank") == 18
    assert away_sc.get("wins") == 8
    assert away_sc.get("losses") == 2
    assert away_sc.get("rank") == 3

    osc = (dossier.get("deterministic_comparisons") or {}).get("opponent_strength_context") or {}
    assert osc.get("home_win_pct") is not None
    assert osc.get("away_win_pct") is not None


def test_m2_game_dossier_causal_match_fallback_without_leaking_restricted_standings(tmp_path: Path) -> None:
    """M2-B: Missing standings derive causally from <= game_date FINAL matches; restricted standings never leak via fallback."""
    matches = [
        # Early match 1: SZ beats SD on 2026-12-01
        {
            "game_id": "G-01",
            "season": SEASON_2627,
            "phase": "REGULAR_SEASON",
            "round": 1,
            "game_date": "2026-12-01",
            "status": "FINAL",
            "home_org_id": SZ_ORG,
            "away_org_id": SD_ORG,
            "home_score": 100,
            "away_score": 90,
        },
        # Target match 2: SZ loses to LN on 2026-12-05
        {
            "game_id": "G-02",
            "season": SEASON_2627,
            "phase": "REGULAR_SEASON",
            "round": 2,
            "game_date": "2026-12-05",
            "status": "FINAL",
            "home_org_id": SZ_ORG,
            "away_org_id": LN_ORG,
            "home_score": 88,
            "away_score": 95,
        },
        # Future match 3: SZ beats GD on 2026-12-10 (must NOT be counted in G-02!)
        {
            "game_id": "G-03",
            "season": SEASON_2627,
            "phase": "REGULAR_SEASON",
            "round": 3,
            "game_date": "2026-12-10",
            "status": "FINAL",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_score": 110,
            "away_score": 99,
        },
    ]

    # Scenario A: No standings rows at all -> causal FINAL-match fallback (rank stays None)
    ds_open = _make_dataset(match_results=matches, club_season_standings=[])
    server_open = TieredKnowledgeMCPServer(ds_open)
    dos_a = _mcp_call(server_open, "get_game_dossier", {"game_id": "G-02", "recipient_tier": "public"}, PUBLIC_AUTH)
    sc_a = dos_a.get("standings_context") or {}
    home_a = sc_a.get("home")
    assert isinstance(home_a, dict)
    # Up to 2026-12-05: G-01 (W) + G-02 (L) -> 1W 1L; G-03 (2026-12-10) MUST NOT leak!
    assert home_a.get("wins") == 1 and home_a.get("losses") == 1, f"Causal leakage detected: {home_a}"
    assert home_a.get("rank") is None
    assert "1胜1负" in str(home_a.get("brief") or "")

    # Scenario B (v2.6.8 B2 guard): SZ has explicit restricted standings row -> MUST NOT leak rank/bypass via fallback
    ds_restricted = _make_dataset(
        match_results=matches,
        club_season_standings=[
            {
                "season": SEASON_2627,
                "organization_id": SZ_ORG,
                "wins": 1,
                "losses": 1,
                "rank": 17,
                "visibility": "internal_full",
                "sensitivity_domain": "internal_ops",
            }
        ],
    )
    server_res = TieredKnowledgeMCPServer(ds_restricted)
    dos_b = _mcp_call(server_res, "get_game_dossier", {"game_id": "G-02", "recipient_tier": "public"}, PUBLIC_AUTH)
    assert "17" not in json.dumps(dos_b.get("standings_context"), ensure_ascii=False)
    assert "17" not in json.dumps(dos_b.get("deterministic_comparisons"), ensure_ascii=False)
    assert "17" not in json.dumps(dos_b.get("angle_candidates"), ensure_ascii=False)
    assert (dos_b.get("standings_context") or {}).get("home") is None


# ---------------------------------------------------------------------------
# M3: Gate A resolver_decisions.draft.jsonl dual enums + backfill + revocation
# ---------------------------------------------------------------------------


def test_m3_gate_a_draft_enums_signed_binding_coach_backfill_and_unmerge_revocation(tmp_path: Path) -> None:
    """M3: Gate A draft enums (BRIDGE_EXISTING_PERS / MINT_HISTORICAL_SEED_AND_BRIDGE) bind, backfill coach, and revoke."""
    seed_dir = tmp_path / "seed_v260_history"
    _init_seed(seed_dir)
    hist_sha = _write_evidence(seed_dir, "seed_v260_history ten-year authoritative ledger")
    _write_json(
        seed_dir / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {"person_uid": "PERS-1e53686404125e05", "canonical_name": "合成任骏威", "primary_organization_id": SZ_ORG, "role_tenures": []},
            ],
        },
    )

    batch = tmp_path / "batch_m3"
    ev = _write_evidence(batch, "req271_3 m3 current season evidence")
    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-m3-1", "observed_until": "2026-12-09", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-09T06:00:00Z"))
    _write_json(batch / "organization_profiles.json", {"organizations": _default_orgs()})
    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {"person_uid": "PERS-1e53686404125e05", "canonical_name": "合成任骏威", "primary_organization_id": SZ_ORG, "role_tenures": []},
            ],
        },
    )
    _write_jsonl(
        batch / "club_season_roster_ledger.jsonl",
        [
            {
                "person_uid": "PERS-1e53686404125e05",
                "canonical_name": "合成任骏威",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_category": "C类",
                "status": "REGISTERED",
                "raw_sha256": ev,
            }
        ],
    )
    _write_jsonl(
        batch / "team_staff_snapshots.jsonl",
        [
            {
                "record_id": "staff:sd:2627:qiu",
                "organization_id": SD_ORG,
                "season": SEASON_2627,
                "name": "合成邱彪",
                "role_code": "HEAD_COACH",
                "person_uid": None,
                "source_url": f"{SOURCE_URL_BASE}/staff/sd-qiu",
                "raw_sha256": ev,
            },
            {
                "record_id": "staff:sz:2627:ren",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "name": "合成任骏威",
                "role_code": "ASSISTANT_COACH",
                "person_uid": None,
                "source_url": f"{SOURCE_URL_BASE}/staff/sz-ren",
                "raw_sha256": ev,
            },
        ],
    )
    master_rows = [
        {
            "record_key": "MROW-SZ-2017-REN",
            "season": SEASON_1718,
            "organization_id": SZ_ORG,
            "organization_name": "深圳新世纪",
            "player_name": "合成任骏威",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
        {
            "record_key": "MROW-SZ-2018-QIU",
            "season": SEASON_1819,
            "organization_id": SZ_ORG,
            "organization_name": "深圳新世纪",
            "player_name": "合成邱彪",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
        {
            "record_key": "MROW-SZ-2018-SINGLE",
            "season": SEASON_1819,
            "organization_id": SZ_ORG,
            "organization_name": "深圳新世纪",
            "player_name": "合成单队老将",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
        {
            "record_key": "MROW-SZ-2018-UNSIGNED",
            "season": SEASON_1819,
            "organization_id": SZ_ORG,
            "organization_name": "深圳新世纪",
            "player_name": "合成未签字老将",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
        {
            "record_key": "MROW-SZ-2018-BADSHA",
            "season": SEASON_1819,
            "organization_id": SZ_ORG,
            "organization_name": "深圳新世纪",
            "player_name": "合成伪造哈希老将",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
    ]
    _write_jsonl(batch / "master_rows.jsonl", master_rows)

    decisions = [
        {
            "decision_id": "DEC-GATEA-A-01",
            "record_key": "MROW-SZ-2017-REN",
            "decision": "BRIDGE_EXISTING_PERS",
            "bridge_scope": "EXISTING_REGISTRY_PERS",
            "target_uid": "PERS-1e53686404125e05",
            "evidence_raw_sha256": hist_sha,
            "signed_by": "human_reviewer",
            "signed_at": "2026-12-10T12:00:00+08:00",
        },
        {
            "decision_id": "DEC-GATEA-B1-01",
            "record_key": "MROW-SZ-2018-QIU",
            "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
            "bridge_scope": "HISTORICAL_VETERAN_CROSS_CLUB_OR_COACH",
            "target_uid": "PERS-HIST-2f5a5a4e93aa5c1c",
            "evidence_raw_sha256": hist_sha,
            "signed_by": "human_reviewer",
            "signed_at": "2026-12-10T12:00:00+08:00",
        },
        {
            "decision_id": "DEC-GATEA-B2-01",
            "record_key": "MROW-SZ-2018-SINGLE",
            "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
            "bridge_scope": "HISTORICAL_SHENZHEN_SINGLE_CLUB",
            "target_uid": "PERS-HIST-7a11b22c33d44e55",
            "evidence_raw_sha256": hist_sha,
            "signed_by": "human_reviewer",
            "signed_at": "2026-12-10T12:00:00+08:00",
        },
        # Fail-closed negative cases: unsigned + untrusted sha
        {
            "decision_id": "DEC-GATEA-UNSIGNED",
            "record_key": "MROW-SZ-2018-UNSIGNED",
            "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
            "bridge_scope": "HISTORICAL_SHENZHEN_SINGLE_CLUB",
            "target_uid": "PERS-HIST-9999999999999999",
            "evidence_raw_sha256": hist_sha,
            "signed_by": "",
            "signed_at": "",
        },
        {
            "decision_id": "DEC-GATEA-BADSHA",
            "record_key": "MROW-SZ-2018-BADSHA",
            "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
            "bridge_scope": "HISTORICAL_SHENZHEN_SINGLE_CLUB",
            "target_uid": "PERS-HIST-8888888888888888",
            "evidence_raw_sha256": "0" * 64,
            "signed_by": "human_reviewer",
            "signed_at": "2026-12-10T12:00:00+08:00",
        },
    ]
    _write_jsonl(seed_dir / "resolver_decisions.jsonl", decisions)
    _write_manifest(batch)

    out1 = tmp_path / "out_m3_gen1"
    receipt1 = refresh_instance_shards(batch, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    assert receipt1.get("shenzhen_ten_year_undecided_rows") == 2, f"Expected only 2 unsigned/badsha undecided rows, got {receipt1.get('shenzhen_ten_year_undecided_rows')}"

    ds1 = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    server1 = TieredKnowledgeMCPServer(ds1)
    dos_qiu = _mcp_call(server1, "get_person_dossier", {"person_uid": "PERS-HIST-2f5a5a4e93aa5c1c"}, PUBLIC_AUTH)
    assert dos_qiu.get("status") == "FOUND"
    roles_qiu = {str(t.get("role") or "").upper() for t in (dos_qiu.get("role_tenures") or [])}
    assert "PLAYER" in roles_qiu and "HEAD_COACH" in roles_qiu, f"Expected bidirectional coach backfill for Class B1, got {dos_qiu.get('role_tenures')}"

    dos_ren = _mcp_call(server1, "get_person_dossier", {"person_uid": "PERS-1e53686404125e05"}, PUBLIC_AUTH)
    roles_ren = {str(t.get("role") or "").upper() for t in (dos_ren.get("role_tenures") or [])}
    assert "ASSISTANT_COACH" in roles_ren, f"Expected coach backfill for Class A, got {dos_ren.get('role_tenures')}"

    # Unmerge revocation rollback on Class B2
    _write_jsonl(
        batch / "identity_unmerge_ledger.jsonl",
        [
            {
                "decision_id": "DEC-GATEA-B2-01",
                "record_key": "MROW-SZ-2018-SINGLE",
                "target_uid": "PERS-HIST-7a11b22c33d44e55",
                "status": "REVOKED",
                "operated_by": "human_reviewer",
                "operated_at": "2026-12-10T12:30:00+08:00",
            }
        ],
    )
    _write_manifest(batch)
    out2 = tmp_path / "out_m3_gen2"
    receipt2 = refresh_instance_shards(batch, out2, history_dirs=[seed_dir], previous_output_dir=out1, reject_synthetic_stubs=False)
    assert receipt2.get("shenzhen_ten_year_undecided_rows") == 3


# ---------------------------------------------------------------------------
# Parity: Youth league (CBDL) and young-player competitive sports data
# ---------------------------------------------------------------------------


def test_sports_youth_and_young_player_data_unrestricted_parity(tmp_path: Path) -> None:
    """CBDL youth league matches and young-player boxscores stay 100% open in public MCP."""
    ds = _make_dataset(
        persons=[
            {"person_uid": "PERS-CBDL-18", "canonical_name": "合成青年队新星", "birth_year": 2008, "primary_organization_id": SZ_ORG},
        ],
        match_results=[
            {
                "game_id": "CBDL-2026-001",
                "season": SEASON_2627,
                "phase": "CBDL_YOUTH_LEAGUE",
                "round": 3,
                "game_date": "2026-12-02",
                "status": "FINAL",
                "home_org_id": SZ_ORG,
                "away_org_id": GD_ORG,
                "home_score": 82,
                "away_score": 79,
                "competition_type": "YOUTH_LEAGUE",
            }
        ],
        game_logs=[
            {
                "game_id": "CBDL-2026-001",
                "season": SEASON_2627,
                "game_date": "2026-12-02",
                "person_uid": "PERS-CBDL-18",
                "organization_id": SZ_ORG,
                "points": 22,
                "rebounds": 7,
                "assists": 5,
                "minutes_played": 31.0,
            }
        ],
    )
    server = TieredKnowledgeMCPServer(ds)
    dos = _mcp_call(server, "get_game_dossier", {"game_id": "CBDL-2026-001", "recipient_tier": "public"}, PUBLIC_AUTH)
    assert dos.get("found") is True
    assert (dos.get("match_header") or {}).get("phase") == "CBDL_YOUTH_LEAGUE"
    assert (dos.get("match_header") or {}).get("round") == 3

    stats = _mcp_call(server, "query_stats_and_games", {"mode": "game_logs", "person_uid": "PERS-CBDL-18"}, PUBLIC_AUTH)
    assert stats.get("game_logs") and stats["game_logs"][0].get("points") == 22
