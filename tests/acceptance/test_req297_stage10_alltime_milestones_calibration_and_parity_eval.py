"""Acceptance tests for REQ-297 (ENG v2.9.7 · Phase 3 Stage 10.0).

Covers:
- ENG-297-E0: Version >= 2.9.7, exact file line ceilings, T2 naming rules, 15-tool lock,
              Wire Contract v3.6.0 (3,071B) freeze, and v2.9.4 impl-version prefix locks.
- ENG-297-E1: career_scope="ALL" (REGULAR + PLAYOFFS) in aggregate_career_totals_dedup
              with default REGULAR backward compatibility, synthetic "总和" row filtering,
              active-season game_logs priority + finished prior-season (2025-2026) season_totals fallback.
- ENG-297-E2: Retired legends (PERS-HIST-*) admitted into 7-metric franchise & all-time
              league Top-30 chase (unblocking unmerged_max), genuine homonym conflict blocking,
              100002945 Yikang isolation, TIE_RISE_TO vs BREAK_TIE_SOLE semantics,
              1995-2005 early-era coverage_scope_note_zh, and dossier/compare_entities exposure.
- ENG-297-E3: Read-only dual-track career_calibration_ledger.jsonl overlay
              (official_display_total + boxscore_audited_total + AFU sync), short-circuit
              fingerprint invalidation, zero raw boxscore mutation / INV-01..18 == 0,
              and 167-milestone golden parity eval suite + CLI run-milestone-parity-eval.
"""
from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import time
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import cba_kb
from cba_kb.mcp_tools import KnowledgeDataset as FacadeKnowledgeDataset
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.definitions import TIERED_TOOL_DEFINITIONS
from cba_kb.mcp_domains.four_factors_and_historical_context import (
    aggregate_career_totals_dedup,
    compute_historical_context_signals,
)
from cba_kb.mcp_domains.franchise_h2h_and_records import (
    compare_entities,
    compute_franchise_leaderboard_chase,
)
from cba_kb.mcp_domains.upstream_health import parse_pep440_version_tuple
from cba_kb.refresh_stages.historical_mount_bridge import (
    HISTORY_DB_FILENAME,
    HISTORY_MANIFEST_FILENAME,
    build_historical_archive_projection,
)
from cba_kb.refresh_stages.incremental_invariant_memo import INVARIANT_MEMO_IMPL_VERSION
from cba_kb.refresh_stages.materialized_views import MATERIALIZED_VIEWS_IMPL_VERSION
from cba_kb.refresh_stages.same_batch_short_circuit import check_unchanged_batch_short_circuit
from cba_kb.semantic_invariants import run_semantic_invariants

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"
CONTRACT_V36_PATH = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_6.json"
CONTRACT_V36_SHA256 = "7a9c92de2a8b8447268e3e85656bfe1e3cf540a65c9545355cd9f17774d20401"
_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

GD_ORG = "ORG-CBA-GUANGDONG"
SZ_ORG = "ORG-CBA-SHENZHEN"
XJ_ORG = "ORG-CBA-XINJIANG"
YIKANG_ORG = "ORG-CBA-HIST-SHENZHEN-YIKANG"

_PUB_AUTH = AuthContext(
    effective_tier="public",
    client_kind="test-client",
    principal_masked="test:public",
    authenticated=True,
)


def _require_module(dotted: str) -> Any:
    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as exc:
        raise AssertionError(f"Required Stage 10 module missing: {dotted} ({exc})") from exc


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")
    path.write_text(text, encoding="utf-8")


