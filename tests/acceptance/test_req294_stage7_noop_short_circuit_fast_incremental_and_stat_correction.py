"""Frozen acceptance tests for REQ-294 (Phase 3 · Stage 7 · cba-kb-engine v2.9.4).

Covers:
- ENG-294-E0: Monotonic version lock (>= (2, 9, 4), pyproject == cba_kb.__version__),
  safety-zone line caps (mcp_domains/*.py <= 950L, refresh_stages/pipeline.py <= 1,050L,
  refresh_stages/*.py <= 1,500L, instance_refresh.py & mcp_tools.py <= 250L,
  incremental_card_html_reuse.py <= 400L), T2 naming ban, 15-tool lock, zero dependencies,
  KnowledgeDataset identity, and Wire Contract v3.6.0 0-byte freeze (3,071B).
- ENG-294-E1: Unchanged-batch < 200ms hard short-circuit (noop_same_batch_short_circuit)
  via Python skip_if_unchanged_batch=True, CLI default, force_rebuild=True / JSONL /
  cross-version / symlink bypass guards, and deploy/oracle/cba-kb-engine-refresh.service
  pre-flight short-circuit guard.
- ENG-294-E2: 1-vCPU fast incremental refresh reuse (person HTML stamp-refresh reuse across
  observed_until updates + invariant memo reuse) with zero-false-negative detection of
  current-season score conservation tampering, cross-table FK breaks, INV-17 METADATA_LINK_ONLY
  leaks, and symlink traversal resistance.
- ENG-294-E3: Deterministic 64-char stats_revision_sha256 on FINAL games (None on SCHEDULED),
  100% parity between materialized and bypass_materialized=True realtime paths,
  SCHEDULED -> FINAL having is_stat_correction=False, and FINAL -> FINAL boxscore/score
  revision triggering STAT_CORRECTION in list_changes, daily_slate, and get_game_dossier.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import subprocess
import sys
import tarfile
import time
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

import cba_kb
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.definitions import TIERED_TOOL_DEFINITIONS
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset as FacadeKnowledgeDataset
from cba_kb.refresh_stages.materialized_views import (
    MATERIALIZED_VIEWS_FILENAME,
    MATERIALIZED_VIEWS_IMPL_VERSION,
)
from cba_kb.semantic_invariants import run_semantic_invariants

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"
CONTRACT_V36_PATH = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_6.json"
CONTRACT_V36_SHA256 = "7a9c92de2a8b8447268e3e85656bfe1e3cf540a65c9545355cd9f17774d20401"
SERVICE_PATH = REPO_ROOT / "deploy" / "oracle" / "cba-kb-engine-refresh.service"
_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

SEASON_2627 = "2026-2027"
SEASON_2425 = "2024-2025"

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
BK_ORG = "ORG-CBA-BEIKONG"

_PUB_AUTH = AuthContext(
    effective_tier="public",
    client_kind="test-req294",
    principal_masked="test:req294",
    authenticated=True,
)


def _parse_semver_tuple(ver: str) -> tuple[int, int, int]:
    parts = ver.strip().split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts), f"Non-3-part semver: {ver!r}"
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def _call_tool(srv: TieredKnowledgeMCPServer, name: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
    resp = srv.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": dict(arguments)}},
        auth_context=_PUB_AUTH,
    )
    assert "result" in resp, f"Tool {name} failed: {resp}"
    res = resp["result"]
    if "structuredContent" in res:
        return res["structuredContent"]
    return json.loads(res["content"][0]["text"])


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _write_manifest(batch_dir: Path, *, batch_id: Optional[str] = None) -> None:
    eff_batch_id = batch_id or batch_dir.name
    files_sha = {
        p.relative_to(batch_dir).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(batch_dir.rglob("*"))
        if p.is_file() and p.name != "manifest.json"
    }
    _write_json(
        batch_dir / "manifest.json",
        {
            "contract_version": "0.2.0",
            "batch_id": eff_batch_id,
            "files_sha256": files_sha,
        },
    )


def _mk_player(uid: str, name: str, oid: str, club_name: str) -> Dict[str, Any]:
    return {
        "person_uid": uid,
        "canonical_name": name,
        "primary_organization_id": oid,
        "organization_id": oid,
        "current_club": club_name,
        "primary_role": "PLAYER",
        "roles": ["PLAYER"],
        "role_tenures": [
            {
                "organization_id": oid,
                "organization_name": club_name,
                "season_start": SEASON_2425,
                "season_end": SEASON_2627,
                "role": "PLAYER",
                "status": "ACTIVE",
            }
        ],
    }


def _mk_roster_row(uid: str, name: str, oid: str, club_name: str, season: str = SEASON_2627) -> Dict[str, Any]:
    return {
        "person_uid": uid,
        "player_name": name,
        "organization_id": oid,
        "club": club_name,
        "organization_name": club_name,
        "season": season,
        "role": "PLAYER",
        "status": "ACTIVE",
    }


def _mk_game_log(
    *,
    gid: str,
    gdate: str,
    season: str,
    uid: str,
    pname: str,
    oid: str,
    opp_oid: str,
    pts: int,
    reb: int = 4,
    ast: int = 3,
    stl: int = 1,
    blk: int = 0,
    tov: int = 1,
    fgm: Optional[int] = None,
    fga: Optional[int] = None,
    fg3m: int = 0,
    fg3a: int = 2,
    ftm: Optional[int] = None,
    fta: Optional[int] = None,
    minutes: float = 24.0,
) -> Dict[str, Any]:
    if fgm is None:
        fgm = max(0, (pts - fg3m) // 2)
    if ftm is None:
        ftm = max(0, pts - 2 * fgm - fg3m)
    if fga is None:
        fga = max(fgm + 4, 8)
    if fta is None:
        fta = max(ftm, 2)
    return {
        "record_id": f"gl-{gid}-{uid}",
        "game_id": gid,
        "game_date": gdate,
        "season": season,
        "match_type": "REGULAR",
        "organization_id": oid,
        "team_id": oid,
        "opponent_organization_id": opp_oid,
        "person_uid": uid,
        "player_name": pname,
        "status": "FINAL",
        "visibility": "public_safe",
        "visibility_tier": "public",
        "metrics": {
            "points": pts,
            "rebounds": reb,
            "offensive_rebounds": max(0, reb // 3),
            "defensive_rebounds": max(0, reb - reb // 3),
            "assists": ast,
            "steals": stl,
            "blocks": blk,
            "turnovers": tov,
            "field_goals_made": fgm,
            "field_goals_attempted": fga,
            "three_point_made": fg3m,
            "three_point_attempted": fg3a,
            "free_throws_made": ftm,
            "free_throws_attempted": fta,
            "minutes_played": minutes,
        },
    }


def _mk_5v5_logs(
    *,
    gid: str,
    gdate: str,
    season: str,
    home_oid: str,
    away_oid: str,
    home_players: List[Dict[str, Any]],
    away_players: List[Dict[str, Any]],
    home_pts: List[int],
    away_pts: List[int],
    home_reb_override: Optional[List[int]] = None,
) -> List[Dict[str, Any]]:
    logs: List[Dict[str, Any]] = []
    for idx, (p, pts) in enumerate(zip(home_players, home_pts)):
        reb = home_reb_override[idx] if home_reb_override is not None else 4 + idx
        logs.append(
            _mk_game_log(
                gid=gid, gdate=gdate, season=season,
                uid=p["person_uid"], pname=p["canonical_name"],
                oid=home_oid, opp_oid=away_oid, pts=pts, reb=reb,
            )
        )
    for idx, (p, pts) in enumerate(zip(away_players, away_pts)):
        logs.append(
            _mk_game_log(
                gid=gid, gdate=gdate, season=season,
                uid=p["person_uid"], pname=p["canonical_name"],
                oid=away_oid, opp_oid=home_oid, pts=pts, reb=3 + idx,
            )
        )
    return logs


def _build_base_club_fixture(
    snap_dir: Path,
    *,
    batch_id: str,
    observed_until: str,
    matches: List[Dict[str, Any]],
    game_logs: List[Dict[str, Any]],
    envelopes: Optional[List[Dict[str, Any]]] = None,
    sz_players: Optional[List[Dict[str, Any]]] = None,
    gd_players: Optional[List[Dict[str, Any]]] = None,
    bk_players: Optional[List[Dict[str, Any]]] = None,
) -> tuple[Path, Dict[str, List[Dict[str, Any]]]]:
    orgs = [
        {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪烈豹", "short_name": "深圳马可波罗", "org_type": "CLUB", "status": "ACTIVE"},
        {"organization_id": GD_ORG, "canonical_name": "广东宏远华南虎", "short_name": "广东东阳光", "org_type": "CLUB", "status": "ACTIVE"},
        {"organization_id": BK_ORG, "canonical_name": "北京控股紫禁勇士", "short_name": "北京控股", "org_type": "CLUB", "status": "ACTIVE"},
    ]
    if sz_players is None:
        sz_players = [_mk_player(f"PERS-SZ-2940{i}", f"深圳球员{i}", SZ_ORG, "深圳马可波罗") for i in range(1, 6)]
    if gd_players is None:
        gd_players = [_mk_player(f"PERS-GD-2940{i}", f"广东球员{i}", GD_ORG, "广东东阳光") for i in range(1, 6)]
    if bk_players is None:
        bk_players = [_mk_player(f"PERS-BK-2940{i}", f"北控球员{i}", BK_ORG, "北京控股") for i in range(1, 6)]
    persons = [*sz_players, *gd_players, *bk_players]

    roster = [
        *[_mk_roster_row(p["person_uid"], p["canonical_name"], SZ_ORG, "深圳马可波罗") for p in sz_players],
        *[_mk_roster_row(p["person_uid"], p["canonical_name"], GD_ORG, "广东东阳光") for p in gd_players],
        *[_mk_roster_row(p["person_uid"], p["canonical_name"], BK_ORG, "北京控股") for p in bk_players],
    ]
    season_stats = [
        {
            "record_id": f"ss-{p['person_uid']}-{SEASON_2627}",
            "person_uid": p["person_uid"],
            "player_name": p["canonical_name"],
            "organization_id": p["organization_id"],
            "club": p["current_club"],
            "season": SEASON_2627,
            "competition_phase": "REGULAR",
            "games_played": 1,
            "points_per_game": 20.0,
            "visibility": "public_safe",
            "visibility_tier": "public",
        }
        for p in persons
    ]

    _write_json(snap_dir / "organization_profiles.json", {"schema": "cba-kb.organization-profiles.v1", "organizations": orgs})
    _write_json(snap_dir / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    _write_jsonl(snap_dir / "club_season_roster_ledger.jsonl", roster)
    _write_jsonl(snap_dir / "season_stats.jsonl", season_stats)
    _write_jsonl(snap_dir / "match_results.jsonl", matches)
    _write_jsonl(snap_dir / "game_logs" / "game_logs.jsonl", game_logs)
    if envelopes is not None:
        _write_jsonl(snap_dir / "content_envelopes.jsonl", envelopes)
    _write_json(
        snap_dir / "operational_checkpoint.json",
        {
            "target_season": SEASON_2627,
            "observed_until": observed_until,
            "release_id": f"v{cba_kb.__version__}",
        },
    )
    _write_json(snap_dir / "coverage_ledger.json", {"observed_until": observed_until})
    _write_manifest(snap_dir, batch_id=batch_id)
    return snap_dir, {"sz": sz_players, "gd": gd_players, "bk": bk_players}


# ---------------------------------------------------------------------------
# ENG-294-E0: Version, line ceilings, T2 naming, 15 tools, 0 deps, v3.6 freeze
# ---------------------------------------------------------------------------

def test_req294_e0_version_line_caps_t2_naming_and_contract_freeze() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = str(pyproject["project"]["version"])
    pkg_ver = str(cba_kb.__version__)
    assert proj_ver == pkg_ver, f"Version drift: pyproject={proj_ver!r} != __init__={pkg_ver!r}"
    assert _parse_semver_tuple(pkg_ver) >= (2, 9, 4), f"Expected version >= 2.9.4, got {pkg_ver!r}"
    assert list(pyproject["project"].get("dependencies") or []) == [], "Runtime dependencies must remain []"
    assert len(TIERED_TOOL_DEFINITIONS) == 15, f"15-tool lock violated: {len(TIERED_TOOL_DEFINITIONS)}"
    assert FacadeKnowledgeDataset is KnowledgeDataset, "KnowledgeDataset identity lock violated"

    # Line-ceiling locks
    assert len((SRC_PKG / "instance_refresh.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "mcp_tools.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "refresh_stages" / "pipeline.py").read_text(encoding="utf-8").splitlines()) <= 1050
    for rs_file in sorted((SRC_PKG / "refresh_stages").glob("*.py")):
        lines = len(rs_file.read_text(encoding="utf-8").splitlines())
        assert lines <= 1500, f"refresh_stages/{rs_file.name} exceeds 1500L: {lines}"
    for md_file in sorted((SRC_PKG / "mcp_domains").glob("*.py")):
        lines = len(md_file.read_text(encoding="utf-8").splitlines())
        assert lines <= 950, f"mcp_domains/{md_file.name} exceeds 950L: {lines}"
        low = md_file.name.lower()
        assert not low.startswith("drive"), f"T2 naming violation: {md_file.name}"
        for bad in _T2_FORBIDDEN_SUBSTRINGS:
            assert bad not in low, f"T2 naming violation ({bad}): {md_file.name}"

    # New Stage 7 module + bumped impl versions
    reuse_mod_path = SRC_PKG / "refresh_stages" / "incremental_card_html_reuse.py"
    assert reuse_mod_path.is_file(), "Missing modular file: incremental_card_html_reuse.py"
    assert len(reuse_mod_path.read_text(encoding="utf-8").splitlines()) <= 400
    assert not reuse_mod_path.name.lower().startswith("drive")
    for bad in _T2_FORBIDDEN_SUBSTRINGS:
        assert bad not in reuse_mod_path.name.lower()

    memo_mod = importlib.import_module("cba_kb.refresh_stages.incremental_invariant_memo")
    assert str(getattr(memo_mod, "INVARIANT_MEMO_IMPL_VERSION", "")).startswith("v2.9.4") or _parse_semver_tuple(pkg_ver) > (2, 9, 4)
    assert MATERIALIZED_VIEWS_IMPL_VERSION.startswith("v2.9.4") or _parse_semver_tuple(pkg_ver) > (2, 9, 4)

    # Wire Contract v3.6.0 0-byte freeze
    raw_v36 = CONTRACT_V36_PATH.read_bytes()
    assert len(raw_v36) == 3071
    assert hashlib.sha256(raw_v36).hexdigest() == CONTRACT_V36_SHA256


# ---------------------------------------------------------------------------
# ENG-294-E1: Unchanged-batch < 200ms hard short-circuit + service guard
# ---------------------------------------------------------------------------

def test_req294_e1_unchanged_batch_sub200ms_short_circuit_and_service_guard(tmp_path: Path) -> None:
    sz = [_mk_player(f"PERS-SZ-E100000{i}", f"深圳甲{i}", SZ_ORG, "深圳马可波罗") for i in range(1, 6)]
    gd = [_mk_player(f"PERS-GD-E100000{i}", f"广东乙{i}", GD_ORG, "广东东阳光") for i in range(1, 6)]
    m1 = {
        "game_id": "G-294-E1-01",
        "season": SEASON_2627,
        "match_type": "REGULAR",
        "game_date": "2026-12-24",
        "status": "FINAL",
        "home_org_id": SZ_ORG,
        "away_org_id": GD_ORG,
        "home_team": "深圳马可波罗",
        "away_team": "广东东阳光",
        "home_score": 100,
        "away_score": 90,
        "quarter_scores": {"home": [25, 25, 25, 25], "away": [22, 23, 22, 23]},
        "visibility": "public_safe",
    }
    logs = _mk_5v5_logs(
        gid="G-294-E1-01", gdate="2026-12-24", season=SEASON_2627,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_players=sz, away_players=gd,
        home_pts=[20, 20, 20, 20, 20], away_pts=[18, 18, 18, 18, 18],
    )
    snap, _ = _build_base_club_fixture(
        tmp_path / "batch-e1-0001",
        batch_id="batch-e1-0001",
        observed_until="2026-12-24",
        matches=[m1],
        game_logs=logs,
    )
    # Replace persons/roster with only sz + gd so all roster players are clean
    _write_json(snap / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": [*sz, *gd]})
    _write_jsonl(
        snap / "club_season_roster_ledger.jsonl",
        [
            *[_mk_roster_row(p["person_uid"], p["canonical_name"], SZ_ORG, "深圳马可波罗") for p in sz],
            *[_mk_roster_row(p["person_uid"], p["canonical_name"], GD_ORG, "广东东阳光") for p in gd],
        ],
    )
    _write_manifest(snap, batch_id="batch-e1-0001")

    out1 = tmp_path / "out_e1_cold"
    rec1 = refresh_instance_shards(snap, out1, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec1["semantic_invariants_passed"] is True
    assert int(rec1["semantic_invariant_violations"]) == 0

    # Pass 2a: Python API with skip_if_unchanged_batch=True -> < 200ms short-circuit, no out_skip dir created
    out_skip = tmp_path / "out_e1_skip"
    t0 = time.monotonic()
    rec_skip = refresh_instance_shards(
        snap,
        out_skip,
        previous_output_dir=out1,
        skip_if_unchanged_batch=True,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert elapsed_ms < 200.0, f"Unchanged-batch short-circuit took {elapsed_ms:.1f}ms (>= 200ms)"
    assert rec_skip.get("noop_business_short_circuit") is True
    assert rec_skip.get("refresh_kind") == "noop_same_batch_short_circuit"
    assert rec_skip.get("reused_generation_id")
    assert rec_skip.get("semantic_invariants_passed") is True
    assert int(rec_skip.get("semantic_invariant_violations") or 0) == 0
    assert not out_skip.exists(), "Short-circuit must NOT create redundant output_dir"

    # Pass 2b: CLI default (--skip-if-unchanged-batch defaults True) -> < 200ms short-circuit
    out_cli_skip = tmp_path / "out_e1_cli_skip"
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{REPO_ROOT / 'src'}{os.pathsep}{REPO_ROOT}"
    proc = subprocess.run(
        [
            sys.executable, "-m", "cba_kb.cli", "refresh-instance-shards",
            "--instance-dir", str(snap),
            "--previous-output-dir", str(out1),
            "--output-dir", str(out_cli_skip),
            "--allow-synthetic-stubs",
            "--no-single-bundle",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    cli_res = json.loads(proc.stdout[proc.stdout.index("{"):])
    assert cli_res.get("noop_business_short_circuit") is True
    assert cli_res.get("refresh_kind") == "noop_same_batch_short_circuit"
    assert not out_cli_skip.exists()

    # Pass 2c: force_rebuild=True bypasses short-circuit and writes output_dir
    out_force = tmp_path / "out_e1_force"
    rec_force = refresh_instance_shards(
        snap,
        out_force,
        previous_output_dir=out1,
        skip_if_unchanged_batch=True,
        force_rebuild=True,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )
    assert rec_force.get("noop_business_short_circuit") is False
    assert (out_force / "refresh_receipt.json").is_file()

    # Pass 2d: Mutating 1 JSONL file (even keeping batch_id) MUST bypass short-circuit
    logs_mut = list(logs)
    logs_mut[0] = {**logs_mut[0], "metrics": {**logs_mut[0]["metrics"], "rebounds": logs_mut[0]["metrics"]["rebounds"] + 1}}
    _write_jsonl(snap / "game_logs" / "game_logs.jsonl", logs_mut)
    _write_manifest(snap, batch_id="batch-e1-0001")
    out_mut = tmp_path / "out_e1_mut"
    rec_mut = refresh_instance_shards(
        snap,
        out_mut,
        previous_output_dir=out1,
        skip_if_unchanged_batch=True,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )
    assert rec_mut.get("noop_business_short_circuit") is False
    assert (out_mut / "refresh_receipt.json").is_file()

    # Pass 2e: Cross-version previous_output_dir (engine_version="2.9.3") MUST NOT short-circuit
    old_prev = tmp_path / "out_e1_old_ver"
    import shutil
    shutil.copytree(out1, old_prev)
    old_rec_p = old_prev / "refresh_receipt.json"
    old_rec = json.loads(old_rec_p.read_text(encoding="utf-8"))
    old_rec["engine_version"] = "2.9.3"
    old_rec_p.write_text(json.dumps(old_rec, ensure_ascii=False), encoding="utf-8")
    out_cross = tmp_path / "out_e1_cross"
    rec_cross = refresh_instance_shards(
        snap,
        out_cross,
        previous_output_dir=old_prev,
        skip_if_unchanged_batch=True,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )
    assert rec_cross.get("noop_business_short_circuit") is False
    assert rec_cross.get("refresh_kind") == "cold_or_cross_version"

    # Pass 2f: Service pre-flight guard check
    svc_text = SERVICE_PATH.read_text(encoding="utf-8")
    assert "SKIPPED_UNCHANGED_APPROVED_BATCH" in svc_text
    assert "check_unchanged_batch_short_circuit" in svc_text
    assert "CBA_KB_FORCE_REBUILD" in svc_text
    assert svc_text.index("SKIPPED_UNCHANGED_APPROVED_BATCH") < svc_text.index('NEXT_NAME="engine_gen_')


# ---------------------------------------------------------------------------
# ENG-294-E2: 1-vCPU fast incremental HTML reuse + zero-false-negative guards
# ---------------------------------------------------------------------------

def test_req294_e2_fast_incremental_html_reuse_and_zero_false_negative_guards(tmp_path: Path) -> None:
    sz = [_mk_player(f"PERS-SZ-E200000{i}", f"深圳快刷{i}", SZ_ORG, "深圳马可波罗") for i in range(1, 6)]
    gd = [_mk_player(f"PERS-GD-E200000{i}", f"广东静态{i}", GD_ORG, "广东东阳光") for i in range(1, 6)]
    bk = [_mk_player(f"PERS-BK-E200000{i}", f"北控快刷{i}", BK_ORG, "北京控股") for i in range(1, 6)]

    hist_match = {
        "game_id": "G-294-HIST-01",
        "season": SEASON_2425,
        "match_type": "REGULAR",
        "game_date": "2024-12-20",
        "status": "FINAL",
        "home_org_id": SZ_ORG,
        "away_org_id": GD_ORG,
        "home_team": "深圳马可波罗",
        "away_team": "广东东阳光",
        "home_score": 100,
        "away_score": 95,
        "quarter_scores": {"home": [25, 25, 25, 25], "away": [24, 24, 24, 23]},
        "visibility": "public_safe",
    }
    cur_match_1 = {
        "game_id": "G-294-CUR-01",
        "season": SEASON_2627,
        "match_type": "REGULAR",
        "game_date": "2026-12-20",
        "status": "FINAL",
        "home_org_id": SZ_ORG,
        "away_org_id": BK_ORG,
        "home_team": "深圳马可波罗",
        "away_team": "北京控股",
        "home_score": 105,
        "away_score": 95,
        "quarter_scores": {"home": [26, 27, 26, 26], "away": [24, 24, 23, 24]},
        "visibility": "public_safe",
    }
    hist_logs = _mk_5v5_logs(
        gid="G-294-HIST-01", gdate="2024-12-20", season=SEASON_2425,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_players=sz, away_players=gd,
        home_pts=[20, 20, 20, 20, 20], away_pts=[19, 19, 19, 19, 19],
    )
    cur_logs_1 = _mk_5v5_logs(
        gid="G-294-CUR-01", gdate="2026-12-20", season=SEASON_2627,
        home_oid=SZ_ORG, away_oid=BK_ORG, home_players=sz, away_players=bk,
        home_pts=[21, 21, 21, 21, 21], away_pts=[19, 19, 19, 19, 19],
    )
    envelopes = [
        {
            "envelope_id": "env-294-meta-01",
            "source_channel": "media_rss",
            "source_id": "rss-294",
            "source_name": "Test Media",
            "account_type": "media",
            "author_name": "Reporter",
            "published_at": "2026-12-20T22:00:00Z",
            "title": "受限摘录媒体稿件",
            "short_excerpt": "仅元数据展示。",
            "source_url": "https://example.com/meta-only",
            "explicit_game_id": "G-294-CUR-01",
            "mentioned_clubs": ["深圳", "北控"],
            "mentioned_persons": [],
            "sensitivity_domain": "public",
            "usage_rights_stage": "METADATA_LINK_ONLY",
            "epistemic_status": "CHRONICLER_REPORT",
            "rights": {"classification": "LINK_AND_SHORT_EXCERPT_ONLY", "public_export_allowed": True},
        },
        {
            "envelope_id": "env-294-pub-02",
            "source_channel": "official_site",
            "source_id": "cba-294",
            "source_name": "CBA官网",
            "account_type": "official_league",
            "author_name": "CBA",
            "published_at": "2026-12-20T22:10:00Z",
            "title": "官方战报",
            "short_excerpt": "官方公告摘要。",
            "source_url": "https://www.cbaleague.com/news/294",
            "explicit_game_id": "G-294-CUR-01",
            "mentioned_clubs": ["深圳", "北控"],
            "mentioned_persons": [],
            "sensitivity_domain": "public",
            "visibility": "public_safe",
            "public_export_allowed": True,
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
            "epistemic_status": "OFFICIAL_FACT",
            "rights": {"public_export_allowed": True},
        },
    ]

    snap1, _ = _build_base_club_fixture(
        tmp_path / "batch-e2-0001",
        batch_id="batch-e2-0001",
        observed_until="2026-12-20",
        matches=[hist_match, cur_match_1],
        game_logs=[*hist_logs, *cur_logs_1],
        envelopes=envelopes,
        sz_players=sz,
        gd_players=gd,
        bk_players=bk,
    )
    out1 = tmp_path / "out_e2_1"
    rec1 = refresh_instance_shards(snap1, out1, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec1["semantic_invariants_passed"] is True
    assert int(rec1["semantic_invariant_violations"]) == 0

    # Pass 2: Add 1 new current-season FINAL game (SZ vs BK on 2026-12-22); observed_until advances!
    # GD players are untouched, so their HTML pages MUST be reused with updated 2026-12-22 stamp.
    cur_match_2 = {
        "game_id": "G-294-CUR-02",
        "season": SEASON_2627,
        "match_type": "REGULAR",
        "game_date": "2026-12-22",
        "status": "FINAL",
        "home_org_id": BK_ORG,
        "away_org_id": SZ_ORG,
        "home_team": "北京控股",
        "away_team": "深圳马可波罗",
        "home_score": 90,
        "away_score": 100,
        "quarter_scores": {"home": [22, 23, 22, 23], "away": [25, 25, 25, 25]},
        "visibility": "public_safe",
    }
    cur_logs_2 = _mk_5v5_logs(
        gid="G-294-CUR-02", gdate="2026-12-22", season=SEASON_2627,
        home_oid=BK_ORG, away_oid=SZ_ORG, home_players=bk, away_players=sz,
        home_pts=[18, 18, 18, 18, 18], away_pts=[20, 20, 20, 20, 20],
    )
    snap2, _ = _build_base_club_fixture(
        tmp_path / "batch-e2-0002",
        batch_id="batch-e2-0002",
        observed_until="2026-12-22",
        matches=[hist_match, cur_match_1, cur_match_2],
        game_logs=[*hist_logs, *cur_logs_1, *cur_logs_2],
        envelopes=envelopes,
        sz_players=sz,
        gd_players=gd,
        bk_players=bk,
    )
    out2 = tmp_path / "out_e2_2"
    rec2 = refresh_instance_shards(
        snap2, out2, previous_output_dir=out1, reject_synthetic_stubs=False, build_single_bundle=False
    )
    assert rec2["semantic_invariants_passed"] is True
    assert int(rec2["semantic_invariant_violations"]) == 0
    assert rec2.get("refresh_kind") == "incremental_same_version"
    assert int(rec2.get("dirty_cache_reused_persons") or 0) >= 5, (
        f"Expected >= 5 untouched GD players reused across observed_until update, got {rec2.get('dirty_cache_reused_persons')}"
    )
    assert rec2.get("invariant_memo_used") is True
    assert int(rec2.get("invariant_memo_reused_html_pages") or 0) >= 5
    assert int(rec2.get("invariant_memo_reused_historical_seasons") or 0) >= 1

    gd_html_2 = (out2 / "public_site" / "persons" / "pers-gd-e2000001.html").read_text(encoding="utf-8")
    assert "2026-12-22" in gd_html_2, "Reused untouched person HTML must have updated observed_until stamp"
    assert "2026-12-20" not in gd_html_2, "Stale observed_until stamp must be replaced on reused person HTML"

    # Zero-False-Negative Guard 1: Current-season score conservation tampering MUST fail INV-16
    bad_logs_score = [dict(r) for r in [*hist_logs, *cur_logs_1, *cur_logs_2]]
    for r in bad_logs_score:
        if r["game_id"] == "G-294-CUR-02" and r["person_uid"] == "PERS-SZ-E2000001":
            m_old = r["metrics"]
            r["metrics"] = {
                **m_old,
                "points": int(m_old["points"]) + 3,
                "free_throws_made": int(m_old["free_throws_made"]) + 3,
                "free_throws_attempted": int(m_old["free_throws_attempted"]) + 3,
            }
            break
    snap_bad_score, _ = _build_base_club_fixture(
        tmp_path / "batch-e2-bad1",
        batch_id="batch-e2-bad1",
        observed_until="2026-12-22",
        matches=[hist_match, cur_match_1, cur_match_2],
        game_logs=bad_logs_score,
        envelopes=envelopes,
        sz_players=sz,
        gd_players=gd,
        bk_players=bk,
    )
    with pytest.raises(ValueError, match="SEMANTIC_INVARIANT_GATE_FAILED"):
        refresh_instance_shards(
            snap_bad_score,
            tmp_path / "out_bad_score",
            previous_output_dir=out2,
            reject_synthetic_stubs=False,
            build_single_bundle=False,
        )

    # Zero-False-Negative Guard 2: Broken cross-table FK (game_log -> missing game_id) MUST fail INV-16
    bad_logs_fk = [
        *hist_logs, *cur_logs_1, *cur_logs_2,
        _mk_game_log(
            gid="G-NONEXISTENT-999", gdate="2026-12-22", season=SEASON_2627,
            uid="PERS-SZ-E2000001", pname="深圳快刷1", oid=SZ_ORG, opp_oid=BK_ORG, pts=10,
        ),
    ]
    snap_bad_fk, _ = _build_base_club_fixture(
        tmp_path / "batch-e2-bad2",
        batch_id="batch-e2-bad2",
        observed_until="2026-12-22",
        matches=[hist_match, cur_match_1, cur_match_2],
        game_logs=bad_logs_fk,
        envelopes=envelopes,
        sz_players=sz,
        gd_players=gd,
        bk_players=bk,
    )
    with pytest.raises(ValueError, match="SEMANTIC_INVARIANT_GATE_FAILED"):
        refresh_instance_shards(
            snap_bad_fk,
            tmp_path / "out_bad_fk",
            previous_output_dir=out2,
            reject_synthetic_stubs=False,
            build_single_bundle=False,
        )

    # Zero-False-Negative Guard 3: INV-17 METADATA_LINK_ONLY injection into materialized cache MUST fail even with memo
    import shutil
    tampered_out = tmp_path / "out_tampered_inv17"
    shutil.copytree(out2, tampered_out)
    sc_tar = tampered_out / "shards" / "shared_core.tar.gz"
    members: Dict[str, bytes] = {}
    with tarfile.open(sc_tar, "r:gz") as tf:
        for m in tf.getmembers():
            if m.isfile():
                ef = tf.extractfile(m)
                members[m.name] = ef.read() if ef is not None else b""
    mat_doc = json.loads(members[MATERIALIZED_VIEWS_FILENAME].decode("utf-8"))
    mat_doc["game_dossier"]["G-294-CUR-01"]["linked_content"].append(envelopes[0])
    members[MATERIALIZED_VIEWS_FILENAME] = json.dumps(mat_doc, ensure_ascii=False).encode("utf-8")
    with tarfile.open(sc_tar, "w:gz") as tf:
        import io as _io
        for name, blob in sorted(members.items()):
            ti = tarfile.TarInfo(name=name)
            ti.size = len(blob)
            tf.addfile(ti, _io.BytesIO(blob))
    man_p = tampered_out / "shards" / "shard_manifest.json"
    man_doc = json.loads(man_p.read_text(encoding="utf-8"))
    man_doc["shared_core"]["sha256"] = hashlib.sha256(sc_tar.read_bytes()).hexdigest()
    man_p.write_text(json.dumps(man_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    inv_tamper = run_semantic_invariants(tampered_out, fail_closed=False, prior_dir=out1)
    assert inv_tamper["passed"] is False
    assert int(inv_tamper["invariants"]["INV-17"]["violations"]) > 0

    # Zero-False-Negative Guard 4: Symlink traversal on previous_output_dir/public_site/persons MUST be rejected
    reuse_mod = importlib.import_module("cba_kb.refresh_stages.incremental_card_html_reuse")
    collect_fn = getattr(reuse_mod, "collect_reusable_person_html_with_stamp_refresh")
    sym_prev = tmp_path / "sym_prev"
    shutil.copytree(out1, sym_prev)
    shutil.rmtree(sym_prev / "public_site" / "persons")
    (sym_prev / "public_site" / "persons").symlink_to(out1 / "public_site" / "persons")
    res_sym = collect_fn(
        {"PERS-GD-E2000001": "dummy"},
        {"PERS-GD-E2000001": "dummy"},
        sym_prev,
        observed_until="2026-12-22",
        staging_dir=tmp_path / "sym_staging",
    )
    assert res_sym == {}, "Symlinked previous_output_dir/public_site/persons must never be reused"


# ---------------------------------------------------------------------------
# ENG-294-E3: stats_revision_sha256 & STAT_CORRECTION cross-gen detection
# ---------------------------------------------------------------------------

def test_req294_e3_stats_revision_sha256_and_stat_correction_lineage(tmp_path: Path) -> None:
    sz = [_mk_player(f"PERS-SZ-E300000{i}", f"深圳三代{i}", SZ_ORG, "深圳马可波罗") for i in range(1, 6)]
    gd = [_mk_player(f"PERS-GD-E300000{i}", f"广东三代{i}", GD_ORG, "广东东阳光") for i in range(1, 6)]
    bk = [_mk_player(f"PERS-BK-E300000{i}", f"北控三代{i}", BK_ORG, "北京控股") for i in range(1, 6)]

    game_a = {
        "game_id": "G-294-E3-A",
        "season": SEASON_2627,
        "match_type": "REGULAR",
        "game_date": "2026-12-23",
        "status": "FINAL",
        "home_org_id": SZ_ORG,
        "away_org_id": GD_ORG,
        "home_team": "深圳马可波罗",
        "away_team": "广东东阳光",
        "home_score": 100,
        "away_score": 90,
        "quarter_scores": {"home": [25, 25, 25, 25], "away": [22, 23, 22, 23]},
        "visibility": "public_safe",
    }
    game_b_sched = {
        "game_id": "G-294-E3-B",
        "season": SEASON_2627,
        "match_type": "REGULAR",
        "game_date": "2026-12-24",
        "status": "SCHEDULED",
        "home_org_id": BK_ORG,
        "away_org_id": SZ_ORG,
        "home_team": "北京控股",
        "away_team": "深圳马可波罗",
        "home_score": None,
        "away_score": None,
        "visibility": "public_safe",
    }
    logs_a = _mk_5v5_logs(
        gid="G-294-E3-A", gdate="2026-12-23", season=SEASON_2627,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_players=sz, away_players=gd,
        home_pts=[20, 20, 20, 20, 20], away_pts=[18, 18, 18, 18, 18],
    )

    # Pass 1: Game A = FINAL, Game B = SCHEDULED
    snap1, _ = _build_base_club_fixture(
        tmp_path / "batch-e3-0001",
        batch_id="batch-e3-0001",
        observed_until="2026-12-24",
        matches=[game_a, game_b_sched],
        game_logs=logs_a,
        sz_players=sz,
        gd_players=gd,
        bk_players=bk,
    )
    out1 = tmp_path / "out_e3_1"
    rec1 = refresh_instance_shards(snap1, out1, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec1["semantic_invariants_passed"] is True

    from cba_kb.mcp_domains.thick_query_views import compute_daily_slate

    ds1 = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    srv1 = TieredKnowledgeMCPServer(ds1)
    slate1_mat = _call_tool(srv1, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-23"})
    slate1_live = compute_daily_slate(
        ds1, active_on_date="2026-12-23", club=None, season=None, tier="public", bypass_materialized=True
    )
    ga_mat = next(g for g in slate1_mat["games"] if g["game_id"] == "G-294-E3-A")
    ga_live = next(g for g in slate1_live["games"] if g["game_id"] == "G-294-E3-A")
    dos_a_mat = _call_tool(srv1, "get_game_dossier", {"game_id": "G-294-E3-A"})
    dos_a_live = ds1.tool_get_game_dossier({"game_id": "G-294-E3-A", "bypass_materialized": True}, _PUB_AUTH)

    rev_a_1 = ga_mat.get("stats_revision_sha256")
    assert isinstance(rev_a_1, str) and len(rev_a_1) == 64
    assert rev_a_1 == ga_live.get("stats_revision_sha256")
    assert rev_a_1 == dos_a_mat.get("stats_revision_sha256") == dos_a_live.get("stats_revision_sha256")
    assert ga_mat.get("is_stat_correction") is False
    assert dos_a_mat.get("is_stat_correction") is False
    assert dos_a_mat.get("prior_stats_revision_sha256") is None

    slate1_sched = _call_tool(srv1, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-24"})
    gb_sched = next(g for g in slate1_sched["games"] if g["game_id"] == "G-294-E3-B")
    dos_b_sched = _call_tool(srv1, "get_game_dossier", {"game_id": "G-294-E3-B"})
    assert gb_sched.get("stats_revision_sha256") is None
    assert dos_b_sched.get("stats_revision_sha256") is None
    assert gb_sched.get("is_stat_correction") is False

    # Pass 2: Game B transitions SCHEDULED -> FINAL (first FINAL publication -> is_stat_correction MUST be False!)
    game_b_final = {
        "game_id": "G-294-E3-B",
        "season": SEASON_2627,
        "match_type": "REGULAR",
        "game_date": "2026-12-24",
        "status": "FINAL",
        "home_org_id": BK_ORG,
        "away_org_id": SZ_ORG,
        "home_team": "北京控股",
        "away_team": "深圳马可波罗",
        "home_score": 85,
        "away_score": 95,
        "quarter_scores": {"home": [21, 21, 21, 22], "away": [24, 24, 24, 23]},
        "visibility": "public_safe",
    }
    logs_b = _mk_5v5_logs(
        gid="G-294-E3-B", gdate="2026-12-24", season=SEASON_2627,
        home_oid=BK_ORG, away_oid=SZ_ORG, home_players=bk, away_players=sz,
        home_pts=[17, 17, 17, 17, 17], away_pts=[19, 19, 19, 19, 19],
    )
    snap2, _ = _build_base_club_fixture(
        tmp_path / "batch-e3-0002",
        batch_id="batch-e3-0002",
        observed_until="2026-12-24",
        matches=[game_a, game_b_final],
        game_logs=[*logs_a, *logs_b],
        sz_players=sz,
        gd_players=gd,
        bk_players=bk,
    )
    out2 = tmp_path / "out_e3_2"
    rec2 = refresh_instance_shards(snap2, out2, previous_output_dir=out1, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec2["semantic_invariants_passed"] is True

    ds2 = KnowledgeDataset.from_sharded_dir(out2 / "shards")
    srv2 = TieredKnowledgeMCPServer(ds2)
    dos_b_2 = _call_tool(srv2, "get_game_dossier", {"game_id": "G-294-E3-B"})
    rev_b_2 = dos_b_2.get("stats_revision_sha256")
    assert isinstance(rev_b_2, str) and len(rev_b_2) == 64
    assert dos_b_2.get("is_stat_correction") is False, "SCHEDULED -> FINAL must NOT be flagged as STAT_CORRECTION"

    # Pass 3: Official postgame STAT_CORRECTION on already-FINAL games:
    # - Game A: +1 rebound on 1 player (final score unchanged!)
    # - Game B: +2 points on 1 player and home_score 85 -> 87
    logs_a_corr = _mk_5v5_logs(
        gid="G-294-E3-A", gdate="2026-12-23", season=SEASON_2627,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_players=sz, away_players=gd,
        home_pts=[20, 20, 20, 20, 20], away_pts=[18, 18, 18, 18, 18],
        home_reb_override=[5, 5, 6, 7, 8],  # first player rebounds 4 -> 5
    )
    game_b_corr = {
        **game_b_final,
        "home_score": 87,
        "quarter_scores": {"home": [21, 21, 21, 24], "away": [24, 24, 24, 23]},
    }
    logs_b_corr = _mk_5v5_logs(
        gid="G-294-E3-B", gdate="2026-12-24", season=SEASON_2627,
        home_oid=BK_ORG, away_oid=SZ_ORG, home_players=bk, away_players=sz,
        home_pts=[19, 17, 17, 17, 17], away_pts=[19, 19, 19, 19, 19],
    )
    snap3, _ = _build_base_club_fixture(
        tmp_path / "batch-e3-0003",
        batch_id="batch-e3-0003",
        observed_until="2026-12-25",
        matches=[game_a, game_b_corr],
        game_logs=[*logs_a_corr, *logs_b_corr],
        sz_players=sz,
        gd_players=gd,
        bk_players=bk,
    )
    out3 = tmp_path / "out_e3_3"
    rec3 = refresh_instance_shards(snap3, out3, previous_output_dir=out2, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec3["semantic_invariants_passed"] is True

    ds3 = KnowledgeDataset.from_sharded_dir(out3 / "shards")
    srv3 = TieredKnowledgeMCPServer(ds3)

    # Check Game A (rebound-only revision) across materialized & live paths
    slate3_a = _call_tool(srv3, "query_stats_and_games", {"mode": "daily_slate", "active_on_date": "2026-12-23"})
    ga_3 = next(g for g in slate3_a["games"] if g["game_id"] == "G-294-E3-A")
    dos_a_3_mat = _call_tool(srv3, "get_game_dossier", {"game_id": "G-294-E3-A"})
    dos_a_3_live = ds3.tool_get_game_dossier({"game_id": "G-294-E3-A", "bypass_materialized": True}, _PUB_AUTH)
    rev_a_3 = dos_a_3_mat.get("stats_revision_sha256")
    assert isinstance(rev_a_3, str) and len(rev_a_3) == 64 and rev_a_3 != rev_a_1
    assert ga_3.get("stats_revision_sha256") == rev_a_3 == dos_a_3_live.get("stats_revision_sha256")
    assert ga_3.get("is_stat_correction") is True
    assert dos_a_3_mat.get("is_stat_correction") is True and dos_a_3_live.get("is_stat_correction") is True
    assert ga_3.get("prior_stats_revision_sha256") == rev_a_1
    assert dos_a_3_mat.get("prior_stats_revision_sha256") == rev_a_1

    # Check Game B (score revision)
    dos_b_3 = _call_tool(srv3, "get_game_dossier", {"game_id": "G-294-E3-B"})
    rev_b_3 = dos_b_3.get("stats_revision_sha256")
    assert isinstance(rev_b_3, str) and len(rev_b_3) == 64 and rev_b_3 != rev_b_2
    assert dos_b_3.get("is_stat_correction") is True
    assert dos_b_3.get("prior_stats_revision_sha256") == rev_b_2

    # Check list_changes exposes STAT_CORRECTION in corrections and historical_backfills_and_corrections
    changes = _call_tool(srv3, "list_changes", {})
    corrections = changes.get("corrections") or []
    corr_by_gid = {c.get("game_id"): c for c in corrections if isinstance(c, Mapping)}
    assert "G-294-E3-A" in corr_by_gid and "G-294-E3-B" in corr_by_gid, f"Missing STAT_CORRECTION events: {changes}"
    for gid_c, old_sha, new_sha in (("G-294-E3-A", rev_a_1, rev_a_3), ("G-294-E3-B", rev_b_2, rev_b_3)):
        item = corr_by_gid[gid_c]
        assert item.get("change_kind") == "STAT_CORRECTION"
        assert item.get("correction_subtype") == "OFFICIAL_BOXSCORE_REVISION"
        assert item.get("is_stat_correction") is True
        assert item.get("prior_stats_revision_sha256") == old_sha
        assert item.get("stats_revision_sha256") == new_sha
        assert str(item.get("summary_zh") or "").strip()
