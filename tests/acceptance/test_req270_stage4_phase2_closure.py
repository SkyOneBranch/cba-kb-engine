"""REQ-270 (v2.7.0 · Stage 4 / Phase 2 closure) Stage A frozen acceptance tests.

100% synthetic/desensitized fixtures. Zero writes to private instance, Oracle, or Google Drive.
Falsifies Release v2.6.9 (0dd7ad9df1f1e98e24365e3284b7c5725d038c45) across ENG-270-E1 ~ E5:
- T270-01 (E1): Shenzhen 10-year veteran TEN_YEAR_MASTER_ROW dual-channel bridges, historical seed
  whitelist, PERS-HIST-* deterministic minting, active coach seat bidirectional backfill,
  homonym zero-false-merge, identity_unmerge_ledger revocation & ratchet _verified_reduction_reasons.
- T270-02 (E2): evidence_chunks.jsonl first-class FTS5 indexing, eradication of paragraph_index + 1
  fake page numbers (source_page: int | None + paragraph_index + page_number == source_page),
  and MULTI_SPORT four-tense [effective_from, effective_to] policy filtering.
- T270-03 (E3): 21-club honest slots for retired_jerseys & historical_head_coaches
  (SOURCED with #fn-N citations vs UNCOLLECTED_PENDING_SOURCE_ACQUISITION / "暂未收录官方出处"),
  zero false-negative "无退役球衣", INV-15 zero violations, HTML <-> MCP <-> PPV identity.
- T270-04 (E4): INV-17 & INV-18 whole-kb privacy/minor gate (enabled_invariants == 18),
  internal_full combine metrics zero-byte leak, unbridged PERS-GRASS-* zero public pages /
  zero YYYY-MM-DD / zero minor relationships, adversarial tamper falsification, and 100% sports
  equality for CBDL youth matches & young rotation players.
- T270-05 (E5): Anti-spam changes_ledger lock (IDENTITY_ANCHOR_BINDING, uid_redirect_map,
  suppressed_anchor_bindings_count, generation_kind == "BULK_HISTORICAL_INGEST").
- T270-06 (E5): deterministic_comparisons (recent5_vs_season_delta, opponent_strength_context),
  4 cross-repo closure details (match_header.phase/round, inline standings_context,
  content_envelopes origin_source_key/usage_rights_stage, upstream_health snapshots/batch-*
  ancestry), plus test_req269 modularity ceiling & 11-tool lock.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.upstream_health import probe_upstream_collector_health
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import TIERED_TOOL_DEFINITIONS, KnowledgeDataset
from cba_kb.semantic_invariants import run_semantic_invariants

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"

SZ_ORG = "ORG-CBA-SHENZHEN"
SD_ORG = "ORG-CBA-SHANDONG"
GD_ORG = "ORG-CBA-GUANGDONG"
BJ_ORG = "ORG-CBA-BEIJING"
BAYI_ORG = "ORG-CBA-BAYI"

SEASON_1718 = "2017-2018"
SEASON_1819 = "2018-2019"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

PUBLIC_AUTH = AuthContext("public", "test-req270", "test:public", True)
SOURCE_URL_BASE = "https://records.req270.test/official"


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


def _all_21_orgs() -> List[Dict[str, Any]]:
    orgs: List[Dict[str, Any]] = []
    numeric_ids = {
        GD_ORG: "29124",
        SD_ORG: "29130",
        SZ_ORG: "29125",
        BJ_ORG: "29121",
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


def _init_seed(root: Path, *, observed_until: str = "2026-12-08", release_id: str = "seed-270") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "observed_until": observed_until,
            "target_season": SEASON_2627,
            "schema_version": "2.7.0",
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


def _person_entry(
    uid: str,
    name: str,
    *,
    org_id: str = SZ_ORG,
    birth_date: Optional[str] = "1998-04-12",
    season: str = SEASON_2627,
) -> Dict[str, Any]:
    return {
        "person_uid": uid,
        "canonical_name": name,
        "aliases": [name],
        "birth_date": birth_date,
        "primary_organization_id": org_id,
        "provider_player_ids": [f"prov-{uid}"],
        "role_tenures": [
            {
                "organization_id": org_id,
                "season": season,
                "role": "PLAYER",
                "status": "ACTIVE",
            }
        ],
    }


def _roster_entry(
    uid: str,
    name: str,
    *,
    org_id: str = SZ_ORG,
    ev_sha: str,
    season: str = SEASON_2627,
) -> Dict[str, Any]:
    return {
        "record_key": f"reg:{season}:{org_id}:{uid}",
        "person_uid": uid,
        "player_name": name,
        "organization_id": org_id,
        "season": season,
        "role": "PLAYER",
        "registration_status": "ACTIVE",
        "display_status": "注册完成",
        "contract_category": "C类",
        "source_url": f"{SOURCE_URL_BASE}/roster/{uid}",
        "raw_sha256": ev_sha,
    }


def _match_row(
    *,
    game_id: str,
    game_date: str,
    home_org_id: str,
    away_org_id: str,
    home_score: Optional[int],
    away_score: Optional[int],
    ev_sha: str,
    home_team_name: str,
    away_team_name: str,
    season: str = SEASON_2627,
    round_label: str = "第12轮",
    match_type: str = "常规赛",
    competition: str = "CBA",
    status: str = "FINAL",
    captured_at: str = "2026-12-08T12:00:00Z",
) -> Dict[str, Any]:
    return {
        "schema": "cba-kb.match-result.v1",
        "record_id": f"match:{game_id}:{captured_at}",
        "game_id": game_id,
        "competition": competition,
        "season": season,
        "match_type": match_type,
        "round_label": round_label,
        "game_date": game_date,
        "home_organization_id": home_org_id,
        "away_organization_id": away_org_id,
        "home_team_name": home_team_name,
        "away_team_name": away_team_name,
        "home_score": home_score,
        "away_score": away_score,
        "status": status,
        "source_url": f"{SOURCE_URL_BASE}/matches/{game_id}",
        "raw_sha256": ev_sha,
        "captured_at": captured_at,
    }


def _game_log_row(
    *,
    record_id: str,
    game_id: str,
    game_date: str,
    person_uid: str,
    player_name: str,
    team_id: str,
    opponent_team_id: str,
    club: str,
    opponent: str,
    ev_sha: str,
    season: str = SEASON_2627,
    points: int = 18,
    minutes_played: float = 30.0,
    fgm: int = 7,
    fga: int = 14,
    competition: str = "CBA",
    captured_at: str = "2026-12-08T12:00:00Z",
) -> Dict[str, Any]:
    return {
        "schema": "cba-kb.player-game-stats.v1",
        "semantic_grain": "PLAYER_GAME_STATS",
        "record_id": record_id,
        "person_uid": person_uid,
        "player_uid": person_uid,
        "provider_player_id": f"prov-{person_uid}",
        "player_name": player_name,
        "provider": "official_cba_stats",
        "competition": competition,
        "season": season,
        "match_type": "常规赛",
        "game_id": game_id,
        "game_date": game_date,
        "team_id": team_id,
        "opponent_team_id": opponent_team_id,
        "club": club,
        "opponent": opponent,
        "metrics": {
            "minutes_played": minutes_played,
            "points": points,
            "rebounds": 5,
            "assists": 4,
            "steals": 1,
            "blocks": 0,
            "turnovers": 2,
            "field_goals_attempted": fga,
            "field_goals_made": fgm,
            "three_point_attempted": 4,
            "three_point_made": 2,
            "free_throws_attempted": 2,
            "free_throws_made": 2,
        },
        "provenance": {
            "source_url": f"{SOURCE_URL_BASE}/games/{game_id}",
            "raw_sha256": ev_sha,
            "captured_at": captured_at,
        },
        "rights": {"classification": "PUBLIC_FACTUAL_STATS", "public_export_allowed": True},
    }


def _rpc_call(
    server: TieredKnowledgeMCPServer,
    tool_name: str,
    arguments: Dict[str, Any],
    *,
    auth: AuthContext = PUBLIC_AUTH,
) -> Dict[str, Any]:
    resp = server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        auth_context=auth,
    )
    assert "error" not in resp, f"MCP tool {tool_name} failed: {resp.get('error')}"
    result = resp["result"]
    assert not result.get("isError"), f"MCP tool {tool_name} returned isError: {result}"
    content = result.get("content") or []
    assert content and isinstance(content[0], dict), f"Empty MCP content for {tool_name}"
    return json.loads(content[0]["text"])


def test_t270_01_veteran_dual_channel_bridges_coach_backfill_and_revoke(tmp_path: Path) -> None:
    """T270-01 (E1): TEN_YEAR_MASTER_ROW bridges, coach backfill, homonym guard & revocation."""
    seed_dir = _init_seed(tmp_path / "seed_v260_history")
    hist_sha = _write_evidence(seed_dir, "seed_v260_history official ten-year registration ledger")
    _write_json(
        seed_dir / "person_registry.json",
        {"persons": [_person_entry("PERS-SYN-REN001", "合成任将", org_id=GD_ORG, season=SEASON_2627)]},
    )

    batch = tmp_path / "batch_e1"
    ev = _write_evidence(batch, "req270 e1 synthetic current season evidence")
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-e1", "observed_until": "2026-12-08", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-08T06:00:00Z"))
    _write_json(
        batch / "person_registry.json",
        {"persons": [_person_entry("PERS-SYN-REN001", "合成任将", org_id=GD_ORG, season=SEASON_2627)]},
    )
    _write_jsonl(
        batch / "club_season_roster_ledger.jsonl",
        [_roster_entry("PERS-SYN-REN001", "合成任将", org_id=GD_ORG, ev_sha=ev)],
    )
    _write_jsonl(
        batch / "team_staff_snapshots.jsonl",
        [
            {
                "record_id": "staff:sd:2627:qiu",
                "organization_id": SD_ORG,
                "season": SEASON_2627,
                "name": "合成邱指导",
                "role_code": "HEAD_COACH",
                "person_uid": None,
                "source_url": f"{SOURCE_URL_BASE}/staff/sd-qiu",
                "raw_sha256": ev,
            }
        ],
    )

    master_rows: List[Dict[str, Any]] = [
        {
            "record_key": "MROW-SZ-2017-REN",
            "season": SEASON_1718,
            "organization_id": SZ_ORG,
            "organization_name": "深圳新世纪",
            "player_name": "合成任将",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
        {
            "record_key": "MROW-SZ-2018-QIU",
            "season": SEASON_1819,
            "organization_id": SZ_ORG,
            "organization_name": "深圳新世纪",
            "player_name": "合成邱指导",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
        {
            "record_key": "MROW-SZ-2017-MENG",
            "season": SEASON_1718,
            "organization_id": SZ_ORG,
            "organization_name": "深圳新世纪",
            "player_name": "合成孟老将",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
        {
            "record_key": "MROW-SZ-2018-MENG",
            "season": SEASON_1819,
            "organization_id": SZ_ORG,
            "organization_name": "深圳新世纪",
            "player_name": "合成孟老将",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
        {
            "record_key": "MROW-SZ-2018-HOMONYM",
            "season": SEASON_1819,
            "organization_id": SZ_ORG,
            "organization_name": "深圳新世纪",
            "player_name": "合成重名",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
        {
            "record_key": "MROW-BJ-2018-HOMONYM",
            "season": SEASON_1819,
            "organization_id": BJ_ORG,
            "organization_name": "北京首钢",
            "player_name": "合成重名",
            "person_uid": None,
            "raw_sha256": hist_sha,
        },
    ]
    for idx in range(21):
        master_rows.append(
            {
                "record_key": f"MROW-SZ-2017-UNDEC-{idx:02d}",
                "season": SEASON_1718,
                "organization_id": SZ_ORG,
                "organization_name": "深圳新世纪",
                "player_name": f"合成未决老将{idx:02d}",
                "person_uid": None,
                "raw_sha256": hist_sha,
            }
        )
    _write_jsonl(batch / "master_rows.jsonl", master_rows)

    qiu_uid = "PERS-HIST-8f2a9c1e4b7d0312"
    meng_uid = "PERS-HIST-1a2b3c4d5e6f7890"
    decisions = [
        {
            "decision_id": "DEC-270-REN-01",
            "bridge_scope": "TEN_YEAR_MASTER_ROW",
            "decision": "CONFIRMED_SAME_PERSON",
            "class": "EXISTING_REGISTRY_PERS",
            "record_key": "MROW-SZ-2017-REN",
            "player_name": "合成任将",
            "season": SEASON_1718,
            "organization_id": SZ_ORG,
            "target_uid": "PERS-SYN-REN001",
            "evidence_sha256": hist_sha,
            "signed_by": "human_reviewer_a",
            "signed_at": "2026-12-09T08:00:00Z",
        },
        {
            "decision_id": "DEC-270-QIU-01",
            "bridge_scope": "TEN_YEAR_MASTER_ROW",
            "decision": "CONFIRMED_SAME_PERSON",
            "class": "HISTORICAL_VETERAN_CROSS_CLUB_OR_COACH",
            "record_key": "MROW-SZ-2018-QIU",
            "player_name": "合成邱指导",
            "season": SEASON_1819,
            "organization_id": SZ_ORG,
            "target_uid": qiu_uid,
            "evidence_sha256": hist_sha,
            "signed_by": "human_reviewer_a",
            "signed_at": "2026-12-09T08:00:00Z",
        },
        {
            "decision_id": "DEC-270-MENG-01",
            "bridge_scope": "TEN_YEAR_MASTER_ROW",
            "decision": "CONFIRMED_SAME_PERSON",
            "class": "HISTORICAL_SHENZHEN_SINGLE_CLUB",
            "record_key": "MROW-SZ-2017-MENG",
            "player_name": "合成孟老将",
            "season": SEASON_1718,
            "organization_id": SZ_ORG,
            "target_uid": meng_uid,
            "evidence_sha256": hist_sha,
            "signed_by": "human_reviewer_a",
            "signed_at": "2026-12-09T08:00:00Z",
        },
        {
            "decision_id": "DEC-270-MENG-02",
            "bridge_scope": "TEN_YEAR_MASTER_ROW",
            "decision": "CONFIRMED_SAME_PERSON",
            "class": "HISTORICAL_SHENZHEN_SINGLE_CLUB",
            "record_key": "MROW-SZ-2018-MENG",
            "player_name": "合成孟老将",
            "season": SEASON_1819,
            "organization_id": SZ_ORG,
            "target_uid": meng_uid,
            "evidence_sha256": hist_sha,
            "signed_by": "human_reviewer_a",
            "signed_at": "2026-12-09T08:00:00Z",
        },
    ]
    _write_jsonl(seed_dir / "resolver_decisions.jsonl", decisions)
    _write_manifest(batch)

    out_gen1 = tmp_path / "out_e1_gen1"
    refresh_instance_shards(batch, out_gen1, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    report = json.loads((out_gen1 / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    sz_undecided = report["counter_metrics"]["shenzhen_ten_year_undecided_rows"]
    assert sz_undecided == 22, f"Expected 22 undecided Shenzhen rows (< 25), got {sz_undecided}"

    ds = KnowledgeDataset.from_sharded_dir(out_gen1 / "shards")
    server = TieredKnowledgeMCPServer(ds)
    qiu_dossier = _rpc_call(server, "get_person_dossier", {"person_uid": qiu_uid})
    assert qiu_dossier.get("person", {}).get("person_uid") == qiu_uid
    tenures = qiu_dossier.get("role_tenures") or qiu_dossier.get("person", {}).get("role_tenures") or []
    tenure_orgs = {str(t.get("organization_id") or "") for t in tenures if isinstance(t, dict)}
    assert SZ_ORG in tenure_orgs and SD_ORG in tenure_orgs, (
        f"Expected {qiu_uid} to link Shenzhen player history and Shandong coach seat, got {tenure_orgs}"
    )

    homonym_uids = {
        str(mr.get("person_uid") or "").strip()
        for mr in ds.master_rows
        if mr.get("record_key") in ("MROW-SZ-2018-HOMONYM", "MROW-BJ-2018-HOMONYM")
        and str(mr.get("person_uid") or "").strip()
    }
    assert not homonym_uids, f"Homonym rows must remain unmerged, got {homonym_uids}"

    # Revoke one decision and verify rollback + ratchet _verified_reduction_reasons closure
    _write_jsonl(
        seed_dir / "identity_unmerge_ledger.jsonl",
        [
            {
                "decision_id": "DEC-270-MENG-02",
                "record_key": "MROW-SZ-2018-MENG",
                "target_uid": meng_uid,
                "status": "REVOKED",
                "operated_by": "human_reviewer_a",
                "operated_at": "2026-12-09T09:00:00Z",
                "reason": "synthetic revocation test",
            }
        ],
    )
    gen1_bound = report["counter_metrics"]["pre2025_bound_registration_rows"]
    out_revoked = tmp_path / "out_e1_revoked"
    refresh_instance_shards(
        batch,
        out_revoked,
        history_dirs=[seed_dir],
        previous_output_dir=out_gen1,
        counter_baselines={"pre2025_bound_registration_rows": gen1_bound},
        reject_synthetic_stubs=False,
    )
    rev_report = json.loads((out_revoked / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert rev_report["counter_metrics"]["shenzhen_ten_year_undecided_rows"] == 23
    assert rev_report["passed"] is True
    assert not rev_report["counter_lock_failures"]


def test_t270_02_evidence_chunks_dual_coord_no_fake_pages_and_multisport_tense(tmp_path: Path) -> None:
    """T270-02 (E2): First-class evidence_chunks FTS5, real source_page (no +1), MULTI_SPORT dates."""
    seed_dir = _init_seed(tmp_path / "seed_e2")
    batch = tmp_path / "batch_e2"
    ev = _write_evidence(batch, "req270 e2 synthetic whitepaper evidence")
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-e2", "observed_until": "2026-12-08", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-08T06:00:00Z"))
    _write_jsonl(
        batch / "evidence_chunks.jsonl",
        [
            {
                "chunk_id": "CHK-WP-0001",
                "doc_uid": "DOC-WP-2024",
                "revision_family_id": "REV-WP-2024",
                "title": "合成联赛国内球员基础信息白皮书",
                "raw_sha256": ev,
                "text_sha256": hashlib.sha256("合成本土白皮书第十八页薪资条款".encode("utf-8")).hexdigest(),
                "source_page": 18,
                "paragraph_index": 2,
                "text": "合成本土白皮书第十八页薪资条款：俱乐部国内球员注册规范。",
                "published_at": "2024-10-15",
                "captured_at": "2026-12-08T06:00:00Z",
                "source_url": None,
                "authority_tier": "OFFICIAL_CBA",
                "epistemic_status": "OFFICIAL_FACT",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "origin_source_key": "cba_official:whitepaper:2024-2025",
                "organization_ids": [SZ_ORG],
                "person_uids": [],
                "applicable_domains": ["CBA_5V5"],
                "effective_from": "2024-10-01",
                "effective_to": "2025-06-30",
            },
            {
                "chunk_id": "CHK-WEB-0002",
                "doc_uid": "DOC-WEB-2025",
                "revision_family_id": "REV-WEB-2025",
                "title": "合成合规报道无页码切片",
                "raw_sha256": ev,
                "text_sha256": hashlib.sha256("合成合规报道无物理页码第四段".encode("utf-8")).hexdigest(),
                "source_page": None,
                "paragraph_index": 4,
                "text": "合成合规报道无物理页码第四段：公开网页正文内容。",
                "published_at": "2025-11-01",
                "captured_at": "2026-12-08T06:00:00Z",
                "source_url": f"{SOURCE_URL_BASE}/news/web-002",
                "authority_tier": "MEDIA_CHRONICLER",
                "epistemic_status": "REPORTED",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "origin_source_key": "media:article:2025",
                "organization_ids": [],
                "person_uids": [],
                "applicable_domains": ["CBA_5V5"],
                "effective_from": None,
                "effective_to": None,
            },
            {
                "chunk_id": "CHK-INT-0003",
                "doc_uid": "DOC-INT-2025",
                "revision_family_id": "REV-INT-2025",
                "title": "合成内部体测受限切片",
                "raw_sha256": ev,
                "text_sha256": hashlib.sha256("合成内部体测绝密切片".encode("utf-8")).hexdigest(),
                "source_page": 3,
                "paragraph_index": 1,
                "text": "合成内部体测绝密切片：禁止向公开层透出。",
                "published_at": "2025-11-01",
                "captured_at": "2026-12-08T06:00:00Z",
                "source_url": None,
                "authority_tier": "CLUB_INTERNAL_OPS",
                "epistemic_status": "INTERNAL_RECORD",
                "visibility": "internal_full",
                "usage_rights_stage": "INTERNAL_MODEL_ALLOWED",
                "origin_source_key": "club_ops:combine:2025",
                "organization_ids": [SZ_ORG],
                "person_uids": [],
                "applicable_domains": ["CBA_5V5"],
                "effective_from": None,
                "effective_to": None,
            },
            {
                "chunk_id": "CHK-MS-2025",
                "doc_uid": "DOC-MS-2025",
                "revision_family_id": "REV-MS-2025",
                "title": "合成跨项注册新规（当期有效）",
                "raw_sha256": ev,
                "text_sha256": hashlib.sha256("合成跨项政策二零二五有效版本".encode("utf-8")).hexdigest(),
                "source_page": 5,
                "paragraph_index": 0,
                "text": "合成跨项政策二零二五有效版本：五人制与三人制互通细则。",
                "published_at": "2025-07-01",
                "captured_at": "2026-12-08T06:00:00Z",
                "source_url": f"{SOURCE_URL_BASE}/policy/ms-2025",
                "authority_tier": "OFFICIAL_CBA",
                "epistemic_status": "OFFICIAL_FACT",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "origin_source_key": "cba_official:multisport:2025",
                "organization_ids": [],
                "person_uids": [],
                "applicable_domains": ["MULTI_SPORT"],
                "effective_from": "2025-07-01",
                "effective_to": "2026-06-30",
            },
            {
                "chunk_id": "CHK-MS-2023",
                "doc_uid": "DOC-MS-2023",
                "revision_family_id": "REV-MS-2023",
                "title": "合成跨项注册旧规（已过期）",
                "raw_sha256": ev,
                "text_sha256": hashlib.sha256("合成跨项政策二零二三过期版本".encode("utf-8")).hexdigest(),
                "source_page": 2,
                "paragraph_index": 0,
                "text": "合成跨项政策二零二三过期版本：历史废止条款。",
                "published_at": "2023-07-01",
                "captured_at": "2026-12-08T06:00:00Z",
                "source_url": f"{SOURCE_URL_BASE}/policy/ms-2023",
                "authority_tier": "OFFICIAL_CBA",
                "epistemic_status": "OFFICIAL_FACT",
                "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "origin_source_key": "cba_official:multisport:2023",
                "organization_ids": [],
                "person_uids": [],
                "applicable_domains": ["MULTI_SPORT"],
                "effective_from": "2023-07-01",
                "effective_to": "2024-06-30",
            },
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_e2"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    server = TieredKnowledgeMCPServer(ds)

    wp_res = _rpc_call(server, "search_evidence", {"query": "合成本土白皮书第十八页薪资条款"})
    wp_matches = wp_res.get("matches") or []
    assert wp_matches, "Expected public whitepaper chunk to be indexed and searchable in public tier"
    m0 = wp_matches[0]
    assert m0.get("source_page") == 18
    assert m0.get("paragraph_index") == 2
    assert m0.get("page_number") == 18
    assert m0.get("authority_tier") == "OFFICIAL_CBA"
    assert m0.get("usage_rights_stage") == "PUBLIC_QUOTE_ALLOWED"
    assert m0.get("origin_source_key") == "cba_official:whitepaper:2024-2025"
    assert m0.get("applicable_domains") == ["CBA_5V5"]
    assert m0.get("effective_from") == "2024-10-01"
    assert m0.get("effective_to") == "2025-06-30"

    read_wp = _rpc_call(server, "read_evidence", {"source_id": m0["source_id"], "source_page": 18})
    wp_paras = read_wp.get("paragraphs") or []
    assert wp_paras and wp_paras[0].get("source_page") == 18 and wp_paras[0].get("page_number") == 18

    web_res = _rpc_call(server, "search_evidence", {"query": "合成合规报道无物理页码第四段"})
    web_matches = web_res.get("matches") or []
    assert web_matches, "Expected public web chunk to be searchable"
    w0 = web_matches[0]
    assert w0.get("source_page") is None
    assert w0.get("page_number") is None, f"Fake page_number={w0.get('page_number')} leaked instead of None"
    assert w0.get("paragraph_index") == 4

    int_res = _rpc_call(server, "search_evidence", {"query": "合成内部体测绝密切片"})
    assert not (int_res.get("matches") or []), "internal_full chunk must never surface in public tier"

    ms_res = _rpc_call(
        server,
        "search_evidence",
        {
            "query": "合成跨项政策",
            "applicable_domain": "MULTI_SPORT",
            "active_on_date": "2025-11-01",
        },
    )
    ms_matches = ms_res.get("matches") or []
    assert len(ms_matches) == 1
    assert "二零二五有效版本" in ((ms_matches[0].get("title") or "") + (ms_matches[0].get("snippet") or ""))


def test_t270_03_21_clubs_honest_slots_and_tri_surface_identity(tmp_path: Path) -> None:
    """T270-03 (E3): 100% 21-club retired_jerseys & historical_head_coaches honest slots."""
    seed_dir = _init_seed(tmp_path / "seed_e3")
    batch = tmp_path / "batch_e3"
    ev = _write_evidence(batch, "req270 e3 official shenzhen retired jersey and head coach chronicle")
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-e3", "observed_until": "2026-12-08", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-08T06:00:00Z"))
    _write_jsonl(
        batch / "retired_jerseys_sourced.jsonl",
        [
            {
                "record_id": "RJ-SZ-12",
                "organization_id": SZ_ORG,
                "jersey_number": "12",
                "player_name": "合成退役名宿",
                "quote_span": "深圳俱乐部官方确认退役12号球衣。",
                "source_url": f"{SOURCE_URL_BASE}/rj/sz-12",
                "raw_sha256": ev,
            }
        ],
    )
    _write_jsonl(
        batch / "historical_head_coaches_sourced.jsonl",
        [
            {
                "record_id": "HHC-SZ-ZHENG",
                "organization_id": SZ_ORG,
                "coach_name": "合成历任主帅",
                "tenure_season_start": "2022-2023",
                "tenure_season_end": "2023-2024",
                "role_code": "HEAD_COACH",
                "quote_span": "2022-2024赛季由合成历任主帅担任深圳主教练。",
                "source_url": f"{SOURCE_URL_BASE}/hhc/sz-zheng",
                "raw_sha256": ev,
                "source_page": None,
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_e3"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    report = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert report["invariants"]["INV-15"]["violations"] == 0

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    server = TieredKnowledgeMCPServer(ds)
    ppv = json.loads((out_dir / "published_projection_view.json").read_text(encoding="utf-8"))
    assert len(_CLUB_SPECS) == 21

    for spec in _CLUB_SPECS:
        oid = spec.organization_id
        roster = _rpc_call(server, "get_club_roster", {"club": oid})
        rj = roster.get("retired_jerseys")
        hhc = roster.get("historical_head_coaches")
        assert isinstance(rj, dict), f"{oid} missing retired_jerseys slot in get_club_roster"
        assert isinstance(hhc, dict), f"{oid} missing historical_head_coaches slot in get_club_roster"

        slug = oid.lower()
        html_path = out_dir / "public_site" / "clubs" / slug / "index.html"
        assert html_path.is_file(), f"Missing club HTML for {oid}: {html_path}"
        html_txt = html_path.read_text(encoding="utf-8")
        assert "无退役球衣" not in html_txt, f"False-negative '无退役球衣' found in {oid}"
        assert "退役球衣" in html_txt and "历任主教练" in html_txt

        if oid == SZ_ORG:
            assert rj.get("coverage_status") == "SOURCED" and len(rj.get("items") or []) == 1
            assert hhc.get("coverage_status") == "SOURCED" and len(hhc.get("items") or []) == 1
            assert "合成退役名宿" in html_txt and "合成历任主帅" in html_txt and "#fn-" in html_txt
        else:
            assert rj.get("coverage_status") == "UNCOLLECTED_PENDING_SOURCE_ACQUISITION"
            assert rj.get("notice_zh") == "暂未收录官方出处" and rj.get("items") == []
            assert hhc.get("coverage_status") == "UNCOLLECTED_PENDING_SOURCE_ACQUISITION"
            assert hhc.get("notice_zh") == "暂未收录官方出处" and hhc.get("items") == []
            assert "暂未收录官方出处" in html_txt

    assert len(ppv.get("clubs") or []) == 21


def test_t270_04_inv17_inv18_privacy_minor_gate_and_sports_equality(tmp_path: Path) -> None:
    """T270-04 (E4): INV-17 & INV-18 enabled (18 invariants), adversarial tamper & sports equality."""
    seed_dir = _init_seed(tmp_path / "seed_e4")
    batch = tmp_path / "batch_e4"
    ev = _write_evidence(batch, "req270 e4 synthetic combine, minor grassroots, and CBDL youth match")
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-e4", "observed_until": "2026-12-08", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-08T06:00:00Z"))

    pro_uid = "PERS-SYN-PRO270"
    rot_uid = "PERS-SYN-ROT19"
    minor_uid = "PERS-GRASS-0123456789abcdef"

    _write_json(
        batch / "person_registry.json",
        {
            "persons": [
                _person_entry(pro_uid, "合成成年体测球员", org_id=SZ_ORG, birth_date="1999-02-10"),
                _person_entry(rot_uid, "合成十九岁轮换", org_id=GD_ORG, birth_date="2007-05-12"),
            ]
        },
    )
    _write_jsonl(
        batch / "club_season_roster_ledger.jsonl",
        [
            _roster_entry(pro_uid, "合成成年体测球员", org_id=SZ_ORG, ev_sha=ev),
            _roster_entry(rot_uid, "合成十九岁轮换", org_id=GD_ORG, ev_sha=ev),
        ],
    )
    _write_jsonl(
        batch / "physical_combine_metrics.jsonl",
        [
            {
                "record_id": "comb-e4-internal",
                "person_uid": pro_uid,
                "player_name": "合成成年体测球员",
                "season": SEASON_2627,
                "wingspan_cm": 214.5,
                "body_fat_pct": 6.8,
                "visibility": "internal_full",
                "source_page": 7,
                "source_url": f"{SOURCE_URL_BASE}/combine/1",
                "raw_sha256": ev,
            },
            {
                "record_id": "comb-e4-implicit",
                "person_uid": pro_uid,
                "player_name": "合成成年体测球员",
                "season": SEASON_2627,
                "standing_reach_cm": 281.5,
                "source_url": f"{SOURCE_URL_BASE}/combine/2",
                "raw_sha256": ev,
            },
        ],
    )
    _write_jsonl(
        batch / "grassroots_registrations_2025.jsonl",
        [
            {
                "record_id": "grass-e4-minor-1",
                "person_uid": minor_uid,
                "canonical_name": "合成青少年草根",
                "gender": "M",
                "birth_year": 2010,
                "birth_date": None,
                "is_minor": True,
                "discipline": "5x5",
                "season": "2025",
                "registering_unit": "合成青训中心",
                "dual_registering_unit": None,
                "visibility": "internal_full",
                "raw_sha256": ev,
                "source_page": 12,
            }
        ],
    )
    _write_jsonl(
        batch / "person_relationships.jsonl",
        [
            {
                "record_id": "rel-e4-minor-1",
                "person_uid": pro_uid,
                "related_person_uid": minor_uid,
                "related_person_name": "合成青少年草根",
                "related_is_minor": True,
                "relation_type": "BROTHER",
                "source_type": "OFFICIAL_ANNOUNCEMENT",
                "quote_span": "官方公告提及亲属关系。",
                "raw_sha256": ev,
            }
        ],
    )
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            _match_row(
                game_id="G-CBDL-YOUTH-01",
                game_date="2026-12-06",
                home_org_id=SZ_ORG,
                away_org_id=GD_ORG,
                home_team_name="深圳新世纪青年队",
                away_team_name="广东宏远青年队",
                home_score=88,
                away_score=81,
                ev_sha=ev,
                competition="CBDL青年联赛",
                match_type="青年联赛",
            )
        ],
    )
    _write_jsonl(
        batch / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(
                record_id="gl-e4-rot-1",
                game_id="G-CBDL-YOUTH-01",
                game_date="2026-12-06",
                person_uid=rot_uid,
                player_name="合成十九岁轮换",
                team_id="29124",
                opponent_team_id="29125",
                club="广东东阳光",
                opponent="深圳马可波罗",
                ev_sha=ev,
                points=16,
                competition="CBDL青年联赛",
            )
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_e4"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    report = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert report["counter_metrics"]["enabled_invariants"] == 18
    assert "INV-17" in report["invariants"] and "INV-18" in report["invariants"]
    assert report["passed"] is True and report["total_violations"] == 0

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    server = TieredKnowledgeMCPServer(ds)
    pro_dossier = _rpc_call(server, "get_person_dossier", {"person_uid": pro_uid})
    pro_json = json.dumps(pro_dossier, ensure_ascii=False)
    assert "214.5" not in pro_json and "281.5" not in pro_json and "body_fat_pct" not in pro_json
    assert minor_uid not in pro_json and "合成青少年草根" not in pro_json

    assert not list((out_dir / "public_site" / "persons").glob("pers-grass-*.html"))

    # Sports equality: CBDL youth match & 19-year-old rotation player remain 100% public
    youth_game = _rpc_call(server, "get_game_dossier", {"game_id": "G-CBDL-YOUTH-01"})
    assert youth_game.get("found") is True
    rot_stats = _rpc_call(server, "query_stats_and_games", {"mode": "game_logs", "person_uid": rot_uid})
    assert len(rot_stats.get("game_logs") or rot_stats.get("rows") or []) >= 1

    # Adversarial falsification: INV-17 leak
    tampered_17 = tmp_path / "tampered_inv17"
    shutil.copytree(out_dir, tampered_17)
    pro_html = tampered_17 / "public_site" / "persons" / f"{pro_uid.lower()}.html"
    pro_html.write_text(
        pro_html.read_text(encoding="utf-8") + "<p>wingspan_cm: 214.5 body_fat_pct: 6.8</p>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="SEMANTIC_INVARIANT_GATE_FAILED") as exc17:
        run_semantic_invariants(tampered_17, fail_closed=True)
    assert "INV-17" in str(exc17.value)

    # Adversarial falsification: INV-18 unbridged PERS-GRASS-* public page leak (v2.7.2 aligned)
    tampered_18 = tmp_path / "tampered_inv18"
    shutil.copytree(out_dir, tampered_18)
    minor_html = tampered_18 / "public_site" / "persons" / f"{minor_uid.lower()}.html"
    minor_html.write_text("<html><body><h1>合成青少年草根</h1><p>2010-08-15</p></body></html>", encoding="utf-8")
    with pytest.raises(ValueError, match="SEMANTIC_INVARIANT_GATE_FAILED") as exc18:
        run_semantic_invariants(tampered_18, fail_closed=True)
    assert "INV-18" in str(exc18.value)


def test_t270_05_anti_spam_changes_ledger_anchor_binding_and_bulk_ingest(tmp_path: Path) -> None:
    """T270-05 (E5): IDENTITY_ANCHOR_BINDING, uid_redirect_map & BULK_HISTORICAL_INGEST."""
    seed_dir = _init_seed(tmp_path / "seed_e5_spam")
    hist_sha = _write_evidence(seed_dir, "req270 e5 historical anchor seed")

    # Gen 1: undecided master row, 0 chunks
    b1 = tmp_path / "batch_e5_gen1"
    ev1 = _write_evidence(b1, "req270 e5 gen1 evidence")
    _write_json(
        b1 / "operational_checkpoint.json",
        {"release_id": "gen-e5-1", "observed_until": "2026-12-07", "target_season": SEASON_2627},
    )
    _write_json(b1 / "domain_coverage.json", _domain_coverage_payload("2026-12-07T06:00:00Z"))
    _write_jsonl(
        b1 / "master_rows.jsonl",
        [
            {
                "record_key": "MROW-SZ-2018-BIND01",
                "season": SEASON_1819,
                "organization_id": SZ_ORG,
                "organization_name": "深圳新世纪",
                "player_name": "合成老将绑码",
                "person_uid": None,
                "raw_sha256": hist_sha,
            }
        ],
    )
    _write_manifest(b1)
    out1 = tmp_path / "out_e5_gen1"
    refresh_instance_shards(b1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # Gen 2: bind master row + >= 100 historical evidence_chunks
    target_uid = "PERS-HIST-abcdef0123456789"
    _write_jsonl(
        seed_dir / "resolver_decisions.jsonl",
        [
            {
                "decision_id": "DEC-270-SPAM-01",
                "bridge_scope": "TEN_YEAR_MASTER_ROW",
                "decision": "CONFIRMED_SAME_PERSON",
                "class": "HISTORICAL_SHENZHEN_SINGLE_CLUB",
                "record_key": "MROW-SZ-2018-BIND01",
                "player_name": "合成老将绑码",
                "season": SEASON_1819,
                "organization_id": SZ_ORG,
                "target_uid": target_uid,
                "evidence_sha256": hist_sha,
                "signed_by": "human_reviewer_a",
                "signed_at": "2026-12-09T08:00:00Z",
            }
        ],
    )
    b2 = tmp_path / "batch_e5_gen2"
    ev2 = _write_evidence(b2, "req270 e5 gen2 evidence")
    _write_json(
        b2 / "operational_checkpoint.json",
        {"release_id": "gen-e5-2", "observed_until": "2026-12-08", "target_season": SEASON_2627},
    )
    _write_json(b2 / "domain_coverage.json", _domain_coverage_payload("2026-12-08T06:00:00Z"))
    _write_jsonl(
        b2 / "master_rows.jsonl",
        [
            {
                "record_key": "MROW-SZ-2018-BIND01",
                "season": SEASON_1819,
                "organization_id": SZ_ORG,
                "organization_name": "深圳新世纪",
                "player_name": "合成老将绑码",
                "person_uid": None,
                "raw_sha256": hist_sha,
            }
        ],
    )
    chunks = [
        {
            "chunk_id": f"CHK-BULK-{i:04d}",
            "doc_uid": f"DOC-BULK-{i // 10:03d}",
            "revision_family_id": f"REV-BULK-{i // 10:03d}",
            "title": f"合成批量历史白皮书{i:04d}",
            "raw_sha256": ev2,
            "text_sha256": hashlib.sha256(f"bulk text {i}".encode("utf-8")).hexdigest(),
            "source_page": (i % 10) + 1,
            "paragraph_index": i % 5,
            "text": f"合成批量历史档案第{i}段内容。",
            "published_at": "2024-09-01",
            "captured_at": "2026-12-08T06:00:00Z",
            "source_url": None,
            "authority_tier": "OFFICIAL_CBA",
            "epistemic_status": "OFFICIAL_FACT",
            "visibility": "public_safe",
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
            "origin_source_key": "cba_official:bulk:2024",
            "organization_ids": [SZ_ORG],
            "person_uids": [],
            "applicable_domains": ["CBA_5V5"],
            "effective_from": None,
            "effective_to": None,
        }
        for i in range(105)
    ]
    _write_jsonl(b2 / "evidence_chunks.jsonl", chunks)
    _write_manifest(b2)

    out2 = tmp_path / "out_e5_gen2"
    refresh_instance_shards(b2, out2, history_dirs=[seed_dir], previous_output_dir=out1, reject_synthetic_stubs=False)

    ds2 = KnowledgeDataset.from_sharded_dir(out2 / "shards")
    server = TieredKnowledgeMCPServer(ds2)
    changes = _rpc_call(server, "list_changes", {})
    assert changes.get("generation_kind") == "BULK_HISTORICAL_INGEST"
    assert (changes.get("uid_redirect_map") or {}).get("MROW-SZ-2018-BIND01") == target_uid
    assert int(changes.get("suppressed_anchor_bindings_count") or 0) >= 1

    newly = changes.get("newly_occurred_changes") or []
    assert not any(
        "MROW-SZ-2018-BIND01" in json.dumps(item, ensure_ascii=False)
        and item.get("change_reason") != "IDENTITY_ANCHOR_BINDING"
        for item in newly
    )


def test_t270_06_deterministic_comparisons_4_closure_details_and_modularity_ceilings(tmp_path: Path) -> None:
    """T270-06 (E5): deterministic_comparisons, 4 cross-repo closures & test_req269 ceilings."""
    seed_dir = _init_seed(tmp_path / "seed_e5_comp")
    batch = tmp_path / "batch_e5_comp"
    ev = _write_evidence(batch, "req270 e5 comparisons and closure details")
    uid = "PERS-SYN-COMP01"

    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-e5-comp", "observed_until": "2026-12-08", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-08T06:00:00Z"))
    _write_json(batch / "person_registry.json", {"persons": [_person_entry(uid, "合成对比球星", org_id=GD_ORG)]})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", [_roster_entry(uid, "合成对比球星", org_id=GD_ORG, ev_sha=ev)])
    _write_jsonl(
        batch / "club_season_standings.jsonl",
        [
            {
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "season_team_name": "广东东阳光",
                "wins": 9,
                "losses": 2,
                "rank": 2,
                "streak_label": "3连胜",
                "source_url": f"{SOURCE_URL_BASE}/st-gd",
                "regular_raw_sha256": ev,
            },
            {
                "organization_id": SD_ORG,
                "season": SEASON_2627,
                "season_team_name": "山东高速",
                "wins": 6,
                "losses": 5,
                "rank": 7,
                "streak_label": "1连败",
                "source_url": f"{SOURCE_URL_BASE}/st-sd",
                "regular_raw_sha256": ev,
            },
        ],
    )

    matches: List[Dict[str, Any]] = []
    logs: List[Dict[str, Any]] = []
    # 6 games: game 0 has 10 pts (season avg lower than recent-5 avg of 22 pts)
    for idx in range(6):
        gid = f"G-270-COMP-{idx:02d}"
        gdate = f"2026-12-{idx + 1:02d}"
        pts = 10 if idx == 0 else 22
        mins = 20.0 if idx == 0 else 32.0
        fgm = 4 if idx == 0 else 8
        matches.append(
            _match_row(
                game_id=gid,
                game_date=gdate,
                home_org_id=GD_ORG,
                away_org_id=SD_ORG,
                home_team_name="广东东阳光",
                away_team_name="山东高速",
                home_score=108,
                away_score=99,
                ev_sha=ev,
                round_label="第12轮",
                match_type="常规赛",
            )
        )
        logs.append(
            _game_log_row(
                record_id=f"gl-comp-{idx:02d}",
                game_id=gid,
                game_date=gdate,
                person_uid=uid,
                player_name="合成对比球星",
                team_id="29124",
                opponent_team_id="29130",
                club="广东东阳光",
                opponent="山东高速",
                ev_sha=ev,
                points=pts,
                minutes_played=mins,
                fgm=fgm,
                fga=14,
            )
        )
    _write_jsonl(batch / "match_results.jsonl", matches)
    _write_jsonl(batch / "game_logs" / "season_2026_2027.jsonl", logs)
    _write_jsonl(
        batch / "content_envelopes.jsonl",
        [
            {
                "envelope_id": "ENV-270-01",
                "source_url": f"{SOURCE_URL_BASE}/news/env-01",
                "title": "合成赛后新闻信封",
                "published_at": "2026-12-06",
                "raw_sha256": ev,
                "origin_source_key": "cba_official:news:2026",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
                "public_excerpt": "广东东阳光主场取胜。",
                "organization_ids": [GD_ORG, SD_ORG],
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_e5_comp"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    server = TieredKnowledgeMCPServer(ds)

    gd = _rpc_call(server, "get_game_dossier", {"game_id": "G-270-COMP-05"})
    mh = gd.get("match_header") or {}
    assert mh.get("phase") == "常规赛"
    assert mh.get("round") == "第12轮"
    sc = gd.get("standings_context") or {}
    assert isinstance(sc.get("home"), dict) and sc["home"].get("wins") == 9 and "brief" in sc["home"]
    assert isinstance(sc.get("away"), dict) and sc["away"].get("wins") == 6 and "brief" in sc["away"]
    opp_ctx = (gd.get("deterministic_comparisons") or {}).get("opponent_strength_context") or {}
    assert isinstance(opp_ctx.get("home_win_pct"), float) and isinstance(opp_ctx.get("away_win_pct"), float)
    assert opp_ctx.get("tier_gap_label")

    pd = _rpc_call(server, "get_person_dossier", {"person_uid": uid})
    r5 = (pd.get("deterministic_comparisons") or {}).get("recent5_vs_season_delta") or {}
    assert isinstance(r5.get("pts_delta"), float) and r5["pts_delta"] > 0.0
    assert isinstance(r5.get("min_delta"), float) and r5["min_delta"] > 0.0
    assert isinstance(r5.get("fg_pct_delta"), float) and r5["fg_pct_delta"] > 0.0

    envs = getattr(ds, "content_envelopes", ()) or ()
    assert any(
        e.get("origin_source_key") == "cba_official:news:2026"
        and e.get("usage_rights_stage") == "PUBLIC_QUOTE_ALLOWED"
        for e in envs
    )

    # Upstream collector health ancestry from approved/snapshots/batch-xxx
    approved_root = tmp_path / "runtime" / "approved"
    snap_batch = approved_root / "snapshots" / "batch-20261209"
    snap_batch.mkdir(parents=True, exist_ok=True)
    _write_json(
        approved_root / "source_health.json",
        {
            "last_status": "SUCCEEDED",
            "consecutive_failures": 0,
            "last_attempt_at": "2026-12-09T06:00:00Z",
            "last_success_at": "2026-12-09T06:00:00Z",
        },
    )
    _write_jsonl(approved_root / "runs.jsonl", [{"status": "SUCCEEDED", "ts": "2026-12-09T06:00:00Z"}])
    health = probe_upstream_collector_health(approved_dir=snap_batch)
    assert health["last_status"] == "SUCCEEDED"

    # test_req269 modularity ceilings & 11-tool lock
    for py_file in (SRC_PKG / "refresh_stages").glob("*.py"):
        assert len(py_file.read_text(encoding="utf-8").splitlines()) <= 1500
    for py_file in (SRC_PKG / "mcp_domains").glob("*.py"):
        assert len(py_file.read_text(encoding="utf-8").splitlines()) <= 1200
    assert len(TIERED_TOOL_DEFINITIONS) == 11
