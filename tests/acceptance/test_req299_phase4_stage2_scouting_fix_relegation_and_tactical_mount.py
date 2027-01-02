"""Acceptance tests for REQ-299 (ENG v2.9.9 · Phase 4 Stage 2).

Covers:
- ENG-299-E0/E1: Version >= 2.9.9, 4-module headroom splits (fiba_national_mount <= 300L,
                 situational_splits_and_scouting <= 600L, refresh_stages/pipeline <= 900L,
                 alltime_rank_and_calibration <= 530L) + 8 locked modules preserved,
                 new module ceilings (cbamatch_tactical_mount <= 380L,
                 tactical_attribution_and_runs <= 550L), T2 filename rules, dependencies == [],
                 15-tool lock, v2.9.4 impl-version prefix locks, Wire Contract v3.6.0 (3,071B)
                 freeze, export_mcp_tool_contract_bundle() across all 15 tools, and
                 shared_core >= 205 MiB capacity_warning=True check.
- ENG-299-E2:    3 synthetic P0 isolation counter-examples for compute_scouting_watchlist_digest
                 (per-competition percentile isolation, strict person_uid separation with
                 unlinked candidate segregation, strict date_to peer cutoff with UNKNOWN
                 contract when < 2 peers) + monkeypatch compatibility on
                 multi_competition_and_pulse.get_fiba_archive_context after split.
- ENG-299-E3:    Unified career parity between aggregate_career_totals_dedup and all-time
                 leaderboard (boxscore_rollup + calibration ledger, boxscore_audited_totals &
                 official_display_totals, preserving no-arg REGULAR compat for test_req293),
                 match_type="RELEGATION" 3-stage isolation (ALL = REGULAR + PLAYOFF +
                 RELEGATION; REGULAR excludes RELEGATION; PLAYOFFS = PLAYOFF; separate
                 relegation_totals), and evaluate_milestone_parity_suite 80-card transition
                 table output.
- ENG-299-E4:    5th read-only tactical SQLite mount (cbamatch_tactical_index.sqlite3 via
                 ?mode=ro&immutable=1), 0 bytes into shared_core.tar.gz & 0 .sqlite3 in
                 shards/*.tar.gz, tactical_manifest.json SHA-256 in short-circuit fingerprint
                 & refresh_receipt.json, graceful tactical_status="UNAVAILABLE" on missing DB
                 or absent game, get_game_dossier & query_stats_and_games modes
                 (tactical_game_attribution / team_tactical_profile), 4+ team advanced diffs
                 + vs_last5_delta / vs_season_avg_delta + non_additive_overlap_warning=True,
                 FORFEIT_OR_NON_FINAL_NO_STATS returning None metrics, score_flow_analysis
                 (minute=0 anchor, end-point alignment, 48m & OT minute > 48, ties,
                 winner_max_deficit_overcome, Top 3 net_margin_swings >= 8), and valid AFUs
                 with dual-name / 3-state aliases.
"""
from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import sqlite3
import tarfile
import time
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import cba_kb
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains import multi_competition_and_pulse as mcp_mod
from cba_kb.mcp_domains.alltime_rank_and_calibration import (
    compute_alltime_league_leaderboard_chase,
    evaluate_milestone_parity_suite,
)
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.definitions import TIERED_TOOL_DEFINITIONS
from cba_kb.mcp_domains.four_factors_and_historical_context import aggregate_career_totals_dedup
from cba_kb.mcp_domains.situational_splits_and_scouting import compute_scouting_watchlist_digest
from cba_kb.mcp_domains.upstream_health import parse_pep440_version_tuple
from cba_kb.mcp_tools import KnowledgeDataset as FacadeKnowledgeDataset
from cba_kb.refresh_stages import historical_mount_bridge as hmb_mod
from cba_kb.refresh_stages.historical_mount_bridge import (
    HISTORY_DB_FILENAME,
    HISTORY_MANIFEST_FILENAME,
    build_historical_archive_projection,
)
from cba_kb.refresh_stages.incremental_invariant_memo import INVARIANT_MEMO_IMPL_VERSION
from cba_kb.refresh_stages.lineage_site_helpers import evaluate_shared_core_capacity_telemetry
from cba_kb.refresh_stages.materialized_views import MATERIALIZED_VIEWS_IMPL_VERSION
from cba_kb.refresh_stages.milestone_calibration_bridge import build_career_calibration_index
from cba_kb.refresh_stages.same_batch_short_circuit import check_unchanged_batch_short_circuit

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"
CONTRACT_V36_PATH = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_6.json"
CONTRACT_V36_SHA256 = "7a9c92de2a8b8447268e3e85656bfe1e3cf540a65c9545355cd9f17774d20401"
_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

GD_ORG = "ORG-CBA-GUANGDONG"
SZ_ORG = "ORG-CBA-SHENZHEN"
GS_ORG = "ORG-CBA-GUANGSHA"
JL_ORG = "ORG-CBA-JILIN"

_PUB_AUTH = AuthContext(
    effective_tier="public",
    client_kind="test-client",
    principal_masked="test:public",
    authenticated=True,
)

_TACTICAL_METRIC_KEYS = (
    "fast_break_points",
    "painted_area_points",
    "second_attack",
    "turnovers_points",
    "attack_ratio",
    "defend_ratio",
    "real_ratio",
    "valid_ratio",
    "offensive_rebound_ratio",
    "defensive_rebound_ratio",
    "assists_turnover",
    "lead_time_seconds",
)


def _require_module(dotted: str) -> Any:
    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as exc:
        raise AssertionError(f"Required REQ-299 module missing: {dotted} ({exc})") from exc


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")
    path.write_text(text, encoding="utf-8")


def _make_minimal_dataset(
    *,
    organizations: List[Dict[str, Any]],
    persons: List[Dict[str, Any]],
    roster_ledger: List[Dict[str, Any]],
    match_results: List[Dict[str, Any]],
    game_logs: List[Dict[str, Any]],
    season_stats: List[Dict[str, Any]],
    materialized_analytics: Optional[Dict[str, Any]] = None,
) -> KnowledgeDataset:
    return KnowledgeDataset(
        persons=persons,
        bio_profiles={},
        organizations=organizations,
        season_stats=season_stats,
        game_logs=game_logs,
        stories=[],
        roster_ledger=roster_ledger,
        registration_time_slices=roster_ledger,
        coach_role_facets={},
        overseas_tenures=[],
        youth_tenures=[],
        coverage_ledger={},
        operational_checkpoint={},
        shenzhen_pilot_context={},
        match_results=match_results,
        materialized_analytics=materialized_analytics,
    )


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
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for (uid, nm), pts in zip(home_players, home_pts):
        rows.append({
            "game_id": gid, "game_date": gdate, "season": season, "match_type": match_type,
            "organization_id": home_oid, "person_uid": uid, "player_name": nm,
            "minutes_played": 30.0, "points": pts, "rebounds": 5, "assists": 4,
            "three_point_made": 2, "steals": 1, "blocks": 1,
            "field_goals_made": max(1, pts // 2), "field_goals_attempted": max(2, pts),
            "free_throws_attempted": 2, "offensive_rebounds": 1, "defensive_rebounds": 4, "turnovers": 1,
            "visibility": "public_safe",
        })
    for (uid, nm), pts in zip(away_players, away_pts):
        rows.append({
            "game_id": gid, "game_date": gdate, "season": season, "match_type": match_type,
            "organization_id": away_oid, "person_uid": uid, "player_name": nm,
            "minutes_played": 30.0, "points": pts, "rebounds": 5, "assists": 3,
            "three_point_made": 1, "steals": 1, "blocks": 0,
            "field_goals_made": max(1, pts // 2), "field_goals_attempted": max(2, pts),
            "free_throws_attempted": 2, "offensive_rebounds": 1, "defensive_rebounds": 4, "turnovers": 1,
            "visibility": "public_safe",
        })
    return rows


def _build_synthetic_history_db_v299(
    runtime_dir: Path,
    *,
    tag: str = "hist-299",
    matches: Sequence[Mapping[str, Any]] = (),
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
                "INSERT INTO historical_matches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    m["game_id"], m.get("season", "2020-2021"), m.get("match_type", "REGULAR"),
                    m.get("date", "2020-12-01"), m.get("home_team_id", "29124"), m.get("away_team_id", "29131"),
                    m.get("home_org_id", GD_ORG), m.get("away_org_id", SZ_ORG),
                    m.get("home_team_name", "广东宏远"), m.get("away_team_name", "深圳新世纪"),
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
                    lk["provider_player_id"],
                    lk.get("historical_name", ""),
                    lk.get("person_uid", ""),
                    lk.get("link_status", "LINK_APPROVED_HUMAN"),
                    int(lk.get("is_revoked", 0)),
                ),
            )
        conn.execute(
            """
            CREATE TABLE historical_player_boxscore_rollup (
                provider_player_id TEXT,
                player_name TEXT,
                season TEXT,
                match_type TEXT,
                organization_id TEXT,
                team_id TEXT,
                team_name TEXT,
                games_played INTEGER,
                points_total INTEGER,
                rebounds_total INTEGER,
                assists_total INTEGER,
                tpm_total INTEGER,
                steals_total INTEGER,
                blocks_total INTEGER,
                is_synthetic_season_sum INTEGER DEFAULT 0
            )
            """
        )
        for r in boxscore_rollup:
            conn.execute(
                "INSERT INTO historical_player_boxscore_rollup VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r["provider_player_id"], r.get("player_name", ""), r.get("season", "2020-2021"),
                    r.get("match_type", "REGULAR"), r.get("organization_id", GD_ORG),
                    r.get("team_id", ""), r.get("team_name", ""),
                    int(r.get("games_played", 10)), int(r.get("points_total", 0)),
                    int(r.get("rebounds_total", 0)), int(r.get("assists_total", 0)),
                    int(r.get("tpm_total", 0)), int(r.get("steals_total", 0)),
                    int(r.get("blocks_total", 0)), int(r.get("is_synthetic_season_sum", 0)),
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


def _build_synthetic_tactical_db(
    runtime_dir: Path,
    *,
    tag: str = "tact-299",
    matches: Sequence[Mapping[str, Any]],
    team_metrics: Sequence[Mapping[str, Any]],
    score_process: Sequence[Mapping[str, Any]],
    version_tag: str = "v1",
) -> Tuple[Path, Path, Path, str]:
    tact_root = runtime_dir / "approved_cbamatch_tactical" / tag
    tact_root.mkdir(parents=True, exist_ok=True)
    db_path = tact_root / "cbamatch_tactical_index.sqlite3"
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute(
            """
            CREATE TABLE tactical_matches (
                game_id TEXT PRIMARY KEY,
                season TEXT,
                game_date TEXT,
                match_type TEXT,
                home_org_id TEXT,
                away_org_id TEXT,
                home_team_name TEXT,
                away_team_name TEXT,
                home_score INTEGER,
                away_score INTEGER,
                data_status TEXT DEFAULT 'AVAILABLE',
                visibility TEXT DEFAULT 'public'
            )
            """
        )
        for m in matches:
            conn.execute(
                "INSERT INTO tactical_matches VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    m["game_id"], m.get("season", "2026-2027"), m.get("game_date", "2026-12-20"),
                    m.get("match_type", "REGULAR"), m.get("home_org_id", GS_ORG), m.get("away_org_id", JL_ORG),
                    m.get("home_team_name", "广厦（浙江浙商证券）"), m.get("away_team_name", "吉林（长白山恩都里）"),
                    m.get("home_score"), m.get("away_score"),
                    m.get("data_status", "AVAILABLE"), m.get("visibility", "public"),
                ),
            )
        conn.execute(
            """
            CREATE TABLE tactical_team_metrics (
                game_id TEXT,
                season TEXT,
                game_date TEXT,
                organization_id TEXT,
                team_name TEXT,
                side TEXT,
                data_status TEXT DEFAULT 'AVAILABLE',
                fast_break_points REAL,
                painted_area_points REAL,
                second_attack REAL,
                turnovers_points REAL,
                attack_ratio REAL,
                defend_ratio REAL,
                real_ratio REAL,
                valid_ratio REAL,
                offensive_rebound_ratio REAL,
                defensive_rebound_ratio REAL,
                assists_turnover REAL,
                lead_time_seconds REAL,
                visibility TEXT DEFAULT 'public'
            )
            """
        )
        for tm in team_metrics:
            conn.execute(
                "INSERT INTO tactical_team_metrics VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    tm["game_id"], tm.get("season", "2026-2027"), tm.get("game_date", "2026-12-20"),
                    tm["organization_id"], tm.get("team_name", ""), tm["side"],
                    tm.get("data_status", "AVAILABLE"),
                    tm.get("fast_break_points"), tm.get("painted_area_points"),
                    tm.get("second_attack"), tm.get("turnovers_points"),
                    tm.get("attack_ratio"), tm.get("defend_ratio"),
                    tm.get("real_ratio"), tm.get("valid_ratio"),
                    tm.get("offensive_rebound_ratio"), tm.get("defensive_rebound_ratio"),
                    tm.get("assists_turnover"), tm.get("lead_time_seconds"),
                    tm.get("visibility", "public"),
                ),
            )
        conn.execute(
            """
            CREATE TABLE tactical_score_process (
                game_id TEXT,
                minute INTEGER,
                lead_score INTEGER,
                home_score INTEGER,
                away_score INTEGER,
                period INTEGER,
                period_label TEXT
            )
            """
        )
        for sp in score_process:
            conn.execute(
                "INSERT INTO tactical_score_process VALUES (?,?,?,?,?,?,?)",
                (
                    sp["game_id"], int(sp["minute"]), int(sp["lead_score"]),
                    sp.get("home_score"), sp.get("away_score"),
                    sp.get("period"), sp.get("period_label"),
                ),
            )
        conn.commit()
    finally:
        conn.close()

    db_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    sp_games = len({sp["game_id"] for sp in score_process})
    man = {
        "schema": "cba-kb.tactical-manifest.v1",
        "version_tag": version_tag,
        "sqlite_sha256": db_sha,
        "match_count": len(matches),
        "score_process_games": sp_games,
    }
    man_path = tact_root / "tactical_manifest.json"
    _write_json(man_path, man)
    man_sha = hashlib.sha256(man_path.read_bytes()).hexdigest()
    cur_link = runtime_dir / "approved_cbamatch_tactical" / "current"
    if cur_link.is_symlink() or cur_link.exists():
        cur_link.unlink()
    cur_link.symlink_to(tact_root.name)
    return cur_link, db_path, man_path, man_sha


