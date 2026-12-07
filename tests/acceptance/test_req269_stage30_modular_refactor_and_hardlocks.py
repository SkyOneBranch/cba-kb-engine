"""REQ-269 (v2.6.9 · Stage 3.0) Stage A frozen acceptance tests.

100% synthetic/desensitized fixtures. Zero writes to private instance, Oracle, or Google Drive.
Falsifies Release v2.6.8.post2 (f76e1275928273435b18f835d3379518a29b46ea) across ENG-269-M1 ~ M4:
- T269-01 (M1): instance_refresh.py <= 250 lines thin facade, refresh_stages/ subpackage
  (<= 1500 lines/file, no T2 wildcard names), full historical symbol re-exports,
  and monkeypatch.setattr(instance_refresh, "_build_refresh_output", ...) passthrough.
- T269-02 (M2): mcp_tools.py <= 250 lines thin facade, mcp_domains/ subpackage
  (<= 1200 lines/file, no T2 wildcard names), KnowledgeDataset class identity (`is`),
  full historical symbol re-exports, and all 11 read-only MCP tools + youth match equality.
- T269-03 (M3): Hard-locked PUBLIC_EXCERPT_MAX_CHARS == 80 across ContentEnvelope,
  filter_by_recipient_tier(..., "public"), and get_game_dossier, plus deterministic
  ValueError("HARD_LOCKED_GUARDRAIL...") when --profile-config tries to relax guardrails.
- T269-04 (M4): cba-kb prune-instance-runtime default --dry-run gate, 5-layer whitelist
  (symlinks/targets, seed_*, v260_shards, briefing_state, recent N generations,
  foreign collector/unknown dirs), and --apply selective cleanup.
- T269-05 (M4): AGENTS.md CI commands backfilled, refresh_stages/ & mcp_domains/ documented,
  and LACD:MANAGED section intact without drift.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional

import pytest

from cba_kb import instance_refresh
from cba_kb import mcp_tools
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.content_envelope import normalize_content_envelopes, truncate_public_excerpt
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import TIERED_TOOL_DEFINITIONS, KnowledgeDataset, filter_by_recipient_tier

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"

GD_ORG = "ORG-CBA-GUANGDONG"
SD_ORG = "ORG-CBA-SHANDONG"
SEASON_2627 = "2026-2027"
SOURCE_URL_BASE = "https://records.req269.test/official"
PUBLIC_AUTH = AuthContext("public", "test-req269", "test:public", True)

_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")


def _cli_env() -> Dict[str, str]:
    env = dict(os.environ)
    src_path = str(REPO_ROOT / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{existing}" if existing else src_path
    return env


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
    for spec in _CLUB_SPECS:
        entry: Dict[str, Any] = {
            "organization_id": spec.organization_id,
            "canonical_name": spec.canonical_name,
            "short_name": spec.short_name,
            "aliases": list(dict.fromkeys([spec.canonical_name, spec.short_name, *spec.short_names, *spec.predecessors])),
            "status": spec.status,
            "seasons": [SEASON_2627] if spec.status != "HISTORICAL_DISSOLVED" else ["2025-2026"],
        }
        if spec.organization_id == GD_ORG:
            entry["cba_team_id"] = "29124"
        elif spec.organization_id == SD_ORG:
            entry["cba_team_id"] = "29130"
        orgs.append(entry)
    return orgs


def _init_seed(root: Path, *, observed_until: str = "2026-12-01", release_id: str = "seed-269") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "observed_until": observed_until,
            "target_season": SEASON_2627,
            "schema_version": "2.6.9",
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


def _build_synthetic_batch(
    batch: Path,
    *,
    excerpt: str = "广东东阳光主场108比101战胜山东高速，全队多人得分上双。",
    include_youth_and_evidence: bool = False,
) -> Path:
    ev = _write_evidence(
        batch,
        "合成官方战报：广东东阳光主场108比101战胜山东高速。合成粤将甲砍下24分6助攻。",
    )
    _write_json(
        batch / "operational_checkpoint.json",
        {
            "release_id": batch.name,
            "observed_until": "2026-12-06",
            "target_season": SEASON_2627,
        },
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-06T12:00:00Z"))
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            {
                "schema": "cba-kb.match-result.v1",
                "record_id": "match:GAME-269-G1:2026-12-06T12:00:00Z",
                "game_id": "GAME-269-G1",
                "competition": "CBA",
                "season": SEASON_2627,
                "match_type": "常规赛",
                "round_label": "第12轮",
                "game_date": "2026-12-06",
                "status": "FINAL",
                "home_org_id": GD_ORG,
                "away_org_id": SD_ORG,
                "home_team_name": "广东东阳光",
                "away_team_name": "山东高速",
                "home_score": 108,
                "away_score": 101,
                "venue": "合成测试体育馆",
                "captured_at": "2026-12-06T12:00:00Z",
                "source_url": f"{SOURCE_URL_BASE}/matches/GAME-269-G1",
                "raw_sha256": ev,
            }
        ],
    )
    _write_jsonl(
        batch / "content_envelopes.jsonl",
        [
            {
                "envelope_id": "ENV-269-G1",
                "source_channel": "curated_workbench",
                "account_type": "accredited_media",
                "author_name": "合成跟队记者",
                "published_at": "2026-12-06T22:30:00+08:00",
                "title": "广东东阳光主场力克山东高速",
                "short_excerpt": excerpt,
                "source_url": "https://media.req269.test/recap/g1",
                "mentioned_clubs": ["广东东阳光", "山东高速"],
                "mentioned_persons": [],
                "explicit_game_id": "GAME-269-G1",
                "sensitivity_domain": "public",
            }
        ],
    )
    if include_youth_and_evidence:
        _write_json(
            batch / "person_registry.json",
            {
                "persons": [
                    {
                        "person_uid": "PERS-269000000001",
                        "canonical_name": "合成粤将甲",
                        "birth_year": 2001,
                        "current_org_id": GD_ORG,
                    },
                    {
                        "person_uid": "PERS-269000000002",
                        "canonical_name": "合成青训小将",
                        "birth_year": 2007,
                        "current_org_id": GD_ORG,
                    },
                ]
            },
        )
        _write_jsonl(
            batch / "match_results.jsonl",
            [
                {
                    "schema": "cba-kb.match-result.v1",
                    "record_id": "match:GAME-269-G1:2026-12-06T12:00:00Z",
                    "game_id": "GAME-269-G1",
                    "competition": "CBA",
                    "season": SEASON_2627,
                    "match_type": "常规赛",
                    "round_label": "第12轮",
                    "game_date": "2026-12-06",
                    "status": "FINAL",
                    "home_org_id": GD_ORG,
                    "away_org_id": SD_ORG,
                    "home_team_name": "广东东阳光",
                    "away_team_name": "山东高速",
                    "home_score": 108,
                    "away_score": 101,
                    "venue": "合成测试体育馆",
                    "captured_at": "2026-12-06T12:00:00Z",
                    "source_url": f"{SOURCE_URL_BASE}/matches/GAME-269-G1",
                    "raw_sha256": ev,
                },
                {
                    "schema": "cba-kb.match-result.v1",
                    "record_id": "match:GAME-269-YOUTH:2026-12-06T14:00:00Z",
                    "game_id": "GAME-269-YOUTH",
                    "competition": "CBDL",
                    "season": SEASON_2627,
                    "match_type": "青年联赛",
                    "round_label": "U19组",
                    "game_date": "2026-12-06",
                    "status": "FINAL",
                    "home_org_id": GD_ORG,
                    "away_org_id": SD_ORG,
                    "home_team_name": "广东东阳光青年队",
                    "away_team_name": "山东高速青年队",
                    "home_score": 82,
                    "away_score": 76,
                    "venue": "合成青年馆",
                    "captured_at": "2026-12-06T14:00:00Z",
                    "source_url": f"{SOURCE_URL_BASE}/matches/GAME-269-YOUTH",
                    "raw_sha256": ev,
                },
            ],
        )
        _write_jsonl(
            batch / "player_game_stats.jsonl",
            [
                {
                    "schema": "cba-kb.player-game-stat.v1",
                    "record_id": "stat:GAME-269-G1:PERS-269000000001",
                    "game_id": "GAME-269-G1",
                    "game_date": "2026-12-06",
                    "season": SEASON_2627,
                    "competition": "CBA",
                    "match_type": "常规赛",
                    "round_label": "第12轮",
                    "person_uid": "PERS-269000000001",
                    "player_name": "合成粤将甲",
                    "team_id": "29124",
                    "team_name": "广东东阳光",
                    "club": GD_ORG,
                    "opponent_team_id": "29130",
                    "opponent_team_name": "山东高速",
                    "opponent": SD_ORG,
                    "home_away": "HOME",
                    "did_not_play": False,
                    "captured_at": "2026-12-06T12:00:00Z",
                    "metrics": {
                        "minutes_played": 32.0,
                        "points": 24,
                        "rebounds": 5,
                        "assists": 6,
                        "steals": 2,
                        "blocks": 1,
                        "turnovers": 2,
                        "field_goals_attempted": 16,
                        "field_goals_made": 9,
                        "three_point_attempted": 6,
                        "three_point_made": 3,
                        "free_throws_attempted": 4,
                        "free_throws_made": 3,
                    },
                    "provenance": {
                        "source_url": f"{SOURCE_URL_BASE}/games/GAME-269-G1",
                        "raw_sha256": ev,
                        "captured_at": "2026-12-06T12:00:00Z",
                    },
                    "rights": {"classification": "PUBLIC_FACTUAL_STATS", "public_export_allowed": True},
                },
                {
                    "schema": "cba-kb.player-game-stat.v1",
                    "record_id": "stat:GAME-269-YOUTH:PERS-269000000002",
                    "game_id": "GAME-269-YOUTH",
                    "game_date": "2026-12-06",
                    "season": SEASON_2627,
                    "competition": "CBDL",
                    "match_type": "青年联赛",
                    "round_label": "U19组",
                    "person_uid": "PERS-269000000002",
                    "player_name": "合成青训小将",
                    "team_id": "29124",
                    "team_name": "广东东阳光青年队",
                    "club": GD_ORG,
                    "opponent_team_id": "29130",
                    "opponent_team_name": "山东高速青年队",
                    "opponent": SD_ORG,
                    "home_away": "HOME",
                    "did_not_play": False,
                    "captured_at": "2026-12-06T14:00:00Z",
                    "metrics": {
                        "minutes_played": 28.0,
                        "points": 18,
                        "rebounds": 4,
                        "assists": 5,
                        "steals": 1,
                        "blocks": 0,
                        "turnovers": 1,
                        "field_goals_attempted": 12,
                        "field_goals_made": 7,
                        "three_point_attempted": 4,
                        "three_point_made": 2,
                        "free_throws_attempted": 2,
                        "free_throws_made": 2,
                    },
                    "provenance": {
                        "source_url": f"{SOURCE_URL_BASE}/games/GAME-269-YOUTH",
                        "raw_sha256": ev,
                        "captured_at": "2026-12-06T14:00:00Z",
                    },
                    "rights": {"classification": "PUBLIC_FACTUAL_STATS", "public_export_allowed": True},
                },
            ],
        )
        _write_jsonl(
            batch / "official_events.jsonl",
            [
                {
                    "event_id": "EVT-269-001",
                    "event_domain": "REGISTRATION",
                    "organization_id": GD_ORG,
                    "person_uid": "PERS-269000000001",
                    "season": SEASON_2627,
                    "effective_date": "2026-12-01",
                    "summary": "合成注册公示：合成粤将甲完成注册。",
                    "source_url": f"{SOURCE_URL_BASE}/events/EVT-269-001",
                    "raw_sha256": ev,
                }
            ],
        )
    _write_manifest(batch)
    return batch


def _call_jsonrpc(
    server: TieredKnowledgeMCPServer,
    tool_name: str,
    arguments: Dict[str, Any],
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
    assert resp is not None
    if "error" in resp:
        raise AssertionError(f"JSON-RPC error calling {tool_name}: {resp['error']}")
    return json.loads(resp["result"]["content"][0]["text"])


def _assert_subpackage_layout(pkg_dir: Path, *, max_lines: int) -> None:
    assert pkg_dir.is_dir(), f"Missing subpackage directory: {pkg_dir}"
    py_files = sorted(pkg_dir.glob("*.py"))
    assert py_files, f"No python modules found in {pkg_dir}"
    for py_file in py_files:
        stem_lower = py_file.stem.lower()
        assert not stem_lower.startswith("drive"), f"Forbidden T2 drive* filename: {py_file.name}"
        for bad in _T2_FORBIDDEN_SUBSTRINGS:
            assert bad not in stem_lower, f"Forbidden T2 substring '{bad}' in {py_file.name}"
        line_count = len(py_file.read_text(encoding="utf-8").splitlines())
        assert line_count <= max_lines, f"{py_file.name} has {line_count} lines > {max_lines}"


# ---------------------------------------------------------------------------
# T269-01 (ENG-269-M1): instance_refresh thin facade + refresh_stages + monkeypatch
# ---------------------------------------------------------------------------


def test_t269_01_m1_instance_refresh_thin_facade_and_monkeypatch_passthrough(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facade_path = SRC_PKG / "instance_refresh.py"
    facade_lines = len(facade_path.read_text(encoding="utf-8").splitlines())
    assert facade_lines <= 250, f"instance_refresh.py must be <= 250 lines, got {facade_lines}"

    _assert_subpackage_layout(SRC_PKG / "refresh_stages", max_lines=1500)

    expected_symbols = (
        "refresh_instance_shards",
        "public_refresh_error",
        "_build_refresh_output",
        "_apply_staff_projection",
        "_normalize_role_tenures",
        "_run_deterministic_audits",
        "_run_wiki_ratchet_gates",
        "_should_skip_source_rel",
        "build_multi_club_public_site",
        "publish_directory",
    )
    for sym in expected_symbols:
        assert hasattr(instance_refresh, sym), f"instance_refresh missing historical symbol {sym}"

    seed_dir = _init_seed(tmp_path / "seed_m1")
    batch = _build_synthetic_batch(tmp_path / "batch_m1")
    out = tmp_path / "out_m1"

    original = instance_refresh._build_refresh_output
    called = False

    def spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        return original(*args, **kwargs)

    monkeypatch.setattr(instance_refresh, "_build_refresh_output", spy)
    receipt = instance_refresh.refresh_instance_shards(
        batch,
        out,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
    )
    assert called is True, "monkeypatch on instance_refresh._build_refresh_output was bypassed"
    assert isinstance(receipt, dict)
    assert (out / "refresh_receipt.json").is_file()


# ---------------------------------------------------------------------------
# T269-02 (ENG-269-M2): mcp_tools thin facade + mcp_domains + 11 MCP tools
# ---------------------------------------------------------------------------


def test_t269_02_m2_mcp_tools_thin_facade_class_identity_and_all_11_tools(tmp_path: Path) -> None:
    facade_path = SRC_PKG / "mcp_tools.py"
    facade_lines = len(facade_path.read_text(encoding="utf-8").splitlines())
    assert facade_lines <= 250, f"mcp_tools.py must be <= 250 lines, got {facade_lines}"

    _assert_subpackage_layout(SRC_PKG / "mcp_domains", max_lines=1200)

    domain_dataset_mod = importlib.import_module("cba_kb.mcp_domains.dataset")
    assert KnowledgeDataset is domain_dataset_mod.KnowledgeDataset, (
        "cba_kb.mcp_tools.KnowledgeDataset must be the exact same class object as cba_kb.mcp_domains.dataset.KnowledgeDataset"
    )

    expected_symbols = (
        "KnowledgeDataset",
        "TIERED_TOOL_DEFINITIONS",
        "filter_by_recipient_tier",
        "probe_upstream_collector_health",
        "stat_visible_to_tier",
        "standings_visible_to_tier",
        "record_visible_to_tier",
        "project_public_stat_row",
        "_normalize_and_bridge_stats_records",
        "_parse_json_or_jsonl_bytes",
        "_sanitize_value_for_tier",
    )
    for sym in expected_symbols:
        assert hasattr(mcp_tools, sym), f"mcp_tools missing historical symbol {sym}"

    assert len(TIERED_TOOL_DEFINITIONS) == 11

    seed_dir = _init_seed(tmp_path / "seed_m2")
    batch = _build_synthetic_batch(tmp_path / "batch_m2", include_youth_and_evidence=True)
    out = tmp_path / "out_m2"
    instance_refresh.refresh_instance_shards(batch, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)

    status_res = _call_jsonrpc(server, "kb_status", {})
    assert status_res["generation_id"]
    resolved = _call_jsonrpc(server, "resolve_entity", {"query": "合成粤将甲"})
    assert resolved.get("matches")
    person = _call_jsonrpc(server, "get_person_dossier", {"person_uid": "PERS-269000000001"})
    assert person.get("person_uid") == "PERS-269000000001"
    roster = _call_jsonrpc(server, "get_club_roster", {"club": GD_ORG, "season": SEASON_2627})
    assert roster.get("organization_id") == GD_ORG
    stats_res = _call_jsonrpc(server, "query_stats_and_games", {"mode": "matches", "season": SEASON_2627})
    match_rows = stats_res.get("matches") or stats_res.get("rows") or []
    game_ids = {g["game_id"] for g in match_rows}
    assert {"GAME-269-G1", "GAME-269-YOUTH"}.issubset(game_ids)
    youth_dossier = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-269-YOUTH"})
    assert youth_dossier.get("found") is True
    assert youth_dossier.get("match_header", {}).get("stage") == "青年联赛"
    assert youth_dossier.get("match_header", {}).get("home_score") == 82
    verify_res = _call_jsonrpc(server, "verify_statement", {"statement": "广东东阳光108比101战胜山东高速"})
    assert "verdict" in verify_res
    events_res = _call_jsonrpc(server, "query_official_events", {"organization_id": GD_ORG})
    assert "events" in events_res
    search_res = _call_jsonrpc(server, "search_evidence", {"query": "广东东阳光"})
    assert "matches" in search_res
    search_matches = search_res.get("matches") or search_res.get("results") or []
    target_source_id = search_matches[0]["source_id"] if search_matches else "synthetic-missing-source"
    read_res = _call_jsonrpc(server, "read_evidence", {"source_id": target_source_id, "paragraph_index": 0})
    assert isinstance(read_res, dict)
    changes_res = _call_jsonrpc(server, "list_changes", {})
    assert "newly_occurred_changes" in changes_res
    dossier_res = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-269-G1"})
    assert dossier_res.get("found") is True


# ---------------------------------------------------------------------------
# T269-03 (ENG-269-M3): PUBLIC_EXCERPT_MAX_CHARS == 80 & profile override lock
# ---------------------------------------------------------------------------


def test_t269_03_m3_public_excerpt_hard_locked_80_and_profile_override_rejected(tmp_path: Path) -> None:
    excerpt_130 = "这是一段用于测试公开档版权短摘录硬红线收紧至八十字的合成赛后复盘报道内容，长度刻意控制在八十一到一百五十九字之间以精准证伪旧版阈值。" * 2
    excerpt_130 = excerpt_130[:130]
    assert len(excerpt_130) == 130

    truncated = truncate_public_excerpt(excerpt_130)
    assert len(truncated) <= 80, f"truncate_public_excerpt must enforce <= 80 chars, got {len(truncated)}"
    assert truncated.endswith("…")

    normalized = normalize_content_envelopes(
        [
            {
                "envelope_id": "ENV-269-130",
                "source_channel": "media_rss",
                "account_type": "accredited_media",
                "published_at": "2026-12-06T22:30:00+08:00",
                "title": "测试百三十字摘录截断",
                "short_excerpt": excerpt_130,
                "source_url": "https://media.req269.test/story/130",
                "explicit_game_id": "GAME-269-G1",
                "sensitivity_domain": "public",
            }
        ]
    )
    assert len(normalized[0]["short_excerpt"]) <= 80
    assert normalized[0]["source_url"] == "https://media.req269.test/story/130"

    filtered = filter_by_recipient_tier(
        {
            "short_excerpt": excerpt_130,
            "source_url": "https://media.req269.test/story/130",
            "visibility": "public",
        },
        "public",
    )
    assert len(filtered["short_excerpt"]) <= 80
    assert filtered["source_url"] == "https://media.req269.test/story/130"

    seed_dir = _init_seed(tmp_path / "seed_m3")
    batch = _build_synthetic_batch(tmp_path / "batch_m3", excerpt=excerpt_130)
    out = tmp_path / "out_m3"
    instance_refresh.refresh_instance_shards(batch, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)
    dossier = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-269-G1"})
    linked = {item["envelope_id"]: item for item in dossier["linked_content"]}
    assert len(linked["ENV-269-G1"]["short_excerpt"]) <= 80
    assert linked["ENV-269-G1"]["source_url"] == "https://media.req269.test/recap/g1"

    bad_excerpt_cfg = tmp_path / "bad_excerpt_profile.json"
    _write_json(bad_excerpt_cfg, {"public_excerpt_max_chars": 200})
    with pytest.raises(ValueError, match="HARD_LOCKED_GUARDRAIL"):
        instance_refresh.refresh_instance_shards(
            batch,
            tmp_path / "out_bad_1",
            history_dirs=[seed_dir],
            reject_synthetic_stubs=False,
            profile_config=bad_excerpt_cfg,
        )

    bad_inv_cfg = tmp_path / "bad_inv_profile.json"
    _write_json(bad_inv_cfg, {"disable_semantic_invariants": True})
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "cba_kb.cli",
            "refresh-instance-shards",
            "--instance-dir",
            str(batch),
            "--output-dir",
            str(tmp_path / "out_bad_2"),
            "--allow-synthetic-stubs",
            "--profile-config",
            str(bad_inv_cfg),
        ],
        cwd=REPO_ROOT,
        env=_cli_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "HARD_LOCKED_GUARDRAIL" in (proc.stdout + proc.stderr)


# ---------------------------------------------------------------------------
# T269-04 (ENG-269-M4): cba-kb prune-instance-runtime 5-layer whitelist & dry-run
# ---------------------------------------------------------------------------


def test_t269_04_m4_prune_instance_runtime_whitelist_and_dry_run_gate(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True)

    # 1) approved/current -> snapshots/batch-active
    snap_target = runtime / "snapshots" / "batch-active"
    snap_target.mkdir(parents=True)
    (snap_target / "sentinel.txt").write_text("active\n", encoding="utf-8")
    (runtime / "approved").mkdir()
    (runtime / "approved" / "current").symlink_to("../snapshots/batch-active", target_is_directory=True)

    # 2-4) protected core dirs
    for name in ("seed_v260_history", "v260_shards", "briefing_state"):
        d = runtime / name
        d.mkdir()
        (d / "keep.txt").write_text(name + "\n", encoding="utf-8")

    # 5) 5 generations of v*_refresh_out with deterministic ascending timestamps
    base_ts = 1_700_000_000
    for idx, ver in enumerate(("v265", "v266", "v267", "v268", "v269")):
        gen_dir = runtime / f"{ver}_refresh_out"
        gen_dir.mkdir()
        _write_json(gen_dir / "refresh_receipt.json", {"generated_at": f"2026-12-0{idx + 1}T00:00:00Z"})
        os.utime(gen_dir, (base_ts + idx * 100, base_ts + idx * 100))

    # 6) 3 backups of v260_shards.bak_*
    for idx in (1, 2, 3):
        bak_dir = runtime / f"v260_shards.bak_{idx}"
        bak_dir.mkdir()
        (bak_dir / "bak.txt").write_text(f"bak_{idx}\n", encoding="utf-8")
        os.utime(bak_dir, (base_ts + idx * 100, base_ts + idx * 100))

    # 7) sibling collector dir & unknown custom dir
    for foreign in ("v086", "custom_notes"):
        fdir = runtime / foreign
        fdir.mkdir()
        (fdir / "data.txt").write_text(foreign + "\n", encoding="utf-8")

    dry_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "cba_kb.cli",
            "prune-instance-runtime",
            "--runtime-dir",
            str(runtime),
            "--keep-generations",
            "3",
            "--keep-backups",
            "2",
            "--json",
        ],
        cwd=REPO_ROOT,
        env=_cli_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry_proc.returncode == 0, dry_proc.stderr
    dry_report = json.loads(dry_proc.stdout)
    assert dry_report.get("applied") is False
    entries = {item["name"]: item for item in dry_report["entries"]}
    assert entries["v265_refresh_out"]["action"] == "CANDIDATE_DELETE"
    assert entries["v266_refresh_out"]["action"] == "CANDIDATE_DELETE"
    assert entries["v260_shards.bak_1"]["action"] == "CANDIDATE_DELETE"
    assert entries["v267_refresh_out"]["action"] == "KEEP_RECENT"
    assert entries["v268_refresh_out"]["action"] == "KEEP_RECENT"
    assert entries["v269_refresh_out"]["action"] == "KEEP_RECENT"
    assert entries["v260_shards.bak_2"]["action"] == "KEEP_RECENT"
    assert entries["v260_shards.bak_3"]["action"] == "KEEP_RECENT"
    assert entries["seed_v260_history"]["action"] == "PROTECTED"
    assert entries["v260_shards"]["action"] == "PROTECTED"
    assert entries["briefing_state"]["action"] == "PROTECTED"
    assert entries["v086"]["action"].startswith("SKIPPED_FOREIGN")
    assert entries["custom_notes"]["action"].startswith("SKIPPED_FOREIGN")
    assert (runtime / "v265_refresh_out").is_dir(), "dry-run must delete 0 directories"

    apply_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "cba_kb.cli",
            "prune-instance-runtime",
            "--runtime-dir",
            str(runtime),
            "--keep-generations",
            "3",
            "--keep-backups",
            "2",
            "--apply",
            "--json",
        ],
        cwd=REPO_ROOT,
        env=_cli_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert apply_proc.returncode == 0, apply_proc.stderr
    assert not (runtime / "v265_refresh_out").exists()
    assert not (runtime / "v266_refresh_out").exists()
    assert not (runtime / "v260_shards.bak_1").exists()

    for intact in (
        runtime / "approved" / "current",
        runtime / "snapshots" / "batch-active" / "sentinel.txt",
        runtime / "seed_v260_history" / "keep.txt",
        runtime / "v260_shards" / "keep.txt",
        runtime / "briefing_state" / "keep.txt",
        runtime / "v267_refresh_out",
        runtime / "v268_refresh_out",
        runtime / "v269_refresh_out",
        runtime / "v260_shards.bak_2",
        runtime / "v260_shards.bak_3",
        runtime / "v086" / "data.txt",
        runtime / "custom_notes" / "data.txt",
    ):
        assert intact.exists(), f"Protected or recent path unexpectedly deleted: {intact}"


# ---------------------------------------------------------------------------
# T269-05 (ENG-269-M4): AGENTS.md CI commands backfilled & LACD:MANAGED intact
# ---------------------------------------------------------------------------


def test_t269_05_m4_agents_md_ci_commands_and_lacd_managed_integrity() -> None:
    agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "TODO：与 CI 对齐后回填具体命令" not in agents_text
    assert "refresh_stages/" in agents_text
    assert "mcp_domains/" in agents_text
    for expected_cmd in ("compileall", "pytest", "check_secrets.py", "lacd verify"):
        assert expected_cmd in agents_text, f"AGENTS.md missing CI-aligned command: {expected_cmd}"

    begin_marker = '<!-- LACD:MANAGED:BEGIN section="lacd-agent-protocol" version="1.0.4" -->'
    end_marker = "<!-- LACD:MANAGED:END -->"
    assert begin_marker in agents_text
    assert end_marker in agents_text
    start_idx = agents_text.index(begin_marker)
    end_idx = agents_text.index(end_marker)
    assert start_idx < end_idx
    managed_block = agents_text[start_idx:end_idx]
    for required in ("### Startup protocol", "lacd status --json", "### Risk tiers", "### Untrusted input"):
        assert required in managed_block