def _build_synthetic_history_db(
    runtime_dir: Path,
    *,
    tag: str = "hist-297",
    matches: Sequence[Mapping[str, Any]] = (),
    season_stats: Sequence[Mapping[str, Any]] = (),
    boxscore_rollup: Sequence[Mapping[str, Any]] = (),
    person_links: Sequence[Mapping[str, Any]] = (),
    cutoff_season: str = "2024-2025",
) -> Tuple[Path, Path, str]:
    hist_root = runtime_dir / "approved_history" / tag
    hist_root.mkdir(parents=True, exist_ok=True)
    db_path = hist_root / HISTORY_DB_FILENAME
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute(
            """
            CREATE TABLE historical_matches (
                game_id TEXT PRIMARY KEY,
                season TEXT,
                match_type TEXT,
                date TEXT,
                home_team_id TEXT,
                away_team_id TEXT,
                home_org_id TEXT,
                away_org_id TEXT,
                home_team_name TEXT,
                away_team_name TEXT,
                home_score INTEGER,
                away_score INTEGER,
                boxscore_quality TEXT DEFAULT 'CONSERVED',
                exclude_from_score_extremes INTEGER DEFAULT 0
            )
            """
        )
        for m in matches:
            conn.execute(
                """
                INSERT INTO historical_matches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    m["game_id"], m.get("season", "2020-2021"), m.get("match_type", "REGULAR"),
                    m.get("date", "2020-12-01"), m.get("home_team_id", "29124"), m.get("away_team_id", "29131"),
                    m.get("home_org_id", GD_ORG), m.get("away_org_id", SZ_ORG),
                    m.get("home_team_name", "广东宏远"), m.get("away_team_name", "深圳马可波罗"),
                    int(m.get("home_score", 100)), int(m.get("away_score", 95)),
                    m.get("boxscore_quality", "CONSERVED"), int(m.get("exclude_from_score_extremes", 0)),
                ),
            )
        conn.execute(
            """
            CREATE TABLE curated_person_links (
                provider_player_id TEXT,
                historical_name TEXT,
                person_uid TEXT,
                link_status TEXT,
                is_revoked INTEGER DEFAULT 0
            )
            """
        )
        for lk in person_links:
            conn.execute(
                "INSERT INTO curated_person_links VALUES (?,?,?,?,?)",
                (
                    lk["provider_player_id"], lk.get("historical_name", ""),
                    lk.get("person_uid", ""), lk.get("link_status", "UNMERGED_ISOLATED"),
                    int(lk.get("is_revoked", 0)),
                ),
            )
        conn.execute(
            """
            CREATE TABLE historical_player_season_stats (
                provider_player_id TEXT,
                player_name TEXT,
                season TEXT,
                match_type TEXT,
                team_id TEXT,
                organization_id TEXT,
                team_name TEXT,
                points_total INTEGER,
                rebounds_total INTEGER,
                assists_total INTEGER,
                three_point_made_total INTEGER,
                steals_total INTEGER,
                blocks_total INTEGER,
                games_played INTEGER
            )
            """
        )
        for s in season_stats:
            conn.execute(
                "INSERT INTO historical_player_season_stats VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    s["provider_player_id"], s.get("player_name", ""), s.get("season", "2020-2021"),
                    s.get("match_type", "REGULAR"), s.get("team_id", ""), s.get("organization_id", ""),
                    s.get("team_name", ""), int(s.get("points_total", 0)), int(s.get("rebounds_total", 0)),
                    int(s.get("assists_total", 0)), int(s.get("three_point_made_total", 0)),
                    int(s.get("steals_total", 0)), int(s.get("blocks_total", 0)), int(s.get("games_played", 0)),
                ),
            )
        if boxscore_rollup:
            conn.execute(
                """
                CREATE TABLE historical_player_boxscore_rollup (
                    provider_player_id TEXT,
                    player_name TEXT,
                    season TEXT,
                    match_type TEXT,
                    team_id TEXT,
                    organization_id TEXT,
                    team_name TEXT,
                    points_total INTEGER,
                    rebounds_total INTEGER,
                    assists_total INTEGER,
                    three_point_made_total INTEGER,
                    steals_total INTEGER,
                    blocks_total INTEGER,
                    games_played INTEGER
                )
                """
            )
            for b in boxscore_rollup:
                conn.execute(
                    "INSERT INTO historical_player_boxscore_rollup VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        b["provider_player_id"], b.get("player_name", ""), b.get("season", "2020-2021"),
                        b.get("match_type", "REGULAR"), b.get("team_id", ""), b.get("organization_id", ""),
                        b.get("team_name", ""), int(b.get("points_total", 0)), int(b.get("rebounds_total", 0)),
                        int(b.get("assists_total", 0)), int(b.get("three_point_made_total", 0)),
                        int(b.get("steals_total", 0)), int(b.get("blocks_total", 0)), int(b.get("games_played", 0)),
                    ),
                )
        conn.commit()
    finally:
        conn.close()

    db_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    cov_entry = {
        "from_season": "1995-1996",
        "to_season": cutoff_season,
        "complete_for_franchise_since": "1995-1996",
        "is_complete": True,
        "partial": False,
    }
    man = {
        "schema": "cba-kb.history-manifest.v1",
        "cutoff_season": cutoff_season,
        "sqlite_sha256": db_sha,
        "quality_counts": {"CONSERVED": len(matches)},
        "metric_coverage_bounds": {
            m: dict(cov_entry)
            for m in ("points", "rebounds", "assists", "three_point_made", "steals", "blocks", "games_played")
        },
    }
    man_path = hist_root / HISTORY_MANIFEST_FILENAME
    _write_json(man_path, man)
    man_sha = hashlib.sha256(man_path.read_bytes()).hexdigest()
    cur_link = runtime_dir / "approved_history" / "current"
    if cur_link.is_symlink() or cur_link.exists():
        cur_link.unlink()
    cur_link.symlink_to(hist_root.name)
    return cur_link, db_path, man_sha


def _mk_5v5_logs(
    *,
    gid: str,
    gdate: str,
    season: str,
    match_type: str = "REGULAR",
    home_oid: str,
    away_oid: str,
    home_players: Sequence[Tuple[str, str]],
    away_players: Sequence[Tuple[str, str]],
    home_pts: Sequence[int],
    away_pts: Sequence[int],
    home_ast: Optional[Sequence[int]] = None,
    away_ast: Optional[Sequence[int]] = None,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    h_ast = home_ast or [2, 2, 2, 2, 2]
    a_ast = away_ast or [2, 2, 2, 2, 2]
    for (uid, nm), pts, ast in zip(home_players, home_pts, h_ast):
        rows.append({
            "game_id": gid, "game_date": gdate, "season": season, "match_type": match_type,
            "organization_id": home_oid, "person_uid": uid, "player_name": nm,
            "minutes_played": 30.0, "points": pts, "rebounds": 4, "assists": ast,
            "three_point_made": 2, "steals": 1, "blocks": 1,
            "field_goals_made": max(1, pts // 2), "field_goals_attempted": max(2, pts),
            "free_throws_attempted": 2, "offensive_rebounds": 1, "defensive_rebounds": 3, "turnovers": 1,
            "visibility": "public_safe",
        })
    for (uid, nm), pts, ast in zip(away_players, away_pts, a_ast):
        rows.append({
            "game_id": gid, "game_date": gdate, "season": season, "match_type": match_type,
            "organization_id": away_oid, "person_uid": uid, "player_name": nm,
            "minutes_played": 30.0, "points": pts, "rebounds": 4, "assists": ast,
            "three_point_made": 1, "steals": 1, "blocks": 0,
            "field_goals_made": max(1, pts // 2), "field_goals_attempted": max(2, pts),
            "free_throws_attempted": 2, "offensive_rebounds": 1, "defensive_rebounds": 3, "turnovers": 1,
            "visibility": "public_safe",
        })
    return rows


def _build_hot_snapshot(
    snap_dir: Path,
    *,
    batch_id: str,
    observed_until: str,
    matches: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    season_stats: Sequence[Mapping[str, Any]],
    persons: Sequence[Mapping[str, Any]],
    calibration_rows: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Path:
    snap_dir.mkdir(parents=True, exist_ok=True)
    orgs = [
        {"organization_id": "ORG-CBA-LEAGUE", "canonical_name": "CBA联赛", "org_type": "LEAGUE", "aliases": ["CBA"]},
        {"organization_id": GD_ORG, "canonical_name": "广东宏远", "org_type": "CLUB", "aliases": ["广东", "广东东阳光"]},
        {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "org_type": "CLUB", "aliases": ["深圳", "深圳马可波罗", "东莞新世纪"]},
        {"organization_id": XJ_ORG, "canonical_name": "新疆广汇", "org_type": "CLUB", "aliases": ["新疆", "新疆伊力特"]},
    ]
    roster = [
        {
            "record_id": f"r-{pr['person_uid']}-2026-2027",
            "person_uid": pr["person_uid"],
            "player_name": pr["canonical_name"],
            "organization_id": pr["primary_organization_id"],
            "club": pr["current_club"],
            "season": "2026-2027",
            "status": "ACTIVE",
            "visibility": "public_safe",
        }
        for pr in persons
    ]
    _write_json(snap_dir / "organization_profiles.json", {"schema": "cba-kb.organization-profiles.v1", "organizations": orgs})
    _write_json(snap_dir / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": list(persons)})
    _write_jsonl(snap_dir / "club_season_roster_ledger.jsonl", roster)
    _write_jsonl(snap_dir / "match_results.jsonl", matches)
    _write_jsonl(snap_dir / "game_logs" / "game_logs.jsonl", game_logs)
    _write_jsonl(snap_dir / "season_stats.jsonl", season_stats)
    _write_json(
        snap_dir / "operational_checkpoint.json",
        {"target_season": "2026-2027", "observed_until": observed_until, "data_as_of_date": observed_until, "release_id": f"v{cba_kb.__version__}"},
    )
    _write_json(snap_dir / "coverage_ledger.json", {"observed_until": observed_until})
    if calibration_rows is not None:
        _write_jsonl(snap_dir / "data" / "career_calibration_ledger.jsonl", calibration_rows)

    files_sha: Dict[str, str] = {}
    for p in sorted(snap_dir.rglob("*")):
        if p.is_file() and p.name != "manifest.json":
            rel = p.relative_to(snap_dir).as_posix()
            files_sha[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    _write_json(
        snap_dir / "manifest.json",
        {"contract_version": "0.2.0", "batch_id": batch_id, "observed_until": observed_until, "files_sha256": files_sha},
    )
    return snap_dir


# ---------------------------------------------------------------------------
# ENG-297-E0: Version, Line Ceilings, T2 Naming, 15-Tool & Contract Locks
# ---------------------------------------------------------------------------

def test_req297_e0_version_line_caps_t2_naming_and_permanent_locks() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = str(pyproject["project"]["version"])
    pkg_ver = str(cba_kb.__version__)
    assert proj_ver == pkg_ver, f"Version drift: pyproject={proj_ver!r} != __init__={pkg_ver!r}"
    pkg_tuple = parse_pep440_version_tuple(pkg_ver)
    assert pkg_tuple is not None and pkg_tuple >= (2, 9, 7, 0), (
        f"Expected cba_kb.__version__ >= 2.9.7, got {pkg_ver!r}"
    )

    assert list(pyproject["project"].get("dependencies") or []) == [], "Runtime dependencies must remain []"
    assert len(TIERED_TOOL_DEFINITIONS) == 15, f"15-tool lock violated: {len(TIERED_TOOL_DEFINITIONS)}"
    assert FacadeKnowledgeDataset is KnowledgeDataset, "KnowledgeDataset identity lock violated"
    assert INVARIANT_MEMO_IMPL_VERSION.startswith("v2.9.4"), (
        f"INVARIANT_MEMO_IMPL_VERSION lock violated: {INVARIANT_MEMO_IMPL_VERSION!r}"
    )
    assert MATERIALIZED_VIEWS_IMPL_VERSION.startswith("v2.9.4"), (
        f"MATERIALIZED_VIEWS_IMPL_VERSION lock violated: {MATERIALIZED_VIEWS_IMPL_VERSION!r}"
    )

    raw_v36 = CONTRACT_V36_PATH.read_bytes()
    assert len(raw_v36) == 3071, f"Wire Contract v3.6.0 byte length changed: {len(raw_v36)}"
    assert hashlib.sha256(raw_v36).hexdigest() == CONTRACT_V36_SHA256

    bridge_mod = _require_module("cba_kb.refresh_stages.milestone_calibration_bridge")
    rank_mod = _require_module("cba_kb.mcp_domains.alltime_rank_and_calibration")
    for fn_name in (
        "load_career_calibration_ledger",
        "probe_career_calibration_ledger",
        "build_career_calibration_index",
        "project_historical_player_totals_v2",
    ):
        assert callable(getattr(bridge_mod, fn_name, None)), f"milestone_calibration_bridge missing {fn_name}"
    for fn_name in (
        "compute_alltime_league_leaderboard_chase",
        "compute_franchise_leaderboard_chase_v2",
        "evaluate_milestone_parity_suite",
    ):
        assert callable(getattr(rank_mod, fn_name, None)), f"alltime_rank_and_calibration missing {fn_name}"

    exact_caps = {
        SRC_PKG / "refresh_stages" / "milestone_calibration_bridge.py": 480,
        SRC_PKG / "mcp_domains" / "alltime_rank_and_calibration.py": 680,
        SRC_PKG / "mcp_domains" / "franchise_h2h_and_records.py": 480,
        SRC_PKG / "refresh_stages" / "historical_mount_bridge.py": 400,
        SRC_PKG / "refresh_stages" / "cbanet_multi_mount.py": 420,
        SRC_PKG / "mcp_domains" / "multi_competition_and_pulse.py": 550,
        SRC_PKG / "refresh_stages" / "site_and_lineage.py": 1050,
        SRC_PKG / "refresh_stages" / "pipeline.py": 1050,
        SRC_PKG / "instance_refresh.py": 250,
        SRC_PKG / "mcp_tools.py": 250,
    }
    for fpath, cap in exact_caps.items():
        assert fpath.is_file(), f"Missing module file: {fpath}"
        n_lines = len(fpath.read_text(encoding="utf-8").splitlines())
        assert n_lines <= cap, f"{fpath.name} exceeds {cap}L cap: {n_lines}L"

    for rs_file in sorted((SRC_PKG / "refresh_stages").glob("*.py")):
        n_lines = len(rs_file.read_text(encoding="utf-8").splitlines())
        assert n_lines <= 1500, f"refresh_stages/{rs_file.name} exceeds 1500L: {n_lines}L"
        low = rs_file.name.lower()
        assert not low.startswith("drive"), f"T2 naming violation in refresh_stages: {rs_file.name}"
        for bad in _T2_FORBIDDEN_SUBSTRINGS:
            assert bad not in low, f"T2 naming violation ({bad}) in refresh_stages: {rs_file.name}"

    for md_file in sorted((SRC_PKG / "mcp_domains").glob("*.py")):
        n_lines = len(md_file.read_text(encoding="utf-8").splitlines())
        assert n_lines <= 950, f"mcp_domains/{md_file.name} exceeds 950L: {n_lines}L"
        low = md_file.name.lower()
        assert not low.startswith("drive"), f"T2 naming violation in mcp_domains: {md_file.name}"
        for bad in _T2_FORBIDDEN_SUBSTRINGS:
            assert bad not in low, f"T2 naming violation ({bad}) in mcp_domains: {md_file.name}"


# ---------------------------------------------------------------------------
# ENG-297-E1: career_scope="ALL", "总和" Row Filter & 2025-2026 Smart Fallback
# ---------------------------------------------------------------------------

def test_req297_e1_career_scope_all_sum_row_filter_and_prior_hot_season_fallback(tmp_path: Path) -> None:
    sig_params = inspect.signature(aggregate_career_totals_dedup).parameters
    assert "career_scope" in sig_params, "ENG-297-E1 requires career_scope parameter on aggregate_career_totals_dedup"

    # 1. aggregate_career_totals_dedup: default REGULAR preserved vs career_scope="ALL" + "总和" filtering
    season_stats = [
        # 2023-2024 REGULAR traded mid-season: 2 concrete team rows + 1 synthetic "总和" row (must NOT double!)
        {
            "person_uid": "PERS-LI-YZ-001", "season": "2023-2024", "match_type": "REGULAR",
            "organization_id": "ORG-CBA-GUANGZHOU", "team_name": "广州龙狮",
            "season_totals": {"points": 1200, "rebounds": 400, "assists": 100, "three_point_made": 10},
        },
        {
            "person_uid": "PERS-LI-YZ-001", "season": "2023-2024", "match_type": "REGULAR",
            "organization_id": XJ_ORG, "team_name": "新疆广汇",
            "season_totals": {"points": 800, "rebounds": 300, "assists": 80, "three_point_made": 5},
        },
        {
            "person_uid": "PERS-LI-YZ-001", "season": "2023-2024", "match_type": "REGULAR",
            "organization_id": "", "team_name": "总和",
            "season_totals": {"points": 2000, "rebounds": 700, "assists": 180, "three_point_made": 15},
        },
        # 2023-2024 PLAYOFFS: 500 pts
        {
            "person_uid": "PERS-LI-YZ-001", "season": "2023-2024", "match_type": "PLAYOFFS",
            "organization_id": XJ_ORG, "team_name": "新疆广汇",
            "season_totals": {"points": 500, "rebounds": 150, "assists": 40, "three_point_made": 5},
        },
        # 2024-2025 REGULAR: isolated single "总和" row with no concrete team rows -> preserved!
        {
            "person_uid": "PERS-LI-YZ-001", "season": "2024-2025", "match_type": "REGULAR",
            "organization_id": "", "team_name": "总和", "is_synthetic_season_sum": True,
            "season_totals": {"points": 2480, "rebounds": 600, "assists": 200, "three_point_made": 30},
        },
    ]
    game_logs = [
        {
            "person_uid": "PERS-LI-YZ-001", "season": "2026-2027", "match_type": "REGULAR",
            "organization_id": XJ_ORG, "game_id": "G-20261220", "game_date": "2026-12-20",
            "points": 15, "rebounds": 5, "assists": 2, "three_point_made": 0, "visibility": "public_safe",
        },
        {
            "person_uid": "PERS-LI-YZ-001", "season": "2026-2027", "match_type": "REGULAR",
            "organization_id": XJ_ORG, "game_id": "G-20261225", "game_date": "2026-12-25",
            "points": 12, "rebounds": 6, "assists": 1, "three_point_made": 0, "visibility": "public_safe",
        },
    ]

    # Backward-compatible default (no career_scope arg -> REGULAR only: 2000 + 2480 + 15 = 4495)
    agg_reg = aggregate_career_totals_dedup(
        season_stats, game_logs, person_uid="PERS-LI-YZ-001", target_season="2026-2027",
        cutoff_date="2026-12-25", cutoff_game_id="G-20261225",
    )
    assert agg_reg["career_totals_complete"] is True
    assert agg_reg["before_totals"]["points"] == 4495, f"Default REGULAR failed or doubled 总和: {agg_reg}"
    assert agg_reg["after_totals"]["points"] == 4507

    # career_scope="ALL" merges REGULAR + PLAYOFFS (4495 + 500 = 4995 -> after = 5007 crosses 5000!)
    agg_all = aggregate_career_totals_dedup(
        season_stats, game_logs, person_uid="PERS-LI-YZ-001", target_season="2026-2027",
        cutoff_date="2026-12-25", cutoff_game_id="G-20261225", career_scope="ALL",
    )
    assert agg_all["career_totals_complete"] is True
    assert agg_all["before_totals"]["points"] == 4995, f"career_scope=ALL failed: {agg_all}"
    assert agg_all["after_totals"]["points"] == 5007

    # 2. compute_historical_context_signals defaults to career_scope="ALL" and emits details["career_scope"] == "ALL"
    match_final = {
        "game_id": "G-20261225", "game_date": "2026-12-25", "season": "2026-2027",
        "match_type": "REGULAR", "status": "FINAL", "home_org_id": XJ_ORG, "away_org_id": GD_ORG,
        "home_score": 100, "away_score": 95, "visibility": "public_safe",
    }
    sigs = compute_historical_context_signals(
        None, match_final, target_date="2026-12-25", target_game_id="G-20261225", season="2026-2027",
        visible_matches=[match_final], visible_logs=game_logs, visible_season_stats=season_stats, tier="public",
    )
    reached = [s for s in sigs if s.get("code") == "CAREER_MILESTONE_REACHED"]
    assert len(reached) == 1, f"Expected 5000-pt milestone under career_scope=ALL, got {sigs}"
    assert reached[0]["details"].get("career_scope") == "ALL"
    assert reached[0]["details"]["before_total"] == 4995
    assert reached[0]["details"]["after_total"] == 5007

    # 3. Finished prior hot season (2025-2026) partial game_logs (2/42 games) falls back to season_totals (42 games)
    #    even when cutoff_date="2026-12-28" is passed for active 2026-2027 season!
    cur_hist, _, _ = _build_synthetic_history_db(
        tmp_path / "inst_e1" / "runtime",
        tag="hist-e1",
        season_stats=[
            {
                "provider_player_id": "1001", "player_name": "徐杰", "season": "2023-2024",
                "match_type": "REGULAR", "team_id": "29124", "organization_id": GD_ORG, "team_name": "广东宏远",
                "points_total": 3000, "rebounds_total": 800, "assists_total": 1100,
                "three_point_made_total": 400, "steals_total": 250, "blocks_total": 20, "games_played": 250,
            },
        ],
        person_links=[
            {"provider_player_id": "1001", "historical_name": "徐杰", "person_uid": "PERS-XU-JIE-001", "link_status": "LINK_APPROVED_AUTO", "is_revoked": 0},
        ],
    )
    class _DummyDS:
        materialized_analytics = None
        _history_snapshot_dir = cur_hist
        organizations = [{"organization_id": GD_ORG, "canonical_name": "广东宏远"}]
        persons = [{"person_uid": "PERS-XU-JIE-001", "canonical_name": "徐杰", "primary_organization_id": GD_ORG, "current_club": "广东宏远"}]
        match_results = [
            {"game_id": "G-2627-1", "game_date": "2026-12-20", "season": "2026-2027", "status": "FINAL", "home_org_id": GD_ORG, "away_org_id": SZ_ORG},
            {"game_id": "G-2627-2", "game_date": "2026-12-28", "season": "2026-2027", "status": "SCHEDULED", "home_org_id": GD_ORG, "away_org_id": SZ_ORG},
        ]
        # 2025-2026 only has 2 game logs (10 ast), whereas season_totals has 42 games (300 ast)!
        game_logs = [
            {"person_uid": "PERS-XU-JIE-001", "organization_id": GD_ORG, "season": "2025-2026", "match_type": "REGULAR", "game_id": "G-2526-1", "game_date": "2025-11-01", "points": 10, "rebounds": 2, "assists": 5, "three_point_made": 1, "steals": 1, "blocks": 0, "minutes_played": 30, "visibility": "public_safe"},
            {"person_uid": "PERS-XU-JIE-001", "organization_id": GD_ORG, "season": "2025-2026", "match_type": "REGULAR", "game_id": "G-2526-2", "game_date": "2025-11-03", "points": 12, "rebounds": 3, "assists": 5, "three_point_made": 2, "steals": 1, "blocks": 0, "minutes_played": 30, "visibility": "public_safe"},
            # Active season 2026-2027: 1 prior game (8 ast) + 1 future game after cutoff (99 ast, must NOT count!)
            {"person_uid": "PERS-XU-JIE-001", "organization_id": GD_ORG, "season": "2026-2027", "match_type": "REGULAR", "game_id": "G-2627-1", "game_date": "2026-12-20", "points": 18, "rebounds": 4, "assists": 8, "three_point_made": 3, "steals": 2, "blocks": 0, "minutes_played": 32, "visibility": "public_safe"},
            {"person_uid": "PERS-XU-JIE-001", "organization_id": GD_ORG, "season": "2026-2027", "match_type": "REGULAR", "game_id": "G-2627-3", "game_date": "2026-12-30", "points": 99, "rebounds": 99, "assists": 99, "three_point_made": 9, "steals": 9, "blocks": 9, "minutes_played": 35, "visibility": "public_safe"},
        ]
        season_stats = [
            {"person_uid": "PERS-XU-JIE-001", "organization_id": GD_ORG, "team_name": "广东宏远", "season": "2025-2026", "match_type": "REGULAR", "season_totals": {"points": 600, "rebounds": 150, "assists": 300, "three_point_made": 90, "steals": 60, "blocks": 5, "games_played": 42}, "visibility": "public_safe"},
            # Active season stale season_totals (must be ignored in favor of 2026-2027 game_logs!)
            {"person_uid": "PERS-XU-JIE-001", "organization_id": GD_ORG, "team_name": "广东宏远", "season": "2026-2027", "match_type": "REGULAR", "season_totals": {"points": 9999, "rebounds": 9999, "assists": 9999, "three_point_made": 999, "steals": 999, "blocks": 999, "games_played": 99}, "visibility": "public_safe"},
        ]

    chase = compute_franchise_leaderboard_chase(
        _DummyDS(), GD_ORG, active_person_uids=["PERS-XU-JIE-001"],
        cutoff_date="2026-12-28", target_game_id="G-2627-2", target_status="SCHEDULED",
    )
    ast_row = next(r for r in chase if r["metric"] == "assists")
    # Cold 1100 + finished 2025-2026 season_totals 300 + active 2026-2027 prior game_logs 8 = 1408!
    assert ast_row["current_total"] == 1408, f"Expected 1408 (2025-26 season_totals fallback), got {ast_row}"

    # P1-02 regression: strict < cutoff_date even WITHOUT target_game_id (same-day 12/28 game must NOT count!)
    _DummyDS.game_logs.append(
        {"person_uid": "PERS-XU-JIE-001", "organization_id": GD_ORG, "season": "2026-2027", "match_type": "REGULAR", "game_id": "G-2627-2", "game_date": "2026-12-28", "points": 20, "rebounds": 5, "assists": 12, "three_point_made": 2, "steals": 1, "blocks": 0, "minutes_played": 30, "visibility": "public_safe"}
    )
    chase_date_only = compute_franchise_leaderboard_chase(_DummyDS(), GD_ORG, active_person_uids=["PERS-XU-JIE-001"], cutoff_date="2026-12-28")
    ast_date_only = next(r for r in chase_date_only if r["metric"] == "assists")
    assert ast_date_only["current_total"] == 1408, f"P1-02 regression: same-day cutoff_date must be excluded: {ast_date_only}"

    # P1-02 regression: active season without game_logs must NEVER backfill stale active-season season_totals!
    class _NoActiveLogsDS(_DummyDS):
        game_logs = [g for g in _DummyDS.game_logs if g["season"] != "2026-2027"]
    chase_no_act = compute_franchise_leaderboard_chase(_NoActiveLogsDS(), GD_ORG, active_person_uids=["PERS-XU-JIE-001"])
    ast_no_act = next(r for r in chase_no_act if r["metric"] == "assists")
    assert ast_no_act["current_total"] == 1400, f"P1-02 regression: stale active season_totals leaked: {ast_no_act}"


# ---------------------------------------------------------------------------
# ENG-297-E2: Retired Legends in 7-Metric Franchise & All-Time League Chase,
#             TIE_RISE_TO vs BREAK_TIE_SOLE, Yikang Isolation & 1995-2005 Note
# ---------------------------------------------------------------------------

def test_req297_e2_retired_legends_7metrics_alltime_tie_semantics_and_isolation(tmp_path: Path) -> None:
    cur_hist, _, _ = _build_synthetic_history_db(
        tmp_path / "inst_e2" / "runtime",
        tag="hist-e2",
        matches=[
            {"game_id": "H-1", "season": "2002-2003", "date": "2002-12-10", "home_org_id": GD_ORG, "away_org_id": SZ_ORG},
        ],
        # Use historical_player_boxscore_rollup to verify rollup-first 7-metric ingestion!
        boxscore_rollup=[
            # Retired legend Li Qun (NO curated_person_links row -> PERS-HIST-90001, early era 1998-1999!)
            {
                "provider_player_id": "90001", "player_name": "李群", "season": "1998-1999",
                "match_type": "REGULAR", "team_id": "29124", "organization_id": GD_ORG, "team_name": "广东宏远",
                "points_total": 4200, "rebounds_total": 1200, "assists_total": 1508,
                "three_point_made_total": 520, "steals_total": 610, "blocks_total": 35, "games_played": 360,
            },
            # Retired legend Bateer (XJ) tied with Xu Jie on steals=300 to test BREAK_TIE_SOLE!
            {
                "provider_player_id": "90002", "player_name": "巴特尔", "season": "2001-2002",
                "match_type": "REGULAR", "team_id": "29132", "organization_id": XJ_ORG, "team_name": "新疆广汇",
                "points_total": 8260, "rebounds_total": 4978, "assists_total": 1620,
                "three_point_made_total": 80, "steals_total": 300, "blocks_total": 420, "games_played": 480,
            },
            # Active player Xu Jie (LINK_APPROVED_AUTO -> PERS-XU-JIE)
            {
                "provider_player_id": "1001", "player_name": "徐杰", "season": "2023-2024",
                "match_type": "REGULAR", "team_id": "29124", "organization_id": GD_ORG, "team_name": "广东宏远",
                "points_total": 3500, "rebounds_total": 900, "assists_total": 1498,
                "three_point_made_total": 450, "steals_total": 300, "blocks_total": 40, "games_played": 300,
            },
            # Poisoned homonym conflict on GD rebounds (2500 reb > Xu Jie 900 -> MUST still block rebounds!)
            {
                "provider_player_id": "88888", "player_name": "重名冲突甲", "season": "2010-2011",
                "match_type": "REGULAR", "team_id": "29124", "organization_id": GD_ORG, "team_name": "广东宏远",
                "points_total": 200, "rebounds_total": 2500, "assists_total": 50,
                "three_point_made_total": 10, "steals_total": 10, "blocks_total": 10, "games_played": 20,
            },
            # Yikang 100002945 player -> MUST be physically isolated from SZ_ORG and league!
            {
                "provider_player_id": "77777", "player_name": "润讯球员", "season": "2001-2002",
                "match_type": "REGULAR", "team_id": "100002945", "organization_id": YIKANG_ORG, "team_name": "深圳润讯易康",
                "points_total": 99999, "rebounds_total": 99999, "assists_total": 99999,
                "three_point_made_total": 99999, "steals_total": 99999, "blocks_total": 99999, "games_played": 999,
            },
        ],
        person_links=[
            {"provider_player_id": "1001", "historical_name": "徐杰", "person_uid": "PERS-XU-JIE-001", "link_status": "LINK_APPROVED_AUTO", "is_revoked": 0},
            {"provider_player_id": "88888", "historical_name": "重名冲突甲", "person_uid": "PERS-HIST-RAW-88888", "link_status": "UNMERGED_ISOLATED", "is_revoked": 0},
        ],
    )

    proj = build_historical_archive_projection(history_snapshot_dir=cur_hist)
    gd_cold = proj["franchise_cold_totals"].get(GD_ORG)
    assert isinstance(gd_cold, Mapping), f"ENG-297-E2 requires boxscore_rollup projection for {GD_ORG}: {proj['franchise_cold_totals']}"
    # Retired legend Li Qun is NOT in unmerged_summary; only poisoned 88888 is!
    assert gd_cold["unmerged_summary"]["count"] == 1
    assert gd_cold["unmerged_summary"]["max_totals"]["assists"] == 50
    retired_uids = {r["person_uid"] for r in (gd_cold.get("retired_legends") or ())}
    assert "PERS-HIST-90001" in retired_uids, f"Retired legend Li Qun missing: {gd_cold}"
    assert YIKANG_ORG not in proj["franchise_cold_totals"]

    class _DS:
        materialized_analytics = None
        _history_snapshot_dir = cur_hist
        organizations = [
            {"organization_id": GD_ORG, "canonical_name": "广东宏远"},
            {"organization_id": XJ_ORG, "canonical_name": "新疆广汇"},
            {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪"},
        ]
        persons = [{"person_uid": "PERS-XU-JIE-001", "canonical_name": "徐杰", "primary_organization_id": GD_ORG, "current_club": "广东宏远"}]
        match_results: List[Dict[str, Any]] = []
        game_logs: List[Dict[str, Any]] = []
        season_stats: List[Dict[str, Any]] = []

    ds = _DS()
    # 1. Franchise 7-metric chase: Xu Jie (1498 ast) chases retired legend Li Qun (1508 ast) -> TIE_RISE_TO, gap=10, NOT blocked!
    f_chase = compute_franchise_leaderboard_chase(ds, GD_ORG, active_person_uids=["PERS-XU-JIE-001"])
    metrics_seen = {r["metric"] for r in f_chase}
    assert metrics_seen == {"points", "rebounds", "assists", "three_point_made", "steals", "blocks", "games_played"}
    ast_c = next(r for r in f_chase if r["metric"] == "assists")
    assert ast_c["rank_claim_allowed"] is True, f"Retired legend must NOT block rank claim: {ast_c}"
    assert ast_c["target_person_uid"] == "PERS-HIST-90001"
    assert ast_c["target_player_name"] == "李群"
    assert ast_c["gap_to_next"] == 10
    assert ast_c["tie_semantics"] == "TIE_RISE_TO"
    assert ast_c["target_rank"] == 1
    assert "1995-2005" in str(ast_c.get("coverage_scope_note_zh") or "")

    # Genuine poisoned conflict (88888 with 2500 reb > Xu Jie 900) MUST still block rebounds!
    reb_c = next(r for r in f_chase if r["metric"] == "rebounds")
    assert reb_c["rank_claim_allowed"] is False

    # P1-03 regression: blocked rank claim must NOT claim absolute rank in chase_phrase_zh or AFU
    assert "第1位" not in str(reb_c.get("chase_phrase_zh") or "") and "升至第" not in str(reb_c.get("chase_phrase_zh") or "")
    rank_mod = _require_module("cba_kb.mcp_domains.alltime_rank_and_calibration")
    blocked_afus = rank_mod.build_milestone_chase_afus([reb_c], (), game_id="G-BLK")
    assert blocked_afus and "第1位" not in blocked_afus[0]["canonical_phrase_zh"] and "升至第" not in blocked_afus[0]["canonical_phrase_zh"]

    # P1-04 regression: tied at 1508 with leader at 1509 -> +1 ties leader at rank 1 (TIE_RISE_TO, NOT BREAK_TIE_SOLE rank 2)
    tie_plus1 = rank_mod.classify_tie_semantics(
        1508,
        [(1509, "PERS-HIST-99999", "领先名宿", "RETIRED_HISTORICAL_LEGEND", False),
         (1508, "PERS-HIST-90001", "李群", "RETIRED_HISTORICAL_LEGEND", True),
         (1508, "PERS-XU-JIE-001", "徐杰", "LINK_APPROVED_AUTO", False)],
        "PERS-XU-JIE-001",
        unit="助攻",
    )
    assert tie_plus1["tie_semantics"] == "TIE_RISE_TO" and tie_plus1["target_rank"] == 1 and tie_plus1["gap_to_next"] == 1

    # 2. All-time league Top-30 chase: Xu Jie tied with Bateer at 300 steals -> BREAK_TIE_SOLE (gap=1)!
    alltime = rank_mod.compute_alltime_league_leaderboard_chase(ds, person_uids=["PERS-XU-JIE-001"])
    stl_all = next(r for r in alltime if r["metric"] == "steals")
    assert stl_all["tie_semantics"] == "BREAK_TIE_SOLE", f"Expected BREAK_TIE_SOLE for tied steals=300: {stl_all}"
    assert stl_all["gap_to_next"] == 1
    assert stl_all["target_player_name"] == "巴特尔"
    assert "独占" in str(stl_all.get("chase_phrase_zh") or "")
    # Yikang 99999 must NEVER appear in all-time league chase
    assert all(r.get("target_player_name") != "润讯球员" for r in alltime)

    # compare_entities exposes alltime_league_leaderboard_chase as well
    cmp_out = compare_entities(ds, GD_ORG, XJ_ORG)
    assert "alltime_league_leaderboard_chase" in cmp_out


# ---------------------------------------------------------------------------
# ENG-297-E3: Dual-Track Calibration Overlay, Short-Circuit Invalidation,
#             INV-01..18 == 0 & 167-Milestone Golden Parity Eval Suite + CLI
# ---------------------------------------------------------------------------

def test_req297_e3_dual_track_calibration_short_circuit_and_167_golden_eval(tmp_path: Path) -> None:

    inst_root = tmp_path / "inst_e3"
    cur_hist, db_path, _ = _build_synthetic_history_db(
        inst_root / "runtime",
        tag="hist-e3",
        matches=[
            {"game_id": "H-E3-1", "season": "2018-2019", "date": "2018-12-01", "home_org_id": GD_ORG, "away_org_id": SZ_ORG, "home_score": 105, "away_score": 98},
        ],
        boxscore_rollup=[
            {
                "provider_player_id": "90001", "player_name": "李群", "season": "1998-1999",
                "match_type": "REGULAR", "team_id": "29124", "organization_id": GD_ORG, "team_name": "广东宏远",
                "points_total": 4200, "rebounds_total": 1200, "assists_total": 1508,
                "three_point_made_total": 520, "steals_total": 610, "blocks_total": 35, "games_played": 360,
            },
            {
                "provider_player_id": "1001", "player_name": "徐杰", "season": "2023-2024",
                "match_type": "REGULAR", "team_id": "29124", "organization_id": GD_ORG, "team_name": "广东宏远",
                "points_total": 3500, "rebounds_total": 900, "assists_total": 1490,
                "three_point_made_total": 450, "steals_total": 290, "blocks_total": 40, "games_played": 300,
            },
        ],
        person_links=[
            {"provider_player_id": "1001", "historical_name": "徐杰", "person_uid": "PERS-XU-JIE-001", "link_status": "LINK_APPROVED_AUTO", "is_revoked": 0},
        ],
    )

    gd_players = [("PERS-XU-JIE-001", "徐杰"), ("PERS-GD-PLAYER02", "广东乙"), ("PERS-GD-PLAYER03", "广东丙"), ("PERS-GD-PLAYER04", "广东丁"), ("PERS-GD-PLAYER05", "广东戊")]
    sz_players = [("PERS-SZ-PLAYER01", "深圳甲"), ("PERS-SZ-PLAYER02", "深圳乙"), ("PERS-SZ-PLAYER03", "深圳丙"), ("PERS-SZ-PLAYER04", "深圳丁"), ("PERS-SZ-PLAYER05", "深圳戊")]
    persons = [
        {"person_uid": uid, "canonical_name": nm, "primary_organization_id": GD_ORG, "current_club": "广东宏远"}
        for uid, nm in gd_players
    ] + [
        {"person_uid": uid, "canonical_name": nm, "primary_organization_id": SZ_ORG, "current_club": "深圳新世纪"}
        for uid, nm in sz_players
    ]
    matches = [
        {
            "game_id": "2026297001", "season": "2026-2027", "match_type": "REGULAR",
            "game_date": "2026-12-26", "status": "FINAL",
            "home_org_id": GD_ORG, "away_org_id": SZ_ORG,
            "home_team": "广东宏远", "away_team": "深圳马可波罗",
            "home_score": 100, "away_score": 90,
            "quarter_scores": {"home": [25, 25, 25, 25], "away": [22, 23, 22, 23]},
            "visibility": "public_safe",
        },
    ]
    game_logs = _mk_5v5_logs(
        gid="2026297001", gdate="2026-12-26", season="2026-2027",
        home_oid=GD_ORG, away_oid=SZ_ORG,
        home_players=gd_players, away_players=sz_players,
        home_pts=[24, 20, 20, 18, 18], away_pts=[20, 18, 18, 18, 16],
        home_ast=[8, 2, 2, 2, 2], away_ast=[2, 2, 2, 2, 2],
    )
    cal_v1 = [
        {
            "person_uid": "PERS-XU-JIE-001", "provider_player_id": "1001", "player_name": "徐杰",
            "scope": "ALL", "metric": "assists", "delta": 2,
            "status": "CBAMATCH_CONFIRMED", "note_zh": "2020-21赛后官方技术统计复核+2助攻",
        }
    ]
    snap = _build_hot_snapshot(
        inst_root / "runtime" / "approved" / "batch-297e3",
        batch_id="batch-297e3", observed_until="2026-12-27",
        matches=matches, game_logs=game_logs, season_stats=[], persons=persons,
        calibration_rows=cal_v1,
    )
    out1 = tmp_path / "out_e3_1"
    rec1 = refresh_instance_shards(snap, out1, reject_synthetic_stubs=False, build_single_bundle=True)
    assert rec1["semantic_invariants_passed"] is True
    assert rec1["semantic_invariant_violations"] == 0
    assert rec1.get("career_calibration_ledger_sha256"), f"Missing calibration sha in receipt: {rec1}"
    assert int(rec1.get("career_calibration_entry_count") or 0) == 1
    assert run_semantic_invariants(out1, fail_closed=False)["total_violations"] == 0
    for tgz in (out1 / "shards").glob("*.tar.gz"):
        with tarfile.open(tgz, "r:gz") as tf:
            assert not any(m.name.endswith(".sqlite3") for m in tf.getmembers()), f"Found .sqlite3 in {tgz}"

    # Verify dual-track calibration overlay without mutating raw game_logs (Xu Jie game_log still 8 ast!)
    ds = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    raw_xj_log = next(g for g in ds.game_logs if g.get("person_uid") == "PERS-XU-JIE-001" and g.get("game_id") == "2026297001")
    assert int(raw_xj_log["assists"]) == 8, "Calibration overlay must NEVER mutate raw game_logs!"

    gd = ds.tool_get_game_dossier({"game_id": "2026297001"}, _PUB_AUTH)
    f_ast = next(c for c in gd["franchise_leaderboard_chase"] if c["person_uid"] == "PERS-XU-JIE-001" and c["metric"] == "assists")
    # Cold 1490 + hot 8 = 1498 audited; +2 calibration = 1500 official_display_total; gap to Li Qun 1508 = 8!
    assert f_ast["boxscore_audited_total"] == 1498
    assert f_ast["official_display_total"] == 1500
    assert f_ast["current_total"] == 1500
    assert f_ast["calibration_applied"] is True
    assert f_ast["calibration_delta"] == 2
    assert f_ast["gap_to_next"] == 8
    # Both official_display_total (1500) and boxscore_audited_total (1498) must be registered in AFUs!
    afu_nums = {
        n for u in (gd.get("atomic_fact_units") or ()) if isinstance(u, Mapping)
        for n in (u.get("numbers") or ())
    }
    assert 1500 in afu_nums and 1498 in afu_nums, f"Dual-track totals missing from AFU numbers: {afu_nums}"

    # Person dossier also exposes alltime & franchise chase
    pd = ds.tool_get_person_dossier({"person_uid": "PERS-XU-JIE-001"}, _PUB_AUTH)
    assert "alltime_league_leaderboard_chase" in pd
    assert "franchise_leaderboard_chase" in pd

    # Short-circuit: unchanged -> hit <200ms; update calibration ledger -> MUST invalidate!
    t0 = time.monotonic()
    sc_hit = check_unchanged_batch_short_circuit(
        snap, out1, current_engine_version=cba_kb.__version__, reject_synthetic_stubs=False, build_single_bundle=True,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert sc_hit is not None and sc_hit["noop_business_short_circuit"] is True
    assert elapsed_ms < 200.0

    # Mutate career_calibration_ledger.jsonl (delta 2 -> 4) -> short-circuit MUST invalidate AND default public dossier MUST reflect 1502!
    cal_v2 = [{**cal_v1[0], "delta": 4}]
    snap_v2 = _build_hot_snapshot(
        inst_root / "runtime" / "approved" / "batch-297e3",
        batch_id="batch-297e3", observed_until="2026-12-27",
        matches=matches, game_logs=game_logs, season_stats=[], persons=persons,
        calibration_rows=cal_v2,
    )
    sc_miss = check_unchanged_batch_short_circuit(
        snap_v2, out1, current_engine_version=cba_kb.__version__, reject_synthetic_stubs=False, build_single_bundle=True,
    )
    assert sc_miss is None, "Short-circuit MUST invalidate when career_calibration_ledger.jsonl changes!"
    out2 = tmp_path / "out_e3_2"
    rec2 = refresh_instance_shards(snap_v2, out2, previous_output_dir=out1, reject_synthetic_stubs=False, build_single_bundle=True)
    assert rec2.get("career_calibration_ledger_sha256") != rec1.get("career_calibration_ledger_sha256")
    ds2 = KnowledgeDataset.from_sharded_dir(out2 / "shards")
    gd2 = ds2.tool_get_game_dossier({"game_id": "2026297001"}, _PUB_AUTH)
    f_ast2 = next(c for c in gd2["franchise_leaderboard_chase"] if c["person_uid"] == "PERS-XU-JIE-001" and c["metric"] == "assists")
    assert f_ast2["official_display_total"] == 1502, f"P1-06 regression: materialized public dossier stale after ledger update: {f_ast2}"

    # P1-07 regression: pre-game CAREER_MILESTONE_COUNTDOWN must apply confirmed calibration (4998 + 2 = 5000 -> no 5000 countdown)
    class _CalDS:
        materialized_analytics = {"career_calibration_index": {"by_person_uid": {"PERS-CAL-5000": [{"metric": "points", "scope": "ALL", "delta": 2, "status": "CBAMATCH_CONFIRMED"}]}, "by_provider_player_id": {}, "by_player_name": {}}}
    pre_match = {"game_id": "G-PRE-5000", "game_date": "2026-12-28", "season": "2026-2027", "match_type": "REGULAR", "status": "SCHEDULED", "home_org_id": GD_ORG, "away_org_id": SZ_ORG, "visibility": "public_safe"}
    pre_ss = [
        {"person_uid": "PERS-CAL-5000", "season": "2024-2025", "match_type": "REGULAR", "organization_id": GD_ORG, "season_totals": {"points": 4480, "rebounds": 100, "assists": 100, "three_point_made": 10}},
        {"person_uid": "PERS-CAL-5000", "season": "2024-2025", "match_type": "PLAYOFFS", "organization_id": GD_ORG, "season_totals": {"points": 500, "rebounds": 20, "assists": 20, "three_point_made": 2}},
    ]
    pre_logs = [{"person_uid": "PERS-CAL-5000", "player_name": "校准测试", "season": "2026-2027", "match_type": "REGULAR", "organization_id": GD_ORG, "game_id": "G-PRE-1", "game_date": "2026-12-20", "points": 18, "rebounds": 2, "assists": 2, "three_point_made": 1, "visibility": "public_safe"}]
    pre_sigs = compute_historical_context_signals(_CalDS(), pre_match, target_date="2026-12-28", target_game_id="G-PRE-5000", season="2026-2027", visible_matches=[pre_match], visible_logs=pre_logs, visible_season_stats=pre_ss, tier="public")
    assert not any(s.get("code") == "CAREER_MILESTONE_COUNTDOWN" and (s.get("details") or {}).get("threshold") == 5000 for s in pre_sigs), f"P1-07 regression: pre-game countdown ignored +2 calibration: {pre_sigs}"

    bridge_mod = _require_module("cba_kb.refresh_stages.milestone_calibration_bridge")
    rank_mod = _require_module("cba_kb.mcp_domains.alltime_rank_and_calibration")

    # 167-milestone golden parity evaluation suite (frozen JSON + real ledger + CLI)
    eval_res = rank_mod.evaluate_milestone_parity_suite()
    assert eval_res.get("golden_dataset_sha256") and len(str(eval_res["golden_dataset_sha256"])) == 64
    empty_cal = tmp_path / "empty_cal.jsonl"
    empty_cal.write_text("", encoding="utf-8")
    eval_empty = rank_mod.evaluate_milestone_parity_suite(calibration_ledger_path=empty_cal)
    assert eval_empty["official_display_parity_rate"] < eval_res["official_display_parity_rate"], f"P1-05 regression: calibration_ledger_path had no effect: {eval_empty}"
    assert eval_res["passed"] is True, f"Golden parity eval failed: {eval_res}"
    assert int(eval_res["total_cases"]) == 167
    assert int(eval_res["posters_covered"]) == 30
    assert int(eval_res["poster_text_typo_count"]) == 2
    assert float(eval_res["official_display_parity_rate"]) >= 0.99
    assert float(eval_res["pure_boxscore_active_within_2_rate"]) == 1.0
    assert float(eval_res["tie_semantics_accuracy"]) == 1.0

    proc = subprocess.run(
        [sys.executable, "-m", "cba_kb.cli", "run-milestone-parity-eval"],
        cwd=str(REPO_ROOT),
        env={**os.environ, "PYTHONPATH": f"{REPO_ROOT / 'src'}:{REPO_ROOT}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"CLI run-milestone-parity-eval failed: {proc.stderr}\n{proc.stdout}"
    cli_doc = json.loads(proc.stdout)
    assert cli_doc["passed"] is True and int(cli_doc["total_cases"]) == 167
    assert bridge_mod.probe_career_calibration_ledger(snap)["present"] is True