def _build_hot_snapshot_v299(
    snap_dir: Path,
    *,
    batch_id: str,
    observed_until: str,
    matches: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    season_stats: Sequence[Mapping[str, Any]],
    persons: Sequence[Mapping[str, Any]],
) -> Path:
    snap_dir.mkdir(parents=True, exist_ok=True)
    orgs = [
        {"organization_id": "ORG-CBA-LEAGUE", "canonical_name": "CBA联赛", "org_type": "LEAGUE", "aliases": ["CBA"]},
        {
            "organization_id": GS_ORG, "canonical_name": "浙江广厦", "short_name": "广厦",
            "competition_name": "广厦（浙江浙商证券）", "display_competition_name": "浙江方兴渡",
            "corporate_name": "浙江广厦篮球俱乐部", "short_tag": "广厦",
            "org_type": "CLUB", "aliases": ["广厦", "浙江浙商证券", "浙江方兴渡"],
        },
        {
            "organization_id": JL_ORG, "canonical_name": "吉林东北虎", "short_name": "吉林",
            "competition_name": "吉林（长白山恩都里）", "display_competition_name": "九台农商银行",
            "corporate_name": "吉林东北虎篮球俱乐部", "short_tag": "吉林",
            "org_type": "CLUB", "aliases": ["吉林", "长白山恩都里", "九台农商银行"],
        },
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
            "registration_type": "自行培养首次注册",
            "visibility": "public_safe",
        }
        for pr in persons
    ]
    _write_json(snap_dir / "organization_profiles.json", {"schema": "cba-kb.organization-profiles.v1", "organizations": orgs})
    _write_json(snap_dir / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": list(persons)})
    _write_jsonl(snap_dir / "club_season_roster_ledger.jsonl", roster)
    _write_jsonl(snap_dir / "match_results.jsonl", list(matches))
    _write_jsonl(snap_dir / "game_logs" / "game_logs.jsonl", list(game_logs))
    _write_jsonl(snap_dir / "season_stats.jsonl", list(season_stats))
    _write_json(snap_dir / "coverage_ledger.json", {"observed_until": observed_until})
    files_sha: Dict[str, str] = {}
    for fp in sorted(snap_dir.rglob("*")):
        if fp.is_file() and fp.name != "manifest.json":
            files_sha[fp.relative_to(snap_dir).as_posix()] = hashlib.sha256(fp.read_bytes()).hexdigest()
    _write_json(
        snap_dir / "manifest.json",
        {
            "contract_version": "0.2.0",
            "batch_id": batch_id,
            "observed_until": observed_until,
            "files_sha256": files_sha,
        },
    )
    return snap_dir


# ---------------------------------------------------------------------------
# ENG-299-E0 & E1: Version, 4 Splits + 8 Locked Caps, T2 Naming, Contract Bundle & Capacity Warning
# ---------------------------------------------------------------------------

def test_eng299_e0_e1_governance_version_4splits_8locked_t2_contract_bundle_and_capacity_warning() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = str(pyproject["project"]["version"])
    assert proj_ver == cba_kb.__version__, f"Version mismatch: pyproject={proj_ver}, __init__={cba_kb.__version__}"
    assert parse_pep440_version_tuple(proj_ver) >= (2, 9, 9), f"Expected >= 2.9.9, got {proj_ver}"
    assert list(pyproject["project"].get("dependencies") or []) == [], "dependencies must remain empty"

    assert FacadeKnowledgeDataset is KnowledgeDataset
    assert len(TIERED_TOOL_DEFINITIONS) == 15, f"15-tool lock violated: {len(TIERED_TOOL_DEFINITIONS)}"
    assert INVARIANT_MEMO_IMPL_VERSION.startswith("v2.9.4"), f"v2.9.4 lock violated: {INVARIANT_MEMO_IMPL_VERSION}"
    assert MATERIALIZED_VIEWS_IMPL_VERSION.startswith("v2.9.4"), f"v2.9.4 lock violated: {MATERIALIZED_VIEWS_IMPL_VERSION}"

    raw_v36 = CONTRACT_V36_PATH.read_bytes()
    assert len(raw_v36) == 3071, f"Wire Contract v3.6.0 byte size changed: {len(raw_v36)}"
    assert hashlib.sha256(raw_v36).hexdigest() == CONTRACT_V36_SHA256

    # 4 newly split modules + 8 locked modules + 2 new tactical modules
    module_caps = {
        # 4 split targets (ENG-299-E1)
        SRC_PKG / "refresh_stages" / "fiba_national_mount.py": 300,
        SRC_PKG / "mcp_domains" / "situational_splits_and_scouting.py": 600,
        SRC_PKG / "refresh_stages" / "pipeline.py": 900,
        SRC_PKG / "mcp_domains" / "alltime_rank_and_calibration.py": 530,
        # 8 locked modules from v2.9.8 (must keep >= 120L headroom)
        SRC_PKG / "refresh_stages" / "cbanet_multi_mount.py": 300,
        SRC_PKG / "refresh_stages" / "site_and_lineage.py": 930,
        SRC_PKG / "mcp_domains" / "dataset.py": 830,
        SRC_PKG / "mcp_domains" / "multi_competition_and_pulse.py": 430,
        SRC_PKG / "mcp_domains" / "rulesets_and_slo.py": 830,
        SRC_PKG / "mcp_domains" / "franchise_h2h_and_records.py": 360,
        SRC_PKG / "mcp_domains" / "verification_and_search.py": 830,
        SRC_PKG / "mcp_domains" / "thick_query_views.py": 830,
        # 2 new ENG-299-E4 modules
        SRC_PKG / "refresh_stages" / "cbamatch_tactical_mount.py": 380,
        SRC_PKG / "mcp_domains" / "tactical_attribution_and_runs.py": 550,
    }
    for fpath, cap in module_caps.items():
        assert fpath.is_file(), f"Expected module missing: {fpath.relative_to(REPO_ROOT)}"
        n_lines = len(fpath.read_text(encoding="utf-8").splitlines())
        assert n_lines <= cap, f"{fpath.name} exceeds v2.9.9 cap {cap}L: {n_lines}L"

    # Verify extracted helper modules exist and T2 naming rules hold across all refresh_stages & mcp_domains
    for dotted in (
        "cba_kb.refresh_stages.fiba_query_helpers",
        "cba_kb.mcp_domains.scouting_digest_helpers",
        "cba_kb.mcp_domains.alltime_board_helpers",
        "cba_kb.refresh_stages.pipeline_stage_runners",
        "cba_kb.refresh_stages.cbamatch_tactical_mount",
        "cba_kb.mcp_domains.tactical_attribution_and_runs",
    ):
        _require_module(dotted)

    for folder, cap in ((SRC_PKG / "refresh_stages", 1500), (SRC_PKG / "mcp_domains", 950)):
        for pyf in sorted(folder.glob("*.py")):
            n_lines = len(pyf.read_text(encoding="utf-8").splitlines())
            assert n_lines <= cap, f"{folder.name}/{pyf.name} exceeds {cap}L: {n_lines}L"
            low = pyf.name.lower()
            assert not low.startswith("drive"), f"T2 naming violation (drive*): {pyf.name}"
            for bad in _T2_FORBIDDEN_SUBSTRINGS:
                assert bad not in low, f"T2 naming violation ({bad}): {pyf.name}"

    # Verify export_mcp_tool_contract_bundle() across definitions, mcp_domains & mcp_tools
    defs_mod = _require_module("cba_kb.mcp_domains.definitions")
    domains_mod = _require_module("cba_kb.mcp_domains")
    tools_mod = _require_module("cba_kb.mcp_tools")
    for mod_obj, label in ((defs_mod, "definitions"), (domains_mod, "mcp_domains"), (tools_mod, "mcp_tools")):
        fn = getattr(mod_obj, "export_mcp_tool_contract_bundle", None)
        assert callable(fn), f"export_mcp_tool_contract_bundle missing on {label}"

    bundle = defs_mod.export_mcp_tool_contract_bundle()
    assert bundle.get("mcp_tools_count") == 15
    assert bundle.get("wire_contract_version") == "3.6.0"
    assert len(bundle.get("tools") or ()) == 15
    assert len(bundle.get("tool_names") or ()) == 15
    tools_by_name = bundle.get("tools_by_name") or {}
    assert len(tools_by_name) == 15
    for tdef in TIERED_TOOL_DEFINITIONS:
        tname = tdef["name"]
        assert tname in tools_by_name, f"Tool {tname} missing from contract bundle"
        entry = tools_by_name[tname]
        assert entry.get("inputSchema") == tdef["inputSchema"], f"inputSchema drift on {tname}"
        assert "additionalProperties" in (entry.get("inputSchema") or {}), f"additionalProperties missing on {tname}"
        skel = entry.get("response_skeleton")
        assert isinstance(skel, Mapping) and len(skel) > 0, f"Empty response_skeleton on {tname}"

    qsg_modes = set(tools_by_name["query_stats_and_games"]["inputSchema"]["properties"]["mode"]["enum"])
    assert {"tactical_game_attribution", "team_tactical_profile"}.issubset(qsg_modes), (
        f"Missing ENG-299-E4 modes in query_stats_and_games inputSchema: {qsg_modes}"
    )

    # Verify shared_core >= 205 MiB triggers exact boolean capacity_warning=True (and < 205 MiB is False)
    ok_tel = evaluate_shared_core_capacity_telemetry(50 * 1024 * 1024)
    assert ok_tel.get("capacity_warning") is False, f"Expected boolean False below 205 MiB, got {ok_tel}"
    warn_205 = evaluate_shared_core_capacity_telemetry(205 * 1024 * 1024)
    assert warn_205.get("shared_core_cap_ratio", 0.0) >= 0.80
    assert warn_205.get("capacity_warning") is True, f"Expected capacity_warning=True at 205 MiB, got {warn_205}"


# ---------------------------------------------------------------------------
# ENG-299-E2: Scouting Digest P0 Isolation Fixes (3 Counter-Examples + Monkeypatch)
# ---------------------------------------------------------------------------

def test_eng299_e2_counterexample1_cba_must_not_inflate_fiba_percentile(monkeypatch: Any) -> None:
    """Counter-example 1: Domestic CBA 30pt game MUST NOT inflate FIBA 4pt game's FIBA percentile."""
    orgs = [{"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "org_type": "CLUB"}]
    persons = [
        {"person_uid": "PERS-ISO-A", "canonical_name": "隔离后卫甲", "primary_organization_id": SZ_ORG, "position": "G"},
        {"person_uid": "PERS-CBA-G1", "canonical_name": "国内后卫1", "primary_organization_id": SZ_ORG, "position": "G"},
        {"person_uid": "PERS-CBA-G2", "canonical_name": "国内后卫2", "primary_organization_id": SZ_ORG, "position": "G"},
        {"person_uid": "PERS-CBA-G3", "canonical_name": "国内后卫3", "primary_organization_id": SZ_ORG, "position": "G"},
    ]
    cba_logs = [
        {"game_id": "CBA-ISO-1", "game_date": "2026-08-10", "season": "2026-2027", "organization_id": SZ_ORG, "person_uid": "PERS-ISO-A", "player_name": "隔离后卫甲", "position": "G", "minutes_played": 32.0, "points": 30, "rebounds": 4, "assists": 6, "field_goals_made": 11, "field_goals_attempted": 15, "three_point_made": 4, "free_throws_attempted": 4, "visibility": "public_safe"},
        {"game_id": "CBA-ISO-1", "game_date": "2026-08-10", "season": "2026-2027", "organization_id": SZ_ORG, "person_uid": "PERS-CBA-G1", "player_name": "国内后卫1", "position": "G", "minutes_played": 25.0, "points": 8, "rebounds": 2, "assists": 3, "field_goals_made": 3, "field_goals_attempted": 8, "three_point_made": 1, "free_throws_attempted": 2, "visibility": "public_safe"},
        {"game_id": "CBA-ISO-1", "game_date": "2026-08-10", "season": "2026-2027", "organization_id": SZ_ORG, "person_uid": "PERS-CBA-G2", "player_name": "国内后卫2", "position": "G", "minutes_played": 28.0, "points": 12, "rebounds": 3, "assists": 4, "field_goals_made": 5, "field_goals_attempted": 11, "three_point_made": 1, "free_throws_attempted": 2, "visibility": "public_safe"},
        {"game_id": "CBA-ISO-1", "game_date": "2026-08-10", "season": "2026-2027", "organization_id": SZ_ORG, "person_uid": "PERS-CBA-G3", "player_name": "国内后卫3", "position": "G", "minutes_played": 30.0, "points": 16, "rebounds": 3, "assists": 5, "field_goals_made": 6, "field_goals_attempted": 13, "three_point_made": 2, "free_throws_attempted": 2, "visibility": "public_safe"},
    ]
    synthetic_fiba_ctx = {
        "matches": [
            {"game_id": "FIBA-ISO-1", "game_date": "2026-08-15", "competition_code": "FIBA_ASIA_CUP", "age_group": "SENIOR", "visibility": "public_safe"},
        ],
        "player_boxscores": [
            {"game_id": "FIBA-ISO-1", "game_date": "2026-08-15", "competition_code": "FIBA_ASIA_CUP", "person_uid": "PERS-ISO-A", "player_name": "隔离后卫甲", "position": "G", "minutes_played": 18.0, "points": 4, "rebounds": 1, "assists": 1, "field_goals_made": 2, "field_goals_attempted": 10, "three_point_made": 0, "free_throws_attempted": 0, "visibility": "public_safe"},
            {"game_id": "FIBA-ISO-1", "game_date": "2026-08-15", "competition_code": "FIBA_ASIA_CUP", "person_uid": "PERS-FIBA-G1", "player_name": "国际后卫1", "position": "G", "minutes_played": 26.0, "points": 10, "rebounds": 3, "assists": 4, "field_goals_made": 4, "field_goals_attempted": 9, "three_point_made": 2, "free_throws_attempted": 0, "visibility": "public_safe"},
            {"game_id": "FIBA-ISO-1", "game_date": "2026-08-15", "competition_code": "FIBA_ASIA_CUP", "person_uid": "PERS-FIBA-G2", "player_name": "国际后卫2", "position": "G", "minutes_played": 28.0, "points": 15, "rebounds": 3, "assists": 5, "field_goals_made": 6, "field_goals_attempted": 12, "three_point_made": 3, "free_throws_attempted": 0, "visibility": "public_safe"},
            {"game_id": "FIBA-ISO-1", "game_date": "2026-08-15", "competition_code": "FIBA_ASIA_CUP", "person_uid": "PERS-FIBA-G3", "player_name": "国际后卫3", "position": "G", "minutes_played": 31.0, "points": 20, "rebounds": 4, "assists": 6, "field_goals_made": 8, "field_goals_attempted": 14, "three_point_made": 3, "free_throws_attempted": 2, "visibility": "public_safe"},
        ],
        "trajectories": [],
    }
    # Monkeypatch on multi_competition_and_pulse MUST keep working after module split!
    monkeypatch.setattr(mcp_mod, "get_fiba_archive_context", lambda _ds: synthetic_fiba_ctx)

    ds = _make_minimal_dataset(
        organizations=orgs, persons=persons, roster_ledger=[],
        match_results=[], game_logs=cba_logs, season_stats=[],
    )
    res = compute_scouting_watchlist_digest(
        ds,
        {"person_uids": ["PERS-ISO-A"], "date_from": "2026-08-01", "date_to": "2026-08-31"},
        tier="public",
    )
    p_dig = res["players"][0]
    assert p_dig["primary_competition"] == "FIBA_ASIA_CUP"
    top_ppg_pct = p_dig["position_percentiles"]["percentiles"]["points_per_game"]
    assert top_ppg_pct is not None and top_ppg_pct <= 30.0, (
        f"CBA 30pt game inflated FIBA 4pt percentile! Expected <= 30.0, got {top_ppg_pct}"
    )
    per_comp = p_dig.get("per_competition_summaries")
    assert isinstance(per_comp, Mapping), "Missing per_competition_summaries in scouting digest"
    assert {"CBA", "FIBA_ASIA_CUP"}.issubset(per_comp.keys()), f"Missing isolated competition summaries: {list(per_comp)}"
    fiba_sum = per_comp["FIBA_ASIA_CUP"]
    cba_sum = per_comp["CBA"]
    assert fiba_sum["window_summary"]["points_per_game"] == 4.0
    assert cba_sum["window_summary"]["points_per_game"] == 30.0
    assert fiba_sum["position_percentiles"]["percentiles"]["points_per_game"] <= 30.0
    assert cba_sum["position_percentiles"]["percentiles"]["points_per_game"] == 100.0
    assert p_dig["position_percentiles"] == fiba_sum["position_percentiles"]


def test_eng299_e2_counterexample2_identity_isolation_diff_uid_and_unlinked_candidate(monkeypatch: Any) -> None:
    """Counter-example 2: Different person_uid='B' same-name MUST be excluded; empty-uid goes ONLY to candidates."""
    orgs = [{"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "org_type": "CLUB"}]
    persons = [
        {"person_uid": "PERS-ID-A", "canonical_name": "王伟", "primary_organization_id": SZ_ORG, "position": "F"},
        {"person_uid": "PERS-ID-B", "canonical_name": "王伟", "primary_organization_id": GD_ORG, "position": "F"},
    ]
    synthetic_fiba_ctx = {
        "matches": [
            {"game_id": "FIBA-ID-A", "game_date": "2026-08-12", "competition_code": "FIBA_U19_WC", "visibility": "public_safe"},
            {"game_id": "FIBA-ID-B", "game_date": "2026-08-13", "competition_code": "FIBA_U19_WC", "visibility": "public_safe"},
            {"game_id": "FIBA-ID-UNL", "game_date": "2026-08-14", "competition_code": "FIBA_U19_WC", "visibility": "public_safe"},
        ],
        "player_boxscores": [
            # Confirmed game for PERS-ID-A
            {"game_id": "FIBA-ID-A", "game_date": "2026-08-12", "competition_code": "FIBA_U19_WC", "person_uid": "PERS-ID-A", "player_entity_id": "FIBA-E-A", "player_name": "王伟", "position": "F", "minutes_played": 24.0, "points": 12, "rebounds": 5, "assists": 2, "field_goals_made": 5, "field_goals_attempted": 10, "three_point_made": 1, "free_throws_attempted": 2, "visibility": "public_safe"},
            # Known DIFFERENT person_uid='PERS-ID-B' same name -> MUST be strictly excluded!
            {"game_id": "FIBA-ID-B", "game_date": "2026-08-13", "competition_code": "FIBA_U19_WC", "person_uid": "PERS-ID-B", "player_entity_id": "FIBA-E-B", "player_name": "王伟", "position": "F", "minutes_played": 35.0, "points": 40, "rebounds": 10, "assists": 5, "field_goals_made": 15, "field_goals_attempted": 20, "three_point_made": 5, "free_throws_attempted": 6, "visibility": "public_safe"},
            # Unlinked empty-uid same name -> MUST go ONLY to candidate_unlinked_games / candidate_trajectories!
            {"game_id": "FIBA-ID-UNL", "game_date": "2026-08-14", "competition_code": "FIBA_U19_WC", "person_uid": "", "player_entity_id": "FIBA-E-UNL", "player_name": "王伟", "position": "F", "minutes_played": 30.0, "points": 35, "rebounds": 8, "assists": 3, "field_goals_made": 12, "field_goals_attempted": 18, "three_point_made": 4, "free_throws_attempted": 4, "visibility": "public_safe"},
        ],
        "trajectories": [
            {"trajectory_id": "TR-A", "person_uid": "PERS-ID-A", "player_entity_id": "FIBA-E-A", "player_name": "王伟", "competition_code": "FIBA_U19_WC", "link_confidence": "CONFIRMED", "visibility": "public_safe"},
            {"trajectory_id": "TR-B", "person_uid": "PERS-ID-B", "player_entity_id": "FIBA-E-B", "player_name": "王伟", "competition_code": "FIBA_U19_WC", "link_confidence": "CONFIRMED", "visibility": "public_safe"},
            {"trajectory_id": "TR-UNL", "person_uid": "", "player_entity_id": "FIBA-E-UNL", "player_name": "王伟", "competition_code": "FIBA_U19_WC", "link_confidence": "CANDIDATE", "visibility": "public_safe"},
        ],
    }
    monkeypatch.setattr(mcp_mod, "get_fiba_archive_context", lambda _ds: synthetic_fiba_ctx)

    ds = _make_minimal_dataset(
        organizations=orgs, persons=persons, roster_ledger=[],
        match_results=[], game_logs=[], season_stats=[],
    )
    res = compute_scouting_watchlist_digest(
        ds,
        {"person_uids": ["PERS-ID-A"], "date_from": "2026-08-01", "date_to": "2026-08-31"},
        tier="public",
    )
    p_dig = res["players"][0]
    assert p_dig["fiba_games_in_window"] == 1, f"Foreign/unlinked same-name games leaked into confirmed stats: {p_dig}"
    assert p_dig["evidence_game_ids"] == ["FIBA-ID-A"]
    assert p_dig["window_summary"]["points_total"] == 12
    assert p_dig["window_summary"]["points_per_game"] == 12.0

    cand_games = p_dig.get("candidate_unlinked_games")
    assert isinstance(cand_games, list) and len(cand_games) == 1, f"Expected 1 unlinked candidate game, got {cand_games}"
    assert cand_games[0]["game_id"] == "FIBA-ID-UNL"
    assert cand_games[0].get("included_in_confirmed_stats") is False

    # PERS-ID-B must NOT appear in confirmed OR candidate games/trajectories!
    cand_gids = {g.get("game_id") for g in cand_games}
    assert "FIBA-ID-B" not in cand_gids
    all_traj_uids = {t.get("person_uid") for t in (p_dig.get("confirmed_trajectories") or []) + (p_dig.get("candidate_trajectories") or [])}
    assert "PERS-ID-B" not in all_traj_uids, f"Different person_uid PERS-ID-B leaked into trajectories: {p_dig}"
    assert len(p_dig.get("candidate_trajectories") or []) >= 1


def test_eng299_e2_counterexample3_date_to_peer_cutoff_and_insufficient_peers_unknown(monkeypatch: Any) -> None:
    """Counter-example 3: Peer games after date_to MUST be excluded; < 2 peers returns strict UNKNOWN."""
    orgs = [{"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "org_type": "CLUB"}]
    persons = [
        {"person_uid": "PERS-CUT-A", "canonical_name": "截止中锋", "primary_organization_id": SZ_ORG, "position": "C"},
    ]
    synthetic_fiba_ctx = {
        "matches": [
            {"game_id": "FIBA-CUT-01", "game_date": "2026-07-05", "competition_code": "FIBA_U19_WC", "visibility": "public_safe"},
            {"game_id": "FIBA-POST-01", "game_date": "2026-07-20", "competition_code": "FIBA_U19_WC", "visibility": "public_safe"},
            {"game_id": "FIBA-POST-02", "game_date": "2026-07-25", "competition_code": "FIBA_U19_WC", "visibility": "public_safe"},
        ],
        "player_boxscores": [
            # Target plays before date_to="2026-07-10" (only 1 eligible peer!)
            {"game_id": "FIBA-CUT-01", "game_date": "2026-07-05", "competition_code": "FIBA_U19_WC", "person_uid": "PERS-CUT-A", "player_name": "截止中锋", "position": "C", "minutes_played": 28.0, "points": 14, "rebounds": 9, "assists": 2, "field_goals_made": 6, "field_goals_attempted": 11, "three_point_made": 0, "free_throws_attempted": 4, "visibility": "public_safe"},
            # Future peers strictly AFTER date_to="2026-07-10" -> MUST NOT leak into peer pool!
            {"game_id": "FIBA-POST-01", "game_date": "2026-07-20", "competition_code": "FIBA_U19_WC", "person_uid": "PERS-FUT-C1", "player_name": "未来中锋1", "position": "C", "minutes_played": 25.0, "points": 10, "rebounds": 7, "assists": 1, "field_goals_made": 4, "field_goals_attempted": 9, "three_point_made": 0, "free_throws_attempted": 2, "visibility": "public_safe"},
            {"game_id": "FIBA-POST-02", "game_date": "2026-07-25", "competition_code": "FIBA_U19_WC", "person_uid": "PERS-FUT-C2", "player_name": "未来中锋2", "position": "C", "minutes_played": 27.0, "points": 18, "rebounds": 11, "assists": 2, "field_goals_made": 8, "field_goals_attempted": 14, "three_point_made": 0, "free_throws_attempted": 4, "visibility": "public_safe"},
        ],
        "trajectories": [],
    }
    monkeypatch.setattr(mcp_mod, "get_fiba_archive_context", lambda _ds: synthetic_fiba_ctx)

    ds = _make_minimal_dataset(
        organizations=orgs, persons=persons, roster_ledger=[],
        match_results=[], game_logs=[], season_stats=[],
    )
    res = compute_scouting_watchlist_digest(
        ds,
        {"person_uids": ["PERS-CUT-A"], "date_from": "2026-07-01", "date_to": "2026-07-10"},
        tier="public",
    )
    pp = res["players"][0]["position_percentiles"]
    assert pp.get("status") == "UNKNOWN", f"Future peers leaked past date_to cutoff! Got {pp}"
    assert pp.get("reason") == "INSUFFICIENT_SAME_COMPETITION_POSITION_PEERS"
    assert int(pp.get("peer_count", 99)) < 2
    assert pp.get("cutoff_date") == "2026-07-10"
    pcts = pp.get("percentiles") or {}
    for k in ("points_per_game", "minutes_per_game", "efg_pct", "ts_pct"):
        assert pcts.get(k) is None, f"Expected None percentile for {k} when UNKNOWN, got {pcts}"


# ---------------------------------------------------------------------------
# ENG-299-E3: Unified Career Parity, RELEGATION 3-Stage Isolation & 80-Card Transitions
# ---------------------------------------------------------------------------

def test_eng299_e3_part_a_unified_career_parity_and_req293_compat(tmp_path: Path) -> None:
    sig_params = inspect.signature(aggregate_career_totals_dedup).parameters
    assert "dataset" in sig_params, "ENG-299-E3 requires dataset parameter on aggregate_career_totals_dedup"
    assert "include_calibration" in sig_params, "ENG-299-E3 requires include_calibration parameter"

    runtime_dir = tmp_path / "runtime"
    hist_cur, _, _ = _build_synthetic_history_db_v299(
        runtime_dir,
        tag="hist-parity",
        matches=[{"game_id": "H-2023-01", "season": "2023-2024", "date": "2023-12-01"}],
        person_links=[
            {"provider_player_id": "PID-ZP", "historical_name": "周鹏", "person_uid": "PERS-ZP", "link_status": "LINK_APPROVED_HUMAN"},
        ],
        boxscore_rollup=[
            {"provider_player_id": "PID-ZP", "player_name": "周鹏", "season": "2023-2024", "match_type": "REGULAR", "organization_id": SZ_ORG, "games_played": 300, "points_total": 6000, "rebounds_total": 2000, "assists_total": 1000, "tpm_total": 750, "steals_total": 500, "blocks_total": 200},
            {"provider_player_id": "PID-ZP", "player_name": "周鹏", "season": "2023-2024", "match_type": "PLAYOFF", "organization_id": SZ_ORG, "games_played": 50, "points_total": 800, "rebounds_total": 250, "assists_total": 120, "tpm_total": 50, "steals_total": 60, "blocks_total": 30},
        ],
        cutoff_season="2024-2025",
    )
    proj = build_historical_archive_projection(history_snapshot_dir=hist_cur)
    cal_idx = build_career_calibration_index([
        {
            "person_uid": "PERS-ZP", "player_name": "周鹏", "scope": "ALL",
            "metric": "three_point_made", "delta": 1, "status": "CONFIRMED",
            "note_zh": "官网补记1记三分（812->813）",
        },
    ])
    hot_ss = [
        # Completed past hot season 2025-2026 (outer games_played + full season_totals)
        {"person_uid": "PERS-ZP", "season": "2025-2026", "match_type": "REGULAR", "organization_id": SZ_ORG, "games_played": 40, "season_totals": {"points_total": 320, "rebounds_total": 120, "assists_total": 60, "tpm_total": 10, "steals_total": 20, "blocks_total": 10}},
    ]
    hot_logs = [
        # Partial 2025-2026 log (must yield to complete 2025-2026 season_totals)
        {"game_id": "G-2526-01", "game_date": "2025-11-10", "season": "2025-2026", "match_type": "REGULAR", "organization_id": SZ_ORG, "person_uid": "PERS-ZP", "minutes_played": 25.0, "points": 8, "rebounds": 3, "assists": 1, "three_point_made": 1, "steals": 0, "blocks": 0, "visibility": "public_safe"},
        # Active 2026-2027 played game log
        {"game_id": "G-2627-01", "game_date": "2026-12-10", "season": "2026-2027", "match_type": "REGULAR", "organization_id": SZ_ORG, "person_uid": "PERS-ZP", "minutes_played": 26.0, "points": 12, "rebounds": 4, "assists": 2, "three_point_made": 2, "steals": 1, "blocks": 0, "visibility": "public_safe"},
    ]
    ds = _make_minimal_dataset(
        organizations=[{"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "org_type": "CLUB"}],
        persons=[{"person_uid": "PERS-ZP", "canonical_name": "周鹏", "primary_organization_id": SZ_ORG}],
        roster_ledger=[{"person_uid": "PERS-ZP", "organization_id": SZ_ORG, "season": "2026-2027", "status": "ACTIVE"}],
        match_results=[],
        game_logs=hot_logs,
        season_stats=hot_ss,
        materialized_analytics={
            "historical_archive_projection": proj,
            "career_calibration_index": cal_idx,
        },
    )
    chase = compute_alltime_league_leaderboard_chase(ds, person_uid="PERS-ZP", cutoff_date="2026-12-30", career_scope="ALL")
    chase_3pm = next(e for e in chase["metrics"] if e["metric"] == "three_point_made")
    chase_pts = next(e for e in chase["metrics"] if e["metric"] == "points")

    agg = aggregate_career_totals_dedup(
        hot_ss, hot_logs,
        person_uid="PERS-ZP", target_season="2026-2027", cutoff_date="2026-12-30",
        career_scope="ALL", dataset=ds, include_calibration=True, player_name="周鹏",
    )
    # Cold (750+50) + 2025-2026 full (10) + 2026-2027 log (2) = 812 audited, 813 official display!
    assert agg["boxscore_audited_totals"]["three_point_made"] == 812
    assert agg["official_display_totals"]["three_point_made"] == 813
    assert agg["boxscore_audited_totals"]["three_point_made"] == chase_3pm["boxscore_audited_total"]
    assert agg["official_display_totals"]["three_point_made"] == chase_3pm["official_display_total"]
    assert agg["boxscore_audited_totals"]["points"] == chase_pts["boxscore_audited_total"]
    assert agg["official_display_totals"]["points"] == chase_pts["official_display_total"]

    # No-arg in-memory REGULAR compatibility (test_req293 contract)
    compat_ss = [
        {"person_uid": "PERS-COMPAT", "season": "2023-2024", "match_type": "REGULAR", "organization_id": SZ_ORG, "games_played": 30, "season_totals": {"points_total": 300, "rebounds_total": 100, "assists_total": 50, "tpm_total": 30, "steals_total": 20, "blocks_total": 10}},
        {"person_uid": "PERS-COMPAT", "season": "2023-2024", "match_type": "PLAYOFF", "organization_id": SZ_ORG, "games_played": 5, "season_totals": {"points_total": 60, "rebounds_total": 20, "assists_total": 10, "tpm_total": 6, "steals_total": 4, "blocks_total": 2}},
    ]
    compat_res = aggregate_career_totals_dedup(
        compat_ss, [],
        person_uid="PERS-COMPAT", target_season="2026-2027", cutoff_date="2026-12-30",
    )
    assert compat_res["before_totals"]["points"] == 300, f"No-arg REGULAR compat broken: {compat_res}"


def test_eng299_e3_part_b_relegation_3stage_isolation(tmp_path: Path) -> None:
    norm_fn = getattr(hmb_mod, "normalize_match_type", None)
    assert callable(norm_fn), "ENG-299-E3 requires historical_mount_bridge.normalize_match_type"
    assert norm_fn("RELEGATION") == "RELEGATION"
    assert norm_fn("保级赛") == "RELEGATION"
    assert norm_fn("保级附加赛") == "RELEGATION"
    assert norm_fn("PLAYOFF") == "PLAYOFF"
    assert norm_fn("REGULAR") == "REGULAR"

    runtime_dir = tmp_path / "runtime"
    hist_cur, _, _ = _build_synthetic_history_db_v299(
        runtime_dir,
        tag="hist-releg",
        matches=[
            {"game_id": "H-1997-REG", "season": "1997-1998", "match_type": "REGULAR", "date": "1997-12-01"},
            {"game_id": "H-1997-REL", "season": "1997-1998", "match_type": "RELEGATION", "date": "1998-03-10"},
        ],
        person_links=[
            {"provider_player_id": "PID-REL-01", "historical_name": "保级名宿", "person_uid": "PERS-REL-01", "link_status": "LINK_APPROVED_HUMAN"},
        ],
        boxscore_rollup=[
            {"provider_player_id": "PID-REL-01", "player_name": "保级名宿", "season": "1997-1998", "match_type": "REGULAR", "organization_id": GD_ORG, "games_played": 22, "points_total": 1000, "rebounds_total": 300, "assists_total": 150, "tpm_total": 100, "steals_total": 50, "blocks_total": 20},
            {"provider_player_id": "PID-REL-01", "player_name": "保级名宿", "season": "1997-1998", "match_type": "PLAYOFF", "organization_id": GD_ORG, "games_played": 6, "points_total": 200, "rebounds_total": 60, "assists_total": 30, "tpm_total": 20, "steals_total": 10, "blocks_total": 5},
            {"provider_player_id": "PID-REL-01", "player_name": "保级名宿", "season": "1997-1998", "match_type": "RELEGATION", "organization_id": GD_ORG, "games_played": 4, "points_total": 80, "rebounds_total": 24, "assists_total": 12, "tpm_total": 8, "steals_total": 4, "blocks_total": 2},
        ],
    )
    proj = build_historical_archive_projection(history_snapshot_dir=hist_cur)
    assert proj["mounted"] is True
    assert proj.get("has_relegation_patch") is True
    assert int(proj.get("relegation_rows_count") or 0) >= 1
    cold_entry = proj["league_cold_totals"]["players_by_uid"]["PERS-REL-01"]
    assert cold_entry["regular_totals"]["points"] == 1000
    assert cold_entry["playoff_totals"]["points"] == 200
    assert cold_entry["relegation_totals"]["points"] == 80
    assert cold_entry["points"] == 1280

    ds = _make_minimal_dataset(
        organizations=[{"organization_id": GD_ORG, "canonical_name": "广东宏远", "org_type": "CLUB"}],
        persons=[{"person_uid": "PERS-REL-01", "canonical_name": "保级名宿", "primary_organization_id": GD_ORG}],
        roster_ledger=[{"person_uid": "PERS-REL-01", "organization_id": GD_ORG, "season": "2026-2027", "status": "ACTIVE"}],
        match_results=[], game_logs=[], season_stats=[],
        materialized_analytics={"historical_archive_projection": proj},
    )
    chase_all = compute_alltime_league_leaderboard_chase(ds, person_uid="PERS-REL-01", career_scope="ALL")
    chase_reg = compute_alltime_league_leaderboard_chase(ds, person_uid="PERS-REL-01", career_scope="REGULAR")
    chase_po = compute_alltime_league_leaderboard_chase(ds, person_uid="PERS-REL-01", career_scope="PLAYOFFS")

    pts_all = next(e for e in chase_all["metrics"] if e["metric"] == "points")
    pts_reg = next(e for e in chase_reg["metrics"] if e["metric"] == "points")
    pts_po = next(e for e in chase_po["metrics"] if e["metric"] == "points")

    assert pts_all["boxscore_audited_total"] == 1280, f"ALL must equal REGULAR+PLAYOFF+RELEGATION (1280), got {pts_all}"
    assert pts_reg["boxscore_audited_total"] == 1000, f"REGULAR contaminated by RELEGATION! Got {pts_reg}"
    assert pts_po["boxscore_audited_total"] == 200, f"PLAYOFFS must equal PLAYOFF only (200), got {pts_po}"
    assert pts_all.get("relegation_patch_present") is True
    assert "保级" in str(pts_all.get("coverage_scope_note_zh") or ""), f"Dynamic scope note missing relegation info: {pts_all}"
    assert "保级" in str(pts_reg.get("coverage_scope_note_zh") or ""), f"REGULAR scope note missing relegation isolation note: {pts_reg}"

    agg_reg = aggregate_career_totals_dedup(
        [], [], person_uid="PERS-REL-01", target_season="2026-2027", cutoff_date="2026-12-30",
        career_scope="REGULAR", dataset=ds,
    )
    assert agg_reg["boxscore_audited_totals"]["points"] == 1000
    assert agg_reg["relegation_totals"]["points"] == 80


def test_eng299_e3_part_c_80card_milestone_transition_table(tmp_path: Path) -> None:
    # 1. Default 167-case golden dataset includes card_transition_table & >= 80 league cards
    res_full = evaluate_milestone_parity_suite()
    assert res_full["passed"] is True
    assert isinstance(res_full.get("card_transition_table"), list) and len(res_full["card_transition_table"]) == 167
    league_rows = res_full.get("league_card_transition_table")
    assert isinstance(league_rows, list) and len(league_rows) >= 80
    assert isinstance(res_full.get("card_transition_summary"), Mapping)

    # 2. Synthetic 80-card ALL_TIME fixture checking before/after transitions
    cases_80: List[Dict[str, Any]] = []
    cal_rows: List[Dict[str, Any]] = []
    for idx in range(1, 81):
        uid = f"PERS-L80-{idx:03d}"
        if idx <= 8:
            # Calibration resolves a -1 drift -> DRIFT_WITHIN_2 -> EXACT
            box_tot, exp_tot = 5000 + idx, 5001 + idx
            cal_rows.append({
                "person_uid": uid, "player_name": f"榜单球员{idx:02d}", "scope": "ALL",
                "metric": "points", "delta": 1, "status": "CONFIRMED", "note_zh": "补记1分",
            })
        else:
            box_tot = exp_tot = 5000 + idx
        cases_80.append({
            "case_id": f"L80-{idx:03d}",
            "poster_id": f"POSTER-{(idx - 1) // 8 + 1:02d}",
            "poster_date": "2026-12-20",
            "match_label": "测试榜单",
            "person_uid": uid,
            "provider_player_id": f"PID80-{idx:03d}",
            "player_name": f"榜单球员{idx:02d}",
            "organization_id": GD_ORG,
            "scope": "ALL",
            "metric": "points",
            "board_kind": "ALL_TIME",
            "boxscore_audited_total": box_tot,
            "expected_official_total": exp_tot,
            "expected_tie_semantics": "BREAK_TIE_SOLE",
            "expected_target_rank": 2,
            "expected_gap_to_next": 1,
            "poster_claimed_rank": 2,
            "poster_claimed_gap": 1,
            "poster_classification": "EXACT",
            "board_context": [
                [exp_tot + 10, "PERS-HIST-TOP", "榜首名宿", GD_ORG, True],
                [exp_tot, "PERS-HIST-TIED", "并列名宿", GD_ORG, True],
                [exp_tot, uid, f"榜单球员{idx:02d}", GD_ORG, False],
                [exp_tot - 10, "PERS-HIST-3RD", "第三名宿", GD_ORG, True],
            ],
        })
    g_path = tmp_path / "golden_80.json"
    c_path = tmp_path / "cal_80.jsonl"
    _write_json(g_path, {"schema": "cba-kb.milestone-golden.v1", "total_cases": 80, "cases": cases_80})
    _write_jsonl(c_path, cal_rows)

    res_80 = evaluate_milestone_parity_suite(calibration_ledger_path=c_path, golden_dataset_path=g_path)
    assert res_80["passed"] is True
    tbl = res_80.get("card_transition_table") or []
    ltbl = res_80.get("league_card_transition_table") or []
    assert len(tbl) == 80 and len(ltbl) == 80
    for row in ltbl[:3]:
        for req_k in ("case_id", "before_status", "after_status", "transition", "before_total", "after_total", "status_changed", "improved", "regressed"):
            assert req_k in row, f"Transition table row missing key {req_k}: {row}"
    summ = res_80["card_transition_summary"]
    assert summ["league_ranking_cards"] == 80
    assert summ["improved_count"] == 8
    assert summ["regressed_count"] == 0


# ---------------------------------------------------------------------------
# ENG-299-E4: 5th Read-Only Tactical SQLite Mount, Short-Circuit, Zero Bloat & Unavailable
# ---------------------------------------------------------------------------

def test_eng299_e4_5th_tactical_sqlite_mount_short_circuit_zero_bloat_and_unavailable(tmp_path: Path) -> None:
    assert "tactical_snapshot_dir" in inspect.signature(refresh_instance_shards).parameters, (
        "ENG-299-E4 requires tactical_snapshot_dir parameter on refresh_instance_shards"
    )
    tact_mod = _require_module("cba_kb.refresh_stages.cbamatch_tactical_mount")
    for fn_name in (
        "discover_approved_tactical_dir",
        "open_tactical_sqlite_ro",
        "probe_approved_tactical_mount",
        "tactical_mount_matches_published",
    ):
        assert callable(getattr(tact_mod, fn_name, None)), f"cbamatch_tactical_mount missing {fn_name}"

    runtime_dir = tmp_path / "runtime"
    tact_cur, tact_db, tact_man_path, tact_man_sha = _build_synthetic_tactical_db(
        runtime_dir,
        matches=[
            {"game_id": "CBA-299-001", "season": "2026-2027", "game_date": "2026-12-20", "home_org_id": GS_ORG, "away_org_id": JL_ORG, "home_score": 100, "away_score": 90, "data_status": "AVAILABLE"},
        ],
        team_metrics=[
            {"game_id": "CBA-299-001", "season": "2026-2027", "game_date": "2026-12-20", "organization_id": GS_ORG, "team_name": "广厦（浙江浙商证券）", "side": "home", "fast_break_points": 18, "painted_area_points": 46, "second_attack": 14, "turnovers_points": 20, "attack_ratio": 115.2, "defend_ratio": 102.4, "real_ratio": 58.1, "valid_ratio": 54.3, "offensive_rebound_ratio": 31.0, "defensive_rebound_ratio": 73.5, "assists_turnover": 1.85, "lead_time_seconds": 2100},
            {"game_id": "CBA-299-001", "season": "2026-2027", "game_date": "2026-12-20", "organization_id": JL_ORG, "team_name": "吉林（长白山恩都里）", "side": "away", "fast_break_points": 10, "painted_area_points": 38, "second_attack": 8, "turnovers_points": 12, "attack_ratio": 102.4, "defend_ratio": 115.2, "real_ratio": 51.0, "valid_ratio": 47.2, "offensive_rebound_ratio": 26.5, "defensive_rebound_ratio": 69.0, "assists_turnover": 1.25, "lead_time_seconds": 540},
        ],
        score_process=[
            {"game_id": "CBA-299-001", "minute": 12, "lead_score": 4, "home_score": 26, "away_score": 22, "period": 1, "period_label": "Q1"},
            {"game_id": "CBA-299-001", "minute": 24, "lead_score": 12, "home_score": 54, "away_score": 42, "period": 2, "period_label": "Q2"},
            {"game_id": "CBA-299-001", "minute": 48, "lead_score": 10, "home_score": 100, "away_score": 90, "period": 4, "period_label": "Q4"},
        ],
    )

    # Confirm read-only SQLite mount rejects writes (?mode=ro&immutable=1)
    conn = tact_mod.open_tactical_sqlite_ro(tact_db)
    try:
        wrote = False
        try:
            conn.execute("CREATE TABLE _must_fail (x INT)")
            wrote = True
        except sqlite3.OperationalError:
            wrote = False
        assert not wrote, "Tactical SQLite must be opened strictly read-only (?mode=ro&immutable=1)"
    finally:
        conn.close()

    gs_players = [(f"PERS-GS-299-0{i}", f"广厦队员{i}") for i in range(1, 6)]
    jl_players = [(f"PERS-JL-299-0{i}", f"吉林队员{i}") for i in range(1, 6)]
    persons = [
        {"person_uid": u, "canonical_name": n, "primary_organization_id": GS_ORG, "current_club": "浙江广厦"}
        for u, n in gs_players
    ] + [
        {"person_uid": u, "canonical_name": n, "primary_organization_id": JL_ORG, "current_club": "吉林东北虎"}
        for u, n in jl_players
    ]
    matches = [
        {"game_id": "CBA-299-001", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-20", "status": "FINAL", "home_org_id": GS_ORG, "away_org_id": JL_ORG, "home_team_name": "广厦（浙江浙商证券）", "away_team_name": "吉林（长白山恩都里）", "home_score": 100, "away_score": 90},
        {"game_id": "CBA-299-ABSENT", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-22", "status": "FINAL", "home_org_id": GS_ORG, "away_org_id": JL_ORG, "home_team_name": "广厦（浙江浙商证券）", "away_team_name": "吉林（长白山恩都里）", "home_score": 95, "away_score": 88},
    ]
    logs = _mk_5v5_logs(
        gid="CBA-299-001", gdate="2026-12-20", season="2026-2027",
        home_oid=GS_ORG, away_oid=JL_ORG, home_players=gs_players, away_players=jl_players,
        home_pts=[25, 20, 20, 15, 20], away_pts=[20, 20, 18, 17, 15],
    ) + _mk_5v5_logs(
        gid="CBA-299-ABSENT", gdate="2026-12-22", season="2026-2027",
        home_oid=GS_ORG, away_oid=JL_ORG, home_players=gs_players, away_players=jl_players,
        home_pts=[22, 20, 18, 18, 17], away_pts=[20, 18, 18, 16, 16],
    )
    snap_dir = _build_hot_snapshot_v299(
        tmp_path / "snap" / "snapshots" / "batch-20261229-299",
        batch_id="batch-20261229-299",
        observed_until="2026-12-29",
        matches=matches, game_logs=logs, season_stats=[], persons=persons,
    )

    out_with = tmp_path / "out_with_tactical"
    out_without = tmp_path / "out_without_tactical"
    rec_with = refresh_instance_shards(snap_dir, out_with, tactical_snapshot_dir=tact_cur)
    rec_without = refresh_instance_shards(snap_dir, out_without)

    assert rec_with["semantic_invariants_passed"] is True
    assert int(rec_with["semantic_invariant_violations"]) == 0
    assert rec_with.get("tactical_archive_mounted") is True
    assert rec_with.get("tactical_manifest_sha256") == tact_man_sha
    assert rec_without.get("tactical_archive_mounted") is False

    # 0 .sqlite3 in shards/*.tar.gz and 0 tactical bloat into shared_core.tar.gz
    shards_with = out_with / "shards"
    shards_without = out_without / "shards"
    shared_with_bytes = 0
    shared_without_bytes = 0
    for tgz in sorted(shards_with.glob("*.tar.gz")):
        with tarfile.open(tgz, "r:gz") as tf:
            names = tf.getnames()
            assert not any(n.endswith(".sqlite3") for n in names), f".sqlite3 packed into {tgz.name}"
            if tgz.name == "shared_core.tar.gz":
                for m in tf.getmembers():
                    if m.isfile():
                        shared_with_bytes += int(m.size)
                        if m.name.endswith("materialized_analytics_v1.json"):
                            raw_ma = tf.extractfile(m).read().decode("utf-8")
                            assert "tactical_score_process" not in raw_ma
                            assert "tactical_attribution" not in raw_ma
    with tarfile.open(shards_without / "shared_core.tar.gz", "r:gz") as tf:
        for m in tf.getmembers():
            if m.isfile():
                shared_without_bytes += int(m.size)
    assert shared_with_bytes == shared_without_bytes, (
        f"Tactical mount bloated shared_core.tar.gz! with={shared_with_bytes} vs without={shared_without_bytes}"
    )

    # Same-batch short-circuit hits < 1.5s, and invalidates when tactical_manifest.json changes
    t0 = time.monotonic()
    sc_hit = check_unchanged_batch_short_circuit(
        snap_dir, out_with,
        current_engine_version=cba_kb.__version__,
        tactical_snapshot_dir=tact_cur,
    )
    elapsed = time.monotonic() - t0
    assert sc_hit is not None and sc_hit.get("noop_business_short_circuit") is True
    assert elapsed < 1.5, f"Short-circuit too slow: {elapsed:.2f}s"

    man_doc = json.loads(tact_man_path.read_text(encoding="utf-8"))
    man_doc["version_tag"] = "v2-mutated"
    _write_json(tact_man_path, man_doc)
    sc_miss = check_unchanged_batch_short_circuit(
        snap_dir, out_with,
        current_engine_version=cba_kb.__version__,
        tactical_snapshot_dir=tact_cur,
    )
    assert sc_miss is None, "Short-circuit failed to invalidate after tactical_manifest.json changed!"

    # Graceful UNAVAILABLE when game is absent from tactical DB (basic boxscore still works!)
    ds_with = KnowledgeDataset.from_sharded_dir(shards_with)
    dos_abs = ds_with.call_tool("get_game_dossier", {"game_id": "CBA-299-ABSENT"}, _PUB_AUTH)
    assert dos_abs.get("found") is True or dos_abs.get("game_id") == "CBA-299-ABSENT"
    assert (dos_abs.get("tactical_attribution") or {}).get("tactical_status") == "UNAVAILABLE"
    assert (dos_abs.get("score_flow_analysis") or {}).get("tactical_status") == "UNAVAILABLE"

    # Graceful UNAVAILABLE when tactical DB is not mounted at all
    ds_without = KnowledgeDataset.from_sharded_dir(shards_without)
    dos_no_db = ds_without.call_tool("get_game_dossier", {"game_id": "CBA-299-001"}, _PUB_AUTH)
    assert dos_no_db.get("found") is True or dos_no_db.get("game_id") == "CBA-299-001"
    assert (dos_no_db.get("tactical_attribution") or {}).get("tactical_status") == "UNAVAILABLE"


# ---------------------------------------------------------------------------
# ENG-299-E4: Tactical Attribution, Diffs, Overlap Warning, Forfeit, Score Flow (48m + OT) & AFU
# ---------------------------------------------------------------------------

def test_eng299_e4_tactical_attribution_diffs_overlap_forfeit_score_flow_ot_and_afu(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _require_module("cba_kb.mcp_domains.tactical_attribution_and_runs")

    # Build 5 prior games + target regulation comeback game + OT game + forfeit game
    tact_matches: List[Dict[str, Any]] = []
    tact_metrics: List[Dict[str, Any]] = []
    for i in range(1, 6):
        gid = f"CBA-PRIOR-{i:02d}"
        gdate = f"2026-12-{i:02d}"
        tact_matches.append({
            "game_id": gid, "season": "2026-2027", "game_date": gdate,
            "home_org_id": GS_ORG, "away_org_id": JL_ORG, "home_score": 98, "away_score": 92,
        })
        tact_metrics.append({
            "game_id": gid, "season": "2026-2027", "game_date": gdate,
            "organization_id": GS_ORG, "team_name": "广厦（浙江浙商证券）", "side": "home",
            "fast_break_points": 12.0, "painted_area_points": 40.0, "second_attack": 10.0, "turnovers_points": 14.0,
            "attack_ratio": 110.0, "defend_ratio": 104.0, "real_ratio": 55.0, "valid_ratio": 51.0,
            "offensive_rebound_ratio": 28.0, "defensive_rebound_ratio": 71.0, "assists_turnover": 1.6, "lead_time_seconds": 1600.0,
        })
        tact_metrics.append({
            "game_id": gid, "season": "2026-2027", "game_date": gdate,
            "organization_id": JL_ORG, "team_name": "吉林（长白山恩都里）", "side": "away",
            "fast_break_points": 10.0, "painted_area_points": 36.0, "second_attack": 8.0, "turnovers_points": 12.0,
            "attack_ratio": 104.0, "defend_ratio": 110.0, "real_ratio": 50.0, "valid_ratio": 47.0,
            "offensive_rebound_ratio": 25.0, "defensive_rebound_ratio": 69.0, "assists_turnover": 1.3, "lead_time_seconds": 900.0,
        })

    # Target regulation comeback game: 广厦 106 - 98 吉林 (+8), overcoming a 12-pt deficit
    tact_matches.append({
        "game_id": "CBA-TACT-001", "season": "2026-2027", "game_date": "2026-12-20",
        "home_org_id": GS_ORG, "away_org_id": JL_ORG, "home_score": 106, "away_score": 98, "data_status": "AVAILABLE",
    })
    tact_metrics.extend([
        {
            "game_id": "CBA-TACT-001", "season": "2026-2027", "game_date": "2026-12-20",
            "organization_id": GS_ORG, "team_name": "广厦（浙江浙商证券）", "side": "home",
            "fast_break_points": 20.0, "painted_area_points": 50.0, "second_attack": 16.0, "turnovers_points": 22.0,
            "attack_ratio": 118.0, "defend_ratio": 106.0, "real_ratio": 60.0, "valid_ratio": 56.0,
            "offensive_rebound_ratio": 34.0, "defensive_rebound_ratio": 75.0, "assists_turnover": 2.1, "lead_time_seconds": 1500.0,
        },
        {
            "game_id": "CBA-TACT-001", "season": "2026-2027", "game_date": "2026-12-20",
            "organization_id": JL_ORG, "team_name": "吉林（长白山恩都里）", "side": "away",
            "fast_break_points": 11.0, "painted_area_points": 38.0, "second_attack": 9.0, "turnovers_points": 12.0,
            "attack_ratio": 106.0, "defend_ratio": 118.0, "real_ratio": 52.0, "valid_ratio": 48.0,
            "offensive_rebound_ratio": 25.0, "defensive_rebound_ratio": 66.0, "assists_turnover": 1.2, "lead_time_seconds": 1140.0,
        },
    ])

    # OT game (minute > 48, multiple >= 8 swings + ties)
    tact_matches.append({
        "game_id": "CBA-TACT-OT", "season": "2026-2027", "game_date": "2026-12-22",
        "home_org_id": GS_ORG, "away_org_id": JL_ORG, "home_score": 118, "away_score": 110, "data_status": "AVAILABLE",
    })
    tact_metrics.extend([
        {"game_id": "CBA-TACT-OT", "season": "2026-2027", "game_date": "2026-12-22", "organization_id": GS_ORG, "team_name": "广厦（浙江浙商证券）", "side": "home", "fast_break_points": 16.0, "painted_area_points": 44.0, "second_attack": 12.0, "turnovers_points": 15.0, "attack_ratio": 112.0, "defend_ratio": 105.0, "real_ratio": 57.0, "valid_ratio": 53.0, "offensive_rebound_ratio": 30.0, "defensive_rebound_ratio": 72.0, "assists_turnover": 1.7, "lead_time_seconds": 1800.0},
        {"game_id": "CBA-TACT-OT", "season": "2026-2027", "game_date": "2026-12-22", "organization_id": JL_ORG, "team_name": "吉林（长白山恩都里）", "side": "away", "fast_break_points": 12.0, "painted_area_points": 40.0, "second_attack": 10.0, "turnovers_points": 13.0, "attack_ratio": 105.0, "defend_ratio": 112.0, "real_ratio": 53.0, "valid_ratio": 49.0, "offensive_rebound_ratio": 28.0, "defensive_rebound_ratio": 70.0, "assists_turnover": 1.4, "lead_time_seconds": 1200.0},
    ])

    # Forfeit / non-final game -> ALL metrics MUST be None!
    tact_matches.append({
        "game_id": "CBA-TACT-FORFEIT", "season": "2026-2027", "game_date": "2026-12-24",
        "home_org_id": GS_ORG, "away_org_id": JL_ORG, "home_score": 20, "away_score": 0, "data_status": "FORFEIT_OR_NON_FINAL_NO_STATS",
    })
    tact_metrics.extend([
        {"game_id": "CBA-TACT-FORFEIT", "season": "2026-2027", "game_date": "2026-12-24", "organization_id": GS_ORG, "team_name": "广厦（浙江浙商证券）", "side": "home", "data_status": "FORFEIT_OR_NON_FINAL_NO_STATS", "fast_break_points": 0.0, "painted_area_points": 0.0},
        {"game_id": "CBA-TACT-FORFEIT", "season": "2026-2027", "game_date": "2026-12-24", "organization_id": JL_ORG, "team_name": "吉林（长白山恩都里）", "side": "away", "data_status": "FORFEIT_OR_NON_FINAL_NO_STATS", "fast_break_points": 0.0, "painted_area_points": 0.0},
    ])

    score_process = [
        # CBA-TACT-001 (virtual anchor minute=0, lead_score=0 injected automatically!)
        {"game_id": "CBA-TACT-001", "minute": 6, "lead_score": -4, "home_score": 10, "away_score": 14, "period": 1, "period_label": "Q1"},
        {"game_id": "CBA-TACT-001", "minute": 16, "lead_score": -12, "home_score": 28, "away_score": 40, "period": 2, "period_label": "Q2"},
        {"game_id": "CBA-TACT-001", "minute": 24, "lead_score": 0, "home_score": 50, "away_score": 50, "period": 2, "period_label": "Q2"},
        {"game_id": "CBA-TACT-001", "minute": 28, "lead_score": 2, "home_score": 60, "away_score": 58, "period": 3, "period_label": "Q3"},
        {"game_id": "CBA-TACT-001", "minute": 36, "lead_score": 12, "home_score": 82, "away_score": 70, "period": 3, "period_label": "Q3"},
        {"game_id": "CBA-TACT-001", "minute": 42, "lead_score": 4, "home_score": 90, "away_score": 86, "period": 4, "period_label": "Q4"},
        {"game_id": "CBA-TACT-001", "minute": 48, "lead_score": 8, "home_score": 106, "away_score": 98, "period": 4, "period_label": "Q4"},
        # CBA-TACT-OT (minute > 48 with 4 unidirectional >= 8 swings -> Top 3 selected deterministically)
        {"game_id": "CBA-TACT-OT", "minute": 12, "lead_score": 10, "home_score": 30, "away_score": 20, "period": 1, "period_label": "Q1"},
        {"game_id": "CBA-TACT-OT", "minute": 24, "lead_score": 0, "home_score": 52, "away_score": 52, "period": 2, "period_label": "Q2"},
        {"game_id": "CBA-TACT-OT", "minute": 36, "lead_score": -9, "home_score": 72, "away_score": 81, "period": 3, "period_label": "Q3"},
        {"game_id": "CBA-TACT-OT", "minute": 48, "lead_score": 0, "home_score": 102, "away_score": 102, "period": 4, "period_label": "Q4"},
        {"game_id": "CBA-TACT-OT", "minute": 53, "lead_score": 8, "home_score": 118, "away_score": 110, "period": 5, "period_label": "OT1"},
    ]

    tact_cur, _, _, _ = _build_synthetic_tactical_db(
        tmp_path / "runtime",
        matches=tact_matches, team_metrics=tact_metrics, score_process=score_process,
    )
    monkeypatch.setenv("CBA_KB_APPROVED_TACTICAL_DIR", str(tact_cur))

    orgs = [
        {
            "organization_id": GS_ORG, "canonical_name": "浙江广厦", "short_name": "广厦",
            "competition_name": "广厦（浙江浙商证券）", "display_competition_name": "浙江方兴渡",
            "corporate_name": "浙江广厦篮球俱乐部", "short_tag": "广厦",
            "org_type": "CLUB", "aliases": ["广厦", "浙江浙商证券", "浙江方兴渡"],
        },
        {
            "organization_id": JL_ORG, "canonical_name": "吉林东北虎", "short_name": "吉林",
            "competition_name": "吉林（长白山恩都里）", "display_competition_name": "九台农商银行",
            "corporate_name": "吉林东北虎篮球俱乐部", "short_tag": "吉林",
            "org_type": "CLUB", "aliases": ["吉林", "长白山恩都里", "九台农商银行"],
        },
    ]
    matches = [
        {"game_id": "CBA-TACT-001", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-20", "status": "FINAL", "home_org_id": GS_ORG, "away_org_id": JL_ORG, "home_team_name": "广厦（浙江浙商证券）", "away_team_name": "吉林（长白山恩都里）", "home_score": 106, "away_score": 98},
        {"game_id": "CBA-TACT-OT", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-22", "status": "FINAL", "home_org_id": GS_ORG, "away_org_id": JL_ORG, "home_team_name": "广厦（浙江浙商证券）", "away_team_name": "吉林（长白山恩都里）", "home_score": 118, "away_score": 110},
        {"game_id": "CBA-TACT-FORFEIT", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-24", "status": "FINAL", "home_org_id": GS_ORG, "away_org_id": JL_ORG, "home_team_name": "广厦（浙江浙商证券）", "away_team_name": "吉林（长白山恩都里）", "home_score": 20, "away_score": 0},
    ]
    ds = _make_minimal_dataset(
        organizations=orgs, persons=[], roster_ledger=[],
        match_results=matches, game_logs=[], season_stats=[],
    )

    # 1. get_game_dossier on 48-min regulation comeback game
    dos = ds.call_tool("get_game_dossier", {"game_id": "CBA-TACT-001"}, _PUB_AUTH)
    ta = dos.get("tactical_attribution") or {}
    sf = dos.get("score_flow_analysis") or {}
    assert ta.get("tactical_status") == "AVAILABLE", f"Expected AVAILABLE tactical_attribution, got {ta}"
    assert ta.get("non_additive_overlap_warning") is True
    assert bool(ta.get("non_additive_overlap_warning_zh"))

    # Verify >= 4 core team advanced metrics, diffs, vs_last5_delta, vs_season_avg_delta
    hma = ta.get("home_minus_away") or {}
    assert hma["fast_break_points"] == 9.0
    assert hma["painted_area_points"] == 12.0
    assert hma["second_attack"] == 7.0
    assert hma["turnovers_points"] == 10.0
    home_v5 = (ta.get("home") or {}).get("vs_last5_delta") or {}
    home_vs = (ta.get("home") or {}).get("vs_season_avg_delta") or {}
    assert home_v5["fast_break_points"] == 8.0  # 20.0 - 12.0
    assert home_vs["painted_area_points"] == 10.0  # 50.0 - 40.0

    # Verify score_flow_analysis
    assert sf.get("tactical_status") == "AVAILABLE"
    assert sf.get("virtual_anchor") == {"minute": 0, "lead_score": 0}
    assert sf.get("end_lead_score") == 8
    assert sf.get("expected_final_margin") == 8
    assert sf.get("end_point_aligned") is True
    assert sf.get("max_home_lead") == 12
    assert sf.get("max_away_lead") == 12
    assert sf.get("winner_max_deficit_overcome") == 12
    assert int(sf.get("ties") or 0) >= 1
    assert int(sf.get("lead_changes") or 0) >= 1
    swings = sf.get("net_margin_swings") or []
    assert 1 <= len(swings) <= 3
    assert all(int(s["net_swing_points"]) >= 8 for s in swings)
    assert swings[0]["net_swing_points"] >= swings[-1]["net_swing_points"]
    assert all(s.get("swing_granularity") == "MINUTE_LEVEL_NET_MARGIN_SWING" for s in swings)

    # Verify tactical AFUs carry dual-name / 3-state aliases
    afus = dos.get("atomic_fact_units") or []
    tact_afus = [u for u in afus if str(u.get("metric_family") or "").startswith("tactical_")]
    assert len(tact_afus) >= 2, f"Missing tactical AFUs in get_game_dossier: {[u.get('metric_family') for u in afus]}"
    gs_afu = next((u for u in tact_afus if u.get("entity_id") == GS_ORG), None)
    assert gs_afu is not None, f"Missing home tactical AFU for {GS_ORG}"
    aliases_blob = " ".join(
        list(gs_afu.get("team_name_aliases") or ())
        + list(gs_afu.get("entity_aliases") or ())
        + list(gs_afu.get("accepted_variants_zh") or ())
    )
    assert "广厦" in aliases_blob and "浙江浙商证券" in aliases_blob and "浙江广厦" in aliases_blob, (
        f"Tactical AFU missing dual-name/3-state aliases: {gs_afu}"
    )

    # 2. OT game (minute > 48 + Top 3 deterministic cap)
    dos_ot = ds.call_tool("get_game_dossier", {"game_id": "CBA-TACT-OT"}, _PUB_AUTH)
    sf_ot = dos_ot.get("score_flow_analysis") or {}
    assert sf_ot.get("is_overtime") is True
    assert int(sf_ot.get("final_minute") or 0) > 48
    assert sf_ot.get("end_point_aligned") is True
    ot_swings = sf_ot.get("net_margin_swings") or []
    assert len(ot_swings) == 3, f"Expected Top 3 net_margin_swings cap, got {len(ot_swings)}: {ot_swings}"
    assert all(int(s["net_swing_points"]) >= 8 for s in ot_swings)

    # 3. FORFEIT_OR_NON_FINAL_NO_STATS -> ALL 12 metrics & diffs MUST be None
    dos_ff = ds.call_tool("get_game_dossier", {"game_id": "CBA-TACT-FORFEIT"}, _PUB_AUTH)
    ta_ff = dos_ff.get("tactical_attribution") or {}
    assert ta_ff.get("data_status") == "FORFEIT_OR_NON_FINAL_NO_STATS"
    for k in _TACTICAL_METRIC_KEYS:
        assert ((ta_ff.get("home") or {}).get("metrics") or {}).get(k) is None, f"Forfeit home {k} must be None"
        assert ((ta_ff.get("away") or {}).get("metrics") or {}).get(k) is None, f"Forfeit away {k} must be None"
        assert (ta_ff.get("home_minus_away") or {}).get(k) is None, f"Forfeit diff {k} must be None"

    # 4. query_stats_and_games(mode="tactical_game_attribution" | "team_tactical_profile")
    q_att = ds.call_tool(
        "query_stats_and_games",
        {"mode": "tactical_game_attribution", "game_id": "CBA-TACT-001"},
        _PUB_AUTH,
    )
    assert q_att.get("tactical_status") == "AVAILABLE"
    assert q_att.get("non_additive_overlap_warning") is True
    assert (q_att.get("tactical_attribution") or {}).get("home_minus_away", {}).get("fast_break_points") == 9.0
    assert (q_att.get("score_flow_analysis") or {}).get("winner_max_deficit_overcome") == 12

    q_prof = ds.call_tool(
        "query_stats_and_games",
        {"mode": "team_tactical_profile", "club": "浙江广厦", "season": "2026-2027", "window_games": 5},
        _PUB_AUTH,
    )
    assert q_prof.get("tactical_status") == "AVAILABLE"
    assert q_prof.get("non_additive_overlap_warning") is True
    assert int(q_prof.get("games_sampled") or 0) >= 5
    assert isinstance(q_prof.get("season_avg"), Mapping) and q_prof["season_avg"]["fast_break_points"] is not None
    assert isinstance(q_prof.get("last_n_avg"), Mapping) and q_prof["last_n_avg"]["painted_area_points"] is not None
    assert isinstance(q_prof.get("last_n_vs_season_delta"), Mapping)
