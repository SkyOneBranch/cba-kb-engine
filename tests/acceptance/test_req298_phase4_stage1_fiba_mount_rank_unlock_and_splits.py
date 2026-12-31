"""Acceptance tests for REQ-298 (ENG v2.9.8 · Phase 4 Stage 1).

Covers:
- ENG-298-E0/E1: Version >= 2.9.8, zero-behavior-change line-cap refactor (>= 120L headroom
                 on all 8 capped modules), exact file ceilings, T2 naming rules, 15-tool lock,
                 Wire Contract v3.6.0 (3,071B) freeze, v2.9.4 impl-version prefix locks, and
                 refresh_receipt.json shared_core capacity & stage timing telemetry.
- ENG-298-E2:    _SEASON_TOTAL_KEYS "tpm_total" + per-metric independent accumulation (never
                 wiping prior seasons on missing single metric), outer games_played fallback in
                 _aggregate_hot_metrics_by_uid (preserving 2025-2026 complete season_totals),
                 CONFIRMED_DISTINCT_RETIRED unlock out of poisoned_pids into PERS-HIST-* seats
                 (without inflating unmerged_max or shifting ranks), D3 split-ID merge into
                 single seat, and dual-track calibration cause_code/cause_explanation_zh passthrough.
- ENG-298-E3:    4th read-only SQLite mount fiba_national_index.sqlite3 (?mode=ro&immutable=1),
                 same-batch short-circuit fingerprint invalidation, 0 .sqlite3 in shards/*.tar.gz,
                 U16-U19/Senior/3x3 100% all-age parity across 4 tiers, and sourced 4-table +
                 unified_captures exposure.
- ENG-298-E4/E5: 20-team registration_summary (选秀 + 自行培养首次注册), situational_splits
                 (TS%/eFG% with None on missing FGA/FTA, home/away, win/loss, opponent H2H),
                 streaks, milestone_watchlist radar, scouting_watchlist_digest (confirmed vs
                 candidate separation, all-age parity), and dual-sponsor team AFU compatibility.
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
from cba_kb.mcp_domains.alltime_rank_and_calibration import (
    _aggregate_hot_metrics_by_uid,
    apply_dual_track_calibration,
    compute_alltime_league_leaderboard_chase,
    compute_franchise_leaderboard_chase_v2,
    lookup_career_calibration,
)
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.definitions import TIERED_TOOL_DEFINITIONS
from cba_kb.mcp_domains.four_factors_and_historical_context import aggregate_career_totals_dedup
from cba_kb.mcp_domains.news_signals_and_facts import build_game_atomic_fact_units
from cba_kb.mcp_domains.upstream_health import parse_pep440_version_tuple
from cba_kb.mcp_tools import KnowledgeDataset as FacadeKnowledgeDataset
from cba_kb.refresh_stages.historical_mount_bridge import (
    HISTORY_DB_FILENAME,
    HISTORY_MANIFEST_FILENAME,
    build_historical_archive_projection,
)
from cba_kb.refresh_stages.incremental_invariant_memo import INVARIANT_MEMO_IMPL_VERSION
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
XJ_ORG = "ORG-CBA-XINJIANG"
GS_ORG = "ORG-CBA-GUANGSHA"
JL_ORG = "ORG-CBA-JILIN"

_PUB_AUTH = AuthContext(
    effective_tier="public",
    client_kind="test-client",
    principal_masked="test:public",
    authenticated=True,
)
_ALL_TIERS = ("public", "club_media", "club_scout", "owner")


def _auth_for(tier: str) -> AuthContext:
    return AuthContext(
        effective_tier=tier,
        client_kind="test-client",
        principal_masked=f"test:{tier}",
        authenticated=True,
    )


def _require_module(dotted: str) -> Any:
    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as exc:
        raise AssertionError(f"Required REQ-298 module missing: {dotted} ({exc})") from exc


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


def _build_synthetic_history_db_v298(
    runtime_dir: Path,
    *,
    tag: str = "hist-298",
    matches: Sequence[Mapping[str, Any]] = (),
    boxscore_rollup: Sequence[Mapping[str, Any]] = (),
    person_links: Sequence[Mapping[str, Any]] = (),
    split_id_merges: Sequence[Mapping[str, Any]] = (),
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
        if split_id_merges:
            conn.execute(
                """
                CREATE TABLE historical_split_id_merges (
                    alias_provider_player_id TEXT PRIMARY KEY,
                    canonical_provider_player_id TEXT NOT NULL,
                    player_name TEXT,
                    merge_reason TEXT
                )
                """
            )
            for sm in split_id_merges:
                conn.execute(
                    "INSERT INTO historical_split_id_merges VALUES (?,?,?,?)",
                    (
                        sm["alias_provider_player_id"],
                        sm["canonical_provider_player_id"],
                        sm.get("player_name", ""),
                        sm.get("merge_reason", "D3_SPLIT_ID_MERGE"),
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


def _build_synthetic_fiba_db(
    runtime_dir: Path,
    *,
    tag: str = "fiba-298",
    version_bump: str = "v1",
) -> Tuple[Path, Path, Path, str]:
    fiba_root = runtime_dir / "approved_fiba_national" / tag
    fiba_root.mkdir(parents=True, exist_ok=True)
    db_path = fiba_root / "fiba_national_index.sqlite3"
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute(
            """
            CREATE TABLE fiba_matches (
                game_id TEXT PRIMARY KEY,
                competition_code TEXT,
                competition_name TEXT,
                age_group TEXT,
                format TEXT,
                gender TEXT,
                season_year TEXT,
                game_date TEXT,
                home_team_name TEXT,
                away_team_name TEXT,
                home_score INTEGER,
                away_score INTEGER,
                status TEXT DEFAULT 'FINAL',
                visibility TEXT DEFAULT 'public'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE fiba_player_boxscores (
                game_id TEXT,
                player_entity_id TEXT,
                person_uid TEXT,
                player_name TEXT,
                competition_code TEXT,
                age_group TEXT,
                format TEXT,
                season_year TEXT,
                game_date TEXT,
                team_name TEXT,
                minutes_played REAL,
                points INTEGER,
                rebounds INTEGER,
                assists INTEGER,
                three_point_made INTEGER,
                steals INTEGER,
                blocks INTEGER,
                visibility TEXT DEFAULT 'public'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE fiba_person_trajectories (
                trajectory_id TEXT PRIMARY KEY,
                person_uid TEXT,
                player_entity_id TEXT,
                player_name TEXT,
                age_group TEXT,
                format TEXT,
                competition_code TEXT,
                season_year TEXT,
                team_name TEXT,
                games_played INTEGER,
                ppg REAL,
                rpg REAL,
                apg REAL,
                link_confidence TEXT DEFAULT 'CONFIRMED',
                visibility TEXT DEFAULT 'public'
            )
            """
        )
        conn.executemany(
            "INSERT INTO fiba_matches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("FIBA-U16-2025-001", "FIBA_U16_ASIA", "FIBA U16亚洲杯", "U16", "5V5", "M", "2025", "2025-07-10", "中国U16男篮", "澳大利亚U16", 82, 79, "FINAL", "public"),
                ("FIBA-U19-2025-001", "FIBA_U19_WC", "FIBA U19男篮世界杯", "U19", "5V5", "M", "2025", "2025-07-02", "中国U19男篮", "法国U19", 74, 78, "FINAL", "public"),
                ("FIBA-SEN-2026-001", "FIBA_ASIA_CUP", "FIBA男篮亚洲杯", "SENIOR", "5V5", "M", "2026", "2026-08-15", "中国男篮", "日本男篮", 91, 83, "FINAL", "public"),
                ("FIBA-3X3-2026-001", "FIBA_3X3_WC", "FIBA三人篮球世界杯", "SENIOR", "3X3", "W", "2026", "2026-06-20", "中国三人女篮", "西班牙三人女篮", 21, 17, "FINAL", "public"),
            ],
        )
        conn.executemany(
            "INSERT INTO fiba_player_boxscores VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("FIBA-U16-2025-001", "FIBA-E-U16-01", "PERS-U16-STAR", "张博源", "FIBA_U16_ASIA", "U16", "5V5", "2025", "2025-07-10", "中国U16男篮", 31.0, 24, 7, 3, 4, 2, 1, "public"),
                ("FIBA-U19-2025-001", "FIBA-E-U19-01", "PERS-SZ-YOUNG", "王浩然", "FIBA_U19_WC", "U19", "5V5", "2025", "2025-07-02", "中国U19男篮", 29.5, 18, 6, 4, 2, 1, 1, "public"),
                ("FIBA-SEN-2026-001", "FIBA-E-SEN-01", "PERS-GD-298-01", "胡明轩", "FIBA_ASIA_CUP", "SENIOR", "5V5", "2026", "2026-08-15", "中国男篮", 30.0, 22, 4, 5, 4, 2, 0, "public"),
                ("FIBA-3X3-2026-001", "FIBA-E-3X3-01", "PERS-W3X3-01", "王丽丽", "FIBA_3X3_WC", "SENIOR", "3X3", "2026", "2026-06-20", "中国三人女篮", 10.0, 11, 5, 2, 3, 1, 0, "public"),
            ],
        )
        conn.executemany(
            "INSERT INTO fiba_person_trajectories VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("TRAJ-FIBA-U16-01", "PERS-U16-STAR", "FIBA-E-U16-01", "张博源", "U16", "5V5", "FIBA_U16_ASIA", "2025", "中国U16男篮", 6, 20.5, 6.2, 2.8, "CONFIRMED", "public"),
                ("TRAJ-FIBA-U19-01", "PERS-SZ-YOUNG", "FIBA-E-U19-01", "王浩然", "U19", "5V5", "FIBA_U19_WC", "2025", "中国U19男篮", 7, 15.4, 5.1, 3.0, "CONFIRMED", "public"),
                ("TRAJ-FIBA-SEN-01", "PERS-GD-298-01", "FIBA-E-SEN-01", "胡明轩", "SENIOR", "5V5", "FIBA_ASIA_CUP", "2026", "中国男篮", 5, 16.8, 3.4, 4.2, "CONFIRMED", "public"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    db_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    man = {
        "schema": "cba-kb.fiba-manifest.v1",
        "version_tag": version_bump,
        "sqlite_sha256": db_sha,
        "all_age_parity_verified": True,
        "age_group_match_counts": {"U16": 1, "U19": 1, "SENIOR": 2},
        "format_match_counts": {"5V5": 3, "3X3": 1},
    }
    man_path = fiba_root / "fiba_manifest.json"
    _write_json(man_path, man)
    man_sha = hashlib.sha256(man_path.read_bytes()).hexdigest()
    cur_link = runtime_dir / "approved_fiba_national" / "current"
    if cur_link.is_symlink() or cur_link.exists():
        cur_link.unlink()
    cur_link.symlink_to(fiba_root.name)
    return cur_link, db_path, man_path, man_sha


def _build_hot_snapshot_v298(
    snap_dir: Path,
    *,
    batch_id: str,
    observed_until: str,
    matches: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    season_stats: Sequence[Mapping[str, Any]],
    persons: Sequence[Mapping[str, Any]],
    calibration_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    include_sourced_4: bool = False,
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
            "registration_type": pr.get("registration_type", "自行培养首次注册"),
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
    if calibration_rows is not None:
        _write_jsonl(snap_dir / "data" / "career_calibration_ledger.jsonl", calibration_rows)
    if include_sourced_4:
        _write_jsonl(
            snap_dir / "data" / "foreigner_origins.jsonl",
            [
                {
                    "person_uid": "PERS-FOR-298-01",
                    "player_name": "萨林杰",
                    "nationality": "USA",
                    "previous_leagues": ["NBA (Boston Celtics)", "KBL (Anyang KGC)"],
                    "draft_info": "2012 NBA Draft Round 1 Pick 21",
                    "source_url": "https://www.cbaleague.com/foreigner_origins/sullinger",
                    "visibility": "public_safe",
                }
            ],
        )
        _write_jsonl(
            snap_dir / "data" / "retired_jerseys_sourced.jsonl",
            [
                {
                    "organization_id": SZ_ORG,
                    "jersey_number": "7",
                    "player_name": "张凯",
                    "retired_season": "2019-2020",
                    "source_url": "https://www.cbaleague.com/retired/sz-7",
                    "raw_sha256": "a" * 64,
                    "quote_span": "深圳新世纪退役张凯7号球衣",
                    "evidence_status": "CONFIRMED",
                    "visibility": "public_safe",
                }
            ],
        )
        _write_jsonl(
            snap_dir / "data" / "historical_head_coaches_sourced.jsonl",
            [
                {
                    "organization_id": GD_ORG,
                    "coach_name": "杜锋",
                    "tenure_seasons": "2013-2026",
                    "source_url": "https://www.cbaleague.com/coaches/gd-df",
                    "raw_sha256": "b" * 64,
                    "quote_span": "杜锋长期担任广东宏远主教练",
                    "evidence_status": "CONFIRMED",
                    "visibility": "public_safe",
                }
            ],
        )
        _write_jsonl(
            snap_dir / "data" / "person_relationships.jsonl",
            [
                {
                    "relationship_id": "REL-298-01",
                    "person_uid": "PERS-GD-298-01",
                    "related_person_name": "胡明轩父亲",
                    "relation_type": "FAMILY",
                    "source_type": "SELF_STATEMENT",
                    "source_url": "https://www.cbaleague.com/rel/hmx",
                    "visibility": "public_safe",
                }
            ],
        )
        _write_jsonl(
            snap_dir / "data" / "unified_captures.jsonl",
            [
                {
                    "capture_id": "CAP-298-01",
                    "person_uid": "PERS-GD-298-01",
                    "entity_name": "胡明轩",
                    "captured_at": "2026-12-28T10:00:00+08:00",
                    "summary_zh": "CBA官方赛后海报确认胡明轩生涯三分命中数突破里程碑",
                    "source_url": "https://www.cbaleague.com/captures/cap-298-01",
                    "visibility": "public_safe",
                }
            ],
        )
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
# ENG-298-E0 & E1: Governance, Version, Line Headroom (>= 120L), T2 & Telemetry
# ---------------------------------------------------------------------------

def test_eng298_e0_e1_governance_version_line_headroom_t2_contract_and_telemetry() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = str(pyproject["project"]["version"])
    assert proj_ver == cba_kb.__version__, f"Version mismatch: pyproject={proj_ver}, __init__={cba_kb.__version__}"
    assert parse_pep440_version_tuple(proj_ver) >= (2, 9, 8), f"Expected >= 2.9.8, got {proj_ver}"
    assert list(pyproject["project"].get("dependencies") or []) == [], "dependencies must remain empty"

    assert FacadeKnowledgeDataset is KnowledgeDataset
    assert len(TIERED_TOOL_DEFINITIONS) == 15, f"15-tool lock violated: {len(TIERED_TOOL_DEFINITIONS)}"
    assert INVARIANT_MEMO_IMPL_VERSION.startswith("v2.9.4"), f"v2.9.4 lock violated: {INVARIANT_MEMO_IMPL_VERSION}"
    assert MATERIALIZED_VIEWS_IMPL_VERSION.startswith("v2.9.4"), f"v2.9.4 lock violated: {MATERIALIZED_VIEWS_IMPL_VERSION}"

    raw_v36 = CONTRACT_V36_PATH.read_bytes()
    assert len(raw_v36) == 3071, f"Wire Contract v3.6.0 length changed: {len(raw_v36)}"
    assert hashlib.sha256(raw_v36).hexdigest() == CONTRACT_V36_SHA256

    fiba_mod = _require_module("cba_kb.refresh_stages.fiba_national_mount")
    splits_mod = _require_module("cba_kb.mcp_domains.situational_splits_and_scouting")
    for fn_name in (
        "discover_approved_fiba_dir",
        "probe_approved_fiba_mount",
        "open_fiba_sqlite_ro",
        "build_fiba_national_projection",
        "fiba_mount_matches_published",
    ):
        assert callable(getattr(fiba_mod, fn_name, None)), f"fiba_national_mount missing {fn_name}"
    for fn_name in (
        "compute_registration_summary",
        "compute_situational_splits",
        "compute_player_and_team_streaks",
        "compute_milestone_watchlist",
        "compute_scouting_watchlist_digest",
    ):
        assert callable(getattr(splits_mod, fn_name, None)), f"situational_splits_and_scouting missing {fn_name}"

    # Capped modules MUST have >= 120 lines of safety headroom below their hard cap
    headroom_targets = {
        SRC_PKG / "refresh_stages" / "cbanet_multi_mount.py": (420, 120),
        SRC_PKG / "refresh_stages" / "site_and_lineage.py": (1050, 120),
        SRC_PKG / "mcp_domains" / "dataset.py": (950, 120),
        SRC_PKG / "mcp_domains" / "multi_competition_and_pulse.py": (550, 120),
        SRC_PKG / "mcp_domains" / "rulesets_and_slo.py": (950, 120),
        SRC_PKG / "mcp_domains" / "franchise_h2h_and_records.py": (480, 120),
        SRC_PKG / "mcp_domains" / "verification_and_search.py": (950, 120),
        SRC_PKG / "mcp_domains" / "thick_query_views.py": (950, 120),
    }
    for fpath, (cap, min_headroom) in headroom_targets.items():
        n_lines = len(fpath.read_text(encoding="utf-8").splitlines())
        assert n_lines <= cap - min_headroom, (
            f"{fpath.name} must leave >= {min_headroom}L headroom under {cap}L cap (max {cap - min_headroom}L), got {n_lines}L"
        )

    # All exact ceilings including new modules
    exact_caps = {
        SRC_PKG / "refresh_stages" / "fiba_national_mount.py": 450,
        SRC_PKG / "mcp_domains" / "situational_splits_and_scouting.py": 750,
        SRC_PKG / "refresh_stages" / "pipeline.py": 1050,
        SRC_PKG / "mcp_domains" / "alltime_rank_and_calibration.py": 680,
        SRC_PKG / "refresh_stages" / "milestone_calibration_bridge.py": 480,
        SRC_PKG / "refresh_stages" / "historical_mount_bridge.py": 400,
        SRC_PKG / "instance_refresh.py": 250,
        SRC_PKG / "mcp_tools.py": 250,
    }
    for fpath, cap in exact_caps.items():
        n_lines = len(fpath.read_text(encoding="utf-8").splitlines())
        assert n_lines <= cap, f"{fpath.name} exceeds {cap}L cap: {n_lines}L"

    for folder, cap in ((SRC_PKG / "refresh_stages", 1500), (SRC_PKG / "mcp_domains", 950)):
        for pyf in sorted(folder.glob("*.py")):
            n_lines = len(pyf.read_text(encoding="utf-8").splitlines())
            assert n_lines <= cap, f"{folder.name}/{pyf.name} exceeds {cap}L: {n_lines}L"
            low = pyf.name.lower()
            assert not low.startswith("drive"), f"T2 naming violation (drive*): {pyf.name}"
            for bad in _T2_FORBIDDEN_SUBSTRINGS:
                assert bad not in low, f"T2 naming violation ({bad}): {pyf.name}"

    # Verify capacity warning telemetry helper threshold (>= 0.80 triggers warning)
    lineage_helpers = _require_module("cba_kb.refresh_stages.lineage_site_helpers")
    eval_cap = getattr(lineage_helpers, "evaluate_shared_core_capacity_telemetry", None)
    assert callable(eval_cap), "evaluate_shared_core_capacity_telemetry missing"
    ok_tel = eval_cap(50 * 1024 * 1024)
    assert ok_tel["shared_core_extracted_bytes"] == 50 * 1024 * 1024
    assert 0.15 < ok_tel["shared_core_cap_ratio"] < 0.25
    assert not ok_tel.get("capacity_warning")
    warn_tel = eval_cap(220 * 1024 * 1024)
    assert warn_tel["shared_core_cap_ratio"] >= 0.80
    assert warn_tel.get("capacity_warning"), "Expected capacity_warning when shared_core_cap_ratio >= 0.80"


# ---------------------------------------------------------------------------
# ENG-298-E2: tpm_total & Outer games_played P0 Fixes, CONFIRMED_DISTINCT_RETIRED,
#             D3 Split-ID Merge & Calibration cause_code/cause_explanation_zh
# ---------------------------------------------------------------------------

def test_eng298_e2_milestone_p0_fixes_retired_unlock_d3_split_id_and_cause_passthrough(tmp_path: Path) -> None:
    # 1. Bug 1: _SEASON_TOTAL_KEYS "tpm_total" + per-metric independent accumulation (missing blocks must NOT wipe points/3PM!)
    season_stats_bug1 = [
        {
            "person_uid": "PERS-XJ-01", "season": "2023-2024", "match_type": "REGULAR",
            "organization_id": GD_ORG, "games_played": 45,
            "season_totals": {
                "points_total": 620, "rebounds_total": 140, "assists_total": 280,
                "tpm_total": 95, "steals_total": 50,
                # blocks intentionally absent!
            },
        },
        {
            "person_uid": "PERS-XJ-01", "season": "2023-2024", "match_type": "PLAYOFF",
            "organization_id": GD_ORG, "games_played": 8,
            "season_totals": {
                "points_total": 120, "rebounds_total": 25, "assists_total": 52,
                "tpm_total": 18, "steals_total": 9, "blocks_total": 1,
            },
        },
    ]
    res_reg = aggregate_career_totals_dedup(
        season_stats_bug1, [],
        person_uid="PERS-XJ-01", target_season="2026-2027", cutoff_date="2026-12-30",
    )
    assert res_reg["before_totals"]["points"] == 620, f"Prior season points wiped! Got {res_reg['before_totals']}"
    assert res_reg["before_totals"]["three_point_made"] == 95, f"tpm_total missed! Got {res_reg['before_totals']}"
    assert res_reg["before_totals"]["assists"] == 280
    assert res_reg["before_totals"]["steals"] == 50
    assert res_reg["before_totals"]["games_played"] == 45
    assert res_reg.get("metric_completeness", {}).get("points") is True
    assert res_reg.get("metric_completeness", {}).get("three_point_made") is True
    assert res_reg.get("metric_completeness", {}).get("blocks") is False

    res_all = aggregate_career_totals_dedup(
        season_stats_bug1, [],
        person_uid="PERS-XJ-01", target_season="2026-2027", cutoff_date="2026-12-30",
        career_scope="ALL",
    )
    assert res_all["before_totals"]["points"] == 740
    assert res_all["before_totals"]["three_point_made"] == 113
    assert res_all["before_totals"]["assists"] == 332

    # 2. Bug 2: outer ss["games_played"] fallback so 2025-2026 complete season_totals beats 10-game partial logs
    partial_logs_2526 = [
        {
            "game_id": f"G-2526-{i:02d}", "game_date": f"2025-11-{i+1:02d}", "season": "2025-2026",
            "match_type": "REGULAR", "organization_id": GD_ORG, "person_uid": "PERS-XJ-01",
            "minutes_played": 28.0, "points": 12, "rebounds": 3, "assists": 5, "three_point_made": 2,
            "steals": 1, "blocks": 0,
        }
        for i in range(10)
    ]
    full_ss_2526 = [
        {
            "person_uid": "PERS-XJ-01", "season": "2025-2026", "match_type": "REGULAR",
            "organization_id": GD_ORG,
            "games_played": 48,  # Outer games_played ONLY (not inside season_totals!)
            "season_totals": {
                "points_total": 720, "rebounds_total": 160, "assists_total": 350,
                "tpm_total": 110, "steals_total": 60, "blocks_total": 5,
            },
        }
    ]
    hot_totals = _aggregate_hot_metrics_by_uid(
        None,
        allowed_uids={"PERS-XJ-01"},
        org_filter=None,
        cutoff_season="2024-2025",
        active_season="2026-2027",
        cutoff_date="2026-12-30",
        target_game_id=None,
        target_status=None,
        target_timestamp=None,
        eff_logs=partial_logs_2526,
        eff_ss=full_ss_2526,
        career_scope="ALL",
    )
    assert hot_totals["PERS-XJ-01"]["points"] == 720, f"Dropped 2025-2026 full season_totals! Got {hot_totals}"
    assert hot_totals["PERS-XJ-01"]["assists"] == 350
    assert hot_totals["PERS-XJ-01"]["games_played"] == 48

    # 3. CONFIRMED_DISTINCT_RETIRED unlock + D3 split-ID merge + cause_code/cause_explanation_zh passthrough
    runtime_dir = tmp_path / "runtime"
    hist_cur, _db_path, _man_sha = _build_synthetic_history_db_v298(
        runtime_dir,
        matches=[{"game_id": "H-2018-01", "season": "2018-2019", "date": "2018-11-01"}],
        person_links=[
            # Confirmed distinct retired legends (MUST be unlocked out of poisoned_pids -> PERS-HIST-*)
            {"provider_player_id": "PID-ZK", "historical_name": "张凯", "person_uid": "", "link_status": "CONFIRMED_DISTINCT_RETIRED", "is_revoked": 0},
            {"provider_player_id": "PID-DF", "historical_name": "杜锋", "person_uid": "", "link_status": "CONFIRMED_DISTINCT_RETIRED", "is_revoked": 0},
            {"provider_player_id": "PID-TL", "historical_name": "泰·劳森", "person_uid": "", "link_status": "CONFIRMED_DISTINCT_RETIRED", "is_revoked": 0},
            # Genuine unresolved homonym conflict (MUST remain in poisoned_pids / unmerged_summary)
            {"provider_player_id": "PID-AMBIG", "historical_name": "王强", "person_uid": "PERS-ACT-WQ", "link_status": "LINK_REVIEW_REQUIRED", "is_revoked": 0},
            # Active approved player
            {"provider_player_id": "PID-ACT-01", "historical_name": "贺希宁", "person_uid": "PERS-HXN", "link_status": "LINK_APPROVED_HUMAN", "is_revoked": 0},
        ],
        boxscore_rollup=[
            {"provider_player_id": "PID-ZK", "player_name": "张凯", "season": "2015-2016", "organization_id": SZ_ORG, "points_total": 6200, "rebounds_total": 3100, "assists_total": 500, "games_played": 450},
            {"provider_player_id": "PID-DF", "player_name": "杜锋", "season": "2008-2009", "organization_id": GD_ORG, "points_total": 6700, "rebounds_total": 2500, "assists_total": 600, "games_played": 430},
            {"provider_player_id": "PID-TL", "player_name": "泰·劳森", "season": "2018-2019", "organization_id": GD_ORG, "points_total": 3200, "rebounds_total": 600, "assists_total": 900, "games_played": 120},
            {"provider_player_id": "PID-AMBIG", "player_name": "王强", "season": "2017-2018", "organization_id": XJ_ORG, "points_total": 1500, "rebounds_total": 400, "assists_total": 200, "games_played": 100},
            # D3 split-ID legend 李涛 across 3 historical IDs (MUST merge into ONE seat PERS-HIST-PID-LT-1 = 5500 pts!)
            {"provider_player_id": "PID-LT-1", "player_name": "李涛", "season": "1998-1999", "organization_id": XJ_ORG, "points_total": 2000, "rebounds_total": 500, "assists_total": 300, "games_played": 100},
            {"provider_player_id": "PID-LT-2", "player_name": "李涛", "season": "2001-2002", "organization_id": XJ_ORG, "points_total": 2000, "rebounds_total": 500, "assists_total": 300, "games_played": 100},
            {"provider_player_id": "PID-LT-3", "player_name": "李涛", "season": "2004-2005", "organization_id": XJ_ORG, "points_total": 1500, "rebounds_total": 400, "assists_total": 200, "games_played": 80},
            # Active player below 张凯 (6200) and 杜锋 (6700) and 李涛 (5500), above 泰·劳森 (3200) and 王强 (1500)
            {"provider_player_id": "PID-ACT-01", "player_name": "贺希宁", "season": "2023-2024", "organization_id": SZ_ORG, "points_total": 5000, "rebounds_total": 1200, "assists_total": 800, "games_played": 300},
        ],
        split_id_merges=[
            {"alias_provider_player_id": "PID-LT-2", "canonical_provider_player_id": "PID-LT-1", "player_name": "李涛"},
            {"alias_provider_player_id": "PID-LT-3", "canonical_provider_player_id": "PID-LT-1", "player_name": "李涛"},
        ],
    )
    proj = build_historical_archive_projection(history_snapshot_dir=hist_cur)
    assert proj["mounted"] is True
    league_cold = proj["league_cold_totals"]

    # Only PID-AMBIG should be in unmerged_summary!
    assert league_cold["unmerged_summary"]["count"] == 1, f"CONFIRMED_DISTINCT_RETIRED leaked into unmerged: {league_cold['unmerged_summary']}"
    assert league_cold["unmerged_summary"]["max_totals"]["points"] == 1500

    retired_by_uid = {r["person_uid"]: r for r in league_cold["retired_legends"]}
    for expected_uid in ("PERS-HIST-PID-ZK", "PERS-HIST-PID-DF", "PERS-HIST-PID-TL"):
        assert expected_uid in retired_by_uid, f"Missing unlocked retired legend {expected_uid}: {list(retired_by_uid)}"
    # D3 split-ID merge: only ONE 李涛 seat with 5500 pts
    assert "PERS-HIST-PID-LT-1" in retired_by_uid
    assert "PERS-HIST-PID-LT-2" not in retired_by_uid
    assert "PERS-HIST-PID-LT-3" not in retired_by_uid
    assert retired_by_uid["PERS-HIST-PID-LT-1"]["points"] == 5500

    # Calibration cause_code + cause_explanation_zh passthrough
    cal_idx = build_career_calibration_index([
        {
            "person_uid": "PERS-HXN",
            "player_name": "贺希宁",
            "scope": "ALL",
            "metric": "points",
            "delta": 12,
            "status": "CONFIRMED",
            "note_zh": "官网历史改判补记12分",
            "cause_code": "POSTGAME_STAT_CORRECTION_LAG",
            "cause_explanation_zh": "贝泰历史库未同步赛后48小时录像改判补记的12分",
        }
    ])
    cal_hit = lookup_career_calibration(cal_idx, person_uid="PERS-HXN", scope="ALL", metric="points")
    assert cal_hit["calibration_applied"] is True
    assert cal_hit["cause_code"] == "POSTGAME_STAT_CORRECTION_LAG"
    assert "录像改判" in str(cal_hit.get("cause_explanation_zh") or "")
    dual = apply_dual_track_calibration(5000, cal_hit)
    assert dual["official_display_total"] == 5012
    assert dual["cause_code"] == "POSTGAME_STAT_CORRECTION_LAG"
    assert "录像改判" in str(dual.get("cause_explanation_zh") or "")

    # Verify all-time league chase ranks 贺希宁 at #4 (behind 杜锋 6700, 张凯 6200, 李涛 5500) with ZERO rank shift!
    ds = _make_minimal_dataset(
        organizations=[
            {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "org_type": "CLUB"},
            {"organization_id": GD_ORG, "canonical_name": "广东宏远", "org_type": "CLUB"},
            {"organization_id": XJ_ORG, "canonical_name": "新疆广汇", "org_type": "CLUB"},
        ],
        persons=[{"person_uid": "PERS-HXN", "canonical_name": "贺希宁", "primary_organization_id": SZ_ORG}],
        roster_ledger=[{"person_uid": "PERS-HXN", "organization_id": SZ_ORG, "season": "2026-2027", "status": "ACTIVE"}],
        match_results=[],
        game_logs=[],
        season_stats=[],
        materialized_analytics={
            "historical_archive_projection": proj,
            "career_calibration_index": cal_idx,
        },
    )
    chase = compute_alltime_league_leaderboard_chase(ds, person_uid="PERS-HXN", career_scope="ALL")
    pts_entry = next(e for e in chase["metrics"] if e["metric"] == "points")
    assert pts_entry["rank_verified"] is True, f"Rank wrongly blocked: {pts_entry}"
    assert pts_entry["current_rank"] == 4, f"Expected rank 4 (after 杜锋/张凯/李涛), got {pts_entry['current_rank']}"
    assert pts_entry["official_display_total"] == 5012
    assert pts_entry.get("cause_code") == "POSTGAME_STAT_CORRECTION_LAG"
    assert "录像改判" in str(pts_entry.get("cause_explanation_zh") or "")

    f_chase = compute_franchise_leaderboard_chase_v2(ds, organization_id=SZ_ORG, person_uid="PERS-HXN", career_scope="ALL")
    f_pts = next(e for e in f_chase["metrics"] if e["metric"] == "points")
    assert f_pts["rank_verified"] is True
    assert f_pts["current_rank"] == 2, f"Expected Shenzhen franchise rank 2 (after 张凯), got {f_pts['current_rank']}"


# ---------------------------------------------------------------------------
# ENG-298-E3: FIBA 4th SQLite Mount, Short-Circuit, All-Age Parity & Sourced 4 Tables
# ---------------------------------------------------------------------------

def test_eng298_e3_fiba_4th_sqlite_mount_short_circuit_all_age_parity_and_sourced_tables(tmp_path: Path) -> None:
    assert "fiba_snapshot_dir" in inspect.signature(refresh_instance_shards).parameters, (
        "ENG-298-E3 requires fiba_snapshot_dir parameter on refresh_instance_shards"
    )
    runtime_dir = tmp_path / "runtime"
    hist_cur, _, _ = _build_synthetic_history_db_v298(
        runtime_dir,
        matches=[{"game_id": "H-2022-01", "season": "2022-2023", "date": "2022-12-01"}],
        boxscore_rollup=[{"provider_player_id": "PID-GD-01", "player_name": "胡明轩", "season": "2022-2023", "organization_id": GD_ORG, "points_total": 800, "games_played": 40}],
        person_links=[{"provider_player_id": "PID-GD-01", "historical_name": "胡明轩", "person_uid": "PERS-GD-298-01", "link_status": "LINK_APPROVED_HUMAN"}],
    )
    fiba_cur, _fiba_db, fiba_man_path, fiba_man_sha = _build_synthetic_fiba_db(runtime_dir)

    gd_players = [("PERS-GD-298-01", "胡明轩"), ("PERS-GD-298-02", "徐杰"), ("PERS-GD-298-03", "杜润旺"), ("PERS-GD-298-04", "任骏飞"), ("PERS-GD-298-05", "贝兹利")]
    sz_players = [("PERS-SZ-YOUNG", "王浩然"), ("PERS-FOR-298-01", "萨林杰"), ("PERS-SZ-298-03", "贺希宁"), ("PERS-SZ-298-04", "周鹏"), ("PERS-SZ-298-05", "沈梓捷")]
    persons = [
        {"person_uid": uid, "canonical_name": nm, "primary_organization_id": GD_ORG, "current_club": "广东宏远"}
        for uid, nm in gd_players
    ] + [
        {"person_uid": uid, "canonical_name": nm, "primary_organization_id": SZ_ORG, "current_club": "深圳新世纪"}
        for uid, nm in sz_players
    ]
    matches = [
        {
            "game_id": "CBA-2026-001", "season": "2026-2027", "match_type": "REGULAR",
            "game_date": "2026-12-20", "status": "FINAL",
            "home_org_id": GD_ORG, "away_org_id": SZ_ORG,
            "home_team_name": "广东宏远", "away_team_name": "深圳新世纪",
            "home_score": 100, "away_score": 90,
        }
    ]
    logs = _mk_5v5_logs(
        gid="CBA-2026-001", gdate="2026-12-20", season="2026-2027",
        home_oid=GD_ORG, away_oid=SZ_ORG,
        home_players=gd_players, away_players=sz_players,
        home_pts=[25, 20, 20, 15, 20], away_pts=[20, 22, 18, 15, 15],
    )
    snap_dir = _build_hot_snapshot_v298(
        tmp_path / "snap" / "snapshots" / "batch-20261229-01",
        batch_id="batch-20261229-01",
        observed_until="2026-12-29",
        matches=matches,
        game_logs=logs,
        season_stats=[],
        persons=persons,
        include_sourced_4=True,
    )
    out1 = tmp_path / "out1"
    rec1 = refresh_instance_shards(
        snap_dir,
        out1,
        history_snapshot_dir=hist_cur,
        fiba_snapshot_dir=fiba_cur,
    )
    assert rec1["semantic_invariants_passed"] is True
    assert int(rec1["semantic_invariant_violations"]) == 0
    assert rec1.get("fiba_archive_mounted") is True
    assert rec1.get("fiba_manifest_sha256") == fiba_man_sha
    assert int(rec1.get("shared_core_extracted_bytes") or 0) > 0
    assert 0.0 < float(rec1.get("shared_core_cap_ratio") or 0.0) < 1.0
    assert isinstance(rec1.get("stage_timings_ms"), Mapping) and int(rec1["stage_timings_ms"].get("total_ms") or 0) >= 0

    # Zero .sqlite3 in shards/*.tar.gz and shared_core extracted < 256 MiB
    shards_dir = out1 / "shards"
    for tgz in sorted(shards_dir.glob("*.tar.gz")):
        with tarfile.open(tgz, "r:gz") as tf:
            names = tf.getnames()
            assert not any(n.endswith(".sqlite3") for n in names), f".sqlite3 packed into {tgz.name}"
            if tgz.name == "shared_core.tar.gz":
                total_sz = sum(m.size for m in tf.getmembers() if m.isfile())
                assert total_sz < 256 * 1024 * 1024

    # 2nd refresh short-circuits < 1.5s
    t0 = time.monotonic()
    sc_rec = check_unchanged_batch_short_circuit(
        snap_dir, out1,
        current_engine_version=cba_kb.__version__,
        history_snapshot_dir=hist_cur,
        fiba_snapshot_dir=fiba_cur,
    )
    elapsed = time.monotonic() - t0
    assert sc_rec is not None and sc_rec.get("noop_business_short_circuit") is True
    assert elapsed < 1.5, f"Short-circuit took too long: {elapsed:.2f}s"

    # Mutating fiba_manifest.json MUST invalidate short-circuit
    old_man = json.loads(fiba_man_path.read_text(encoding="utf-8"))
    old_man["version_tag"] = "v2-mutated"
    _write_json(fiba_man_path, old_man)
    sc_invalid = check_unchanged_batch_short_circuit(
        snap_dir, out1,
        current_engine_version=cba_kb.__version__,
        history_snapshot_dir=hist_cur,
        fiba_snapshot_dir=fiba_cur,
    )
    assert sc_invalid is None, "Short-circuit failed to invalidate after fiba_manifest.json changed!"

    # Load KnowledgeDataset and verify 4-tier All-Age Parity for FIBA U16-U19/Senior/3x3 + Sourced 4 tables
    ds = KnowledgeDataset.from_sharded_dir(shards_dir)
    for tier in _ALL_TIERS:
        auth = _auth_for(tier)
        fiba_res = ds.call_tool("query_stats_and_games", {"mode": "matches", "competition_scope": "FIBA"}, auth)
        assert fiba_res.get("all_age_parity") is True
        gids = {r.get("game_id") for r in (fiba_res.get("rows") or fiba_res.get("matches") or ())}
        assert {"FIBA-U16-2025-001", "FIBA-U19-2025-001", "FIBA-SEN-2026-001", "FIBA-3X3-2026-001"}.issubset(gids), (
            f"Tier {tier} missing FIBA all-age games: {gids}"
        )

    # Pure FIBA U16 player resolve + dossier (100% all-age parity)
    res_u16 = ds.call_tool("resolve_entity", {"query": "张博源", "entity_type": "person"}, _PUB_AUTH)
    u16_names = {c.get("canonical_name") or c.get("name") for c in (res_u16.get("candidates") or ())}
    assert "张博源" in u16_names, f"resolve_entity failed for FIBA U16 player: {res_u16}"

    dos_u16 = ds.call_tool("get_person_dossier", {"name": "张博源"}, _PUB_AUTH)
    assert dos_u16.get("found") is True
    assert dos_u16.get("all_age_parity") is True
    assert dos_u16.get("fiba_national_trajectories") or dos_u16.get("cross_competition_trajectories")

    # CBA + FIBA trajectory + unified_captures on 胡明轩
    dos_hmx = ds.call_tool("get_person_dossier", {"person_uid": "PERS-GD-298-01"}, _PUB_AUTH)
    assert dos_hmx.get("fiba_national_trajectories"), f"Missing fiba_national_trajectories on 胡明轩: {dos_hmx.keys()}"
    assert dos_hmx.get("unified_captures"), f"Missing unified_captures on 胡明轩: {dos_hmx.keys()}"

    # Foreigner origins on 萨林杰
    dos_for = ds.call_tool("get_person_dossier", {"person_uid": "PERS-FOR-298-01"}, _PUB_AUTH)
    assert dos_for.get("foreigner_origins"), f"Missing foreigner_origins on 萨林杰: {dos_for.keys()}"


# ---------------------------------------------------------------------------
# ENG-298-E4 & E5: 20-Team Registration Summary, Splits/Streaks/TS%, Watchlists & Dual-Sponsor AFU
# ---------------------------------------------------------------------------

def test_eng298_e4_e5_registration_summary_splits_streaks_watchlists_and_dual_sponsor_afu() -> None:
    # Build 20 clubs with multi-season registrations
    club_specs = [
        (SZ_ORG, "深圳新世纪", ["深圳", "深圳马可波罗"]),
        (GD_ORG, "广东宏远", ["广东", "广东东阳光"]),
        (GS_ORG, "浙江广厦", ["广厦", "浙江方兴渡", "浙江浙商证券"]),
        (JL_ORG, "吉林东北虎", ["吉林", "长白山恩都里"]),
        (XJ_ORG, "新疆广汇", ["新疆", "新疆伊力特"]),
    ] + [
        (f"ORG-CBA-CLUB-{i:02d}", f"俱乐部{i:02d}", [f"队{i:02d}"])
        for i in range(6, 21)
    ]
    orgs = [{"organization_id": oid, "canonical_name": nm, "org_type": "CLUB", "aliases": al} for oid, nm, al in club_specs]
    roster_rows: List[Dict[str, Any]] = []
    persons: List[Dict[str, Any]] = []
    # Give Shenzhen 5 unique rookies across 2025-2026 & 2026-2027 (with 1 player appearing in both seasons to test dedup!)
    for idx in range(5):
        uid = f"PERS-SZ-RK-{idx}"
        persons.append({"person_uid": uid, "canonical_name": f"深圳新秀{idx}", "primary_organization_id": SZ_ORG})
        reg_type = "选秀" if idx < 2 else "自行培养首次注册"
        roster_rows.append({"person_uid": uid, "player_name": f"深圳新秀{idx}", "organization_id": SZ_ORG, "season": "2025-2026", "registration_type": reg_type, "status": "ACTIVE", "visibility": "public_safe"})
        if idx == 0:
            # Duplicate across 2026-2027 -> must dedup!
            roster_rows.append({"person_uid": uid, "player_name": f"深圳新秀{idx}", "organization_id": SZ_ORG, "season": "2026-2027", "registration_type": reg_type, "status": "ACTIVE", "visibility": "public_safe"})
    # Non-rookie transfer for Shenzhen (must NOT be counted when filtering 选秀 + 自行培养首次注册)
    persons.append({"person_uid": "PERS-SZ-VET", "canonical_name": "深圳老将", "primary_organization_id": SZ_ORG})
    roster_rows.append({"person_uid": "PERS-SZ-VET", "player_name": "深圳老将", "organization_id": SZ_ORG, "season": "2026-2027", "registration_type": "转会", "status": "ACTIVE", "visibility": "public_safe"})
    # Give other 19 clubs 2 rookies each (except Guangdong gets 3)
    for oid, nm, _ in club_specs[1:]:
        cnt = 3 if oid == GD_ORG else 2
        for j in range(cnt):
            uid = f"PERS-{oid}-RK-{j}"
            persons.append({"person_uid": uid, "canonical_name": f"{nm}新秀{j}", "primary_organization_id": oid})
            roster_rows.append({"person_uid": uid, "player_name": f"{nm}新秀{j}", "organization_id": oid, "season": "2026-2027", "registration_type": "选秀" if j == 0 else "自行培养首次注册", "status": "ACTIVE", "visibility": "public_safe"})

    # Add star player for splits, streaks, milestone_watchlist & scouting_watchlist_digest
    persons.append({"person_uid": "PERS-STAR-01", "canonical_name": "贺希宁", "primary_organization_id": SZ_ORG})
    roster_rows.append({"person_uid": "PERS-STAR-01", "player_name": "贺希宁", "organization_id": SZ_ORG, "season": "2026-2027", "registration_type": "续约", "status": "ACTIVE", "visibility": "public_safe"})
    persons.append({"person_uid": "PERS-MISSING-FGA", "canonical_name": "缺出手样本", "primary_organization_id": SZ_ORG})

    matches = [
        {"game_id": "G-01", "season": "2026-2027", "game_date": "2026-12-10", "status": "FINAL", "home_org_id": SZ_ORG, "away_org_id": GD_ORG, "home_score": 105, "away_score": 98},
        {"game_id": "G-02", "season": "2026-2027", "game_date": "2026-12-14", "status": "FINAL", "home_org_id": GS_ORG, "away_org_id": SZ_ORG, "home_score": 92, "away_score": 99},
        {"game_id": "G-03", "season": "2026-2027", "game_date": "2026-12-18", "status": "FINAL", "home_org_id": SZ_ORG, "away_org_id": JL_ORG, "home_score": 110, "away_score": 100},
        {"game_id": "G-NEXT", "season": "2026-2027", "game_date": "2026-12-31", "status": "SCHEDULED", "home_org_id": SZ_ORG, "away_org_id": GD_ORG},
    ]
    game_logs = [
        # 3 consecutive 10+ pt & 3PM games for PERS-STAR-01 (all wins for SZ)
        {"game_id": "G-01", "game_date": "2026-12-10", "season": "2026-2027", "organization_id": SZ_ORG, "person_uid": "PERS-STAR-01", "player_name": "贺希宁", "minutes_played": 34.0, "points": 22, "rebounds": 5, "assists": 4, "field_goals_made": 8, "field_goals_attempted": 15, "three_point_made": 4, "free_throws_attempted": 2, "q4_points": 8, "visibility": "public_safe"},
        {"game_id": "G-02", "game_date": "2026-12-14", "season": "2026-2027", "organization_id": SZ_ORG, "person_uid": "PERS-STAR-01", "player_name": "贺希宁", "minutes_played": 36.0, "points": 18, "rebounds": 4, "assists": 6, "field_goals_made": 7, "field_goals_attempted": 14, "three_point_made": 2, "free_throws_attempted": 2, "q4_points": 6, "visibility": "public_safe"},
        {"game_id": "G-03", "game_date": "2026-12-18", "season": "2026-2027", "organization_id": SZ_ORG, "person_uid": "PERS-STAR-01", "player_name": "贺希宁", "minutes_played": 32.0, "points": 20, "rebounds": 6, "assists": 3, "field_goals_made": 7, "field_goals_attempted": 12, "three_point_made": 3, "free_throws_attempted": 4, "q4_points": 9, "visibility": "public_safe"},
        # Missing FGA/FTA sample -> TS% and eFG% MUST be None (never 0!)
        {"game_id": "G-01", "game_date": "2026-12-10", "season": "2026-2027", "organization_id": SZ_ORG, "person_uid": "PERS-MISSING-FGA", "player_name": "缺出手样本", "minutes_played": 12.0, "points": 6, "rebounds": 2, "assists": 1, "visibility": "public_safe"},
    ]
    season_stats = [
        # Prior career totals: 4930 pts + 60 in 2026-2027 = 4990 pts -> 10 pts away from 5000 milestone!
        {"person_uid": "PERS-STAR-01", "season": "2024-2025", "match_type": "REGULAR", "organization_id": SZ_ORG, "games_played": 295, "season_totals": {"points_total": 4930, "rebounds_total": 1000, "assists_total": 800, "tpm_total": 488, "steals_total": 300, "blocks_total": 50}},
    ]
    qsg_def = next(t for t in TIERED_TOOL_DEFINITIONS if t["name"] == "query_stats_and_games")
    qsg_modes = set(qsg_def["inputSchema"]["properties"]["mode"]["enum"])
    for req_mode in ("registration_summary", "situational_splits", "streaks", "milestone_watchlist", "scouting_watchlist_digest"):
        assert req_mode in qsg_modes, f"ENG-298-E4 missing mode {req_mode!r} in query_stats_and_games definition"

    ds = _make_minimal_dataset(
        organizations=orgs,
        persons=persons,
        roster_ledger=roster_rows,
        match_results=matches,
        game_logs=game_logs,
        season_stats=season_stats,
    )

    # 1. mode="registration_summary"
    reg_res = ds.call_tool(
        "query_stats_and_games",
        {
            "mode": "registration_summary",
            "seasons": ["2025-2026", "2026-2027"],
            "registration_types": ["选秀", "自行培养首次注册"],
            "club": "深圳",
        },
        _PUB_AUTH,
    )
    assert reg_res["club_count"] == 20
    assert reg_res["rankings"][0]["organization_id"] == SZ_ORG
    assert reg_res["rankings"][0]["unique_player_count"] == 5, f"Dedup or filter wrong: {reg_res['rankings'][0]}"
    assert reg_res["target_club_summary"]["rank"] == 1

    # 2. mode="situational_splits"
    sp_res = ds.call_tool(
        "query_stats_and_games",
        {"mode": "situational_splits", "person_uid": "PERS-STAR-01", "season": "2026-2027", "opponent": "广东"},
        _PUB_AUTH,
    )
    overall = sp_res["overall"]
    # pts=60, fgm=22, fga=41, fg3m=9, fta=8 -> eFG = (22 + 4.5)/41 = 0.6463, TS = 60 / (2 * (41 + 3.52)) = 0.6739
    assert abs(overall["efg_pct"] - round((22 + 0.5 * 9) / 41, 4)) < 1e-4
    assert abs(overall["ts_pct"] - round(60 / (2 * (41 + 0.44 * 8)), 4)) < 1e-4
    assert sp_res["splits"]["home"]["games"] == 2
    assert sp_res["splits"]["away"]["games"] == 1
    assert sp_res["splits"]["vs_opponent"]["games"] == 1
    assert sp_res["splits"]["q4"]["points_total"] == 23

    # Missing FGA/FTA MUST yield None (not 0)
    sp_miss = ds.call_tool(
        "query_stats_and_games",
        {"mode": "situational_splits", "person_uid": "PERS-MISSING-FGA", "season": "2026-2027"},
        _PUB_AUTH,
    )
    assert sp_miss["overall"]["ts_pct"] is None
    assert sp_miss["overall"]["efg_pct"] is None

    # 3. mode="streaks"
    st_res = ds.call_tool(
        "query_stats_and_games",
        {"mode": "streaks", "person_uid": "PERS-STAR-01", "club": "深圳", "season": "2026-2027"},
        _PUB_AUTH,
    )
    assert st_res["player_streaks"]["double_digit_points_streak"] == 3
    assert st_res["player_streaks"]["three_point_made_streak"] == 3
    assert st_res["team_streaks"]["current_win_streak"] == 3

    # 4. mode="milestone_watchlist"
    mw_res = ds.call_tool(
        "query_stats_and_games",
        {"mode": "milestone_watchlist", "game_ids": ["G-NEXT"], "season": "2026-2027"},
        _PUB_AUTH,
    )
    alerts = mw_res.get("alerts") or []
    assert any(a["person_uid"] == "PERS-STAR-01" and a["metric"] == "points" and a["gap"] == 10 and a["target_milestone"] == 5000 for a in alerts), (
        f"Expected 5000-pt milestone alert (gap=10) for PERS-STAR-01, got {alerts}"
    )
    assert any(a["person_uid"] == "PERS-STAR-01" and a["metric"] == "three_point_made" and a["gap"] == 3 and a["target_milestone"] == 500 for a in alerts), (
        f"Expected 500-3PM milestone alert (gap=3) for PERS-STAR-01, got {alerts}"
    )

    # 5. mode="scouting_watchlist_digest"
    sw_res = ds.call_tool(
        "query_stats_and_games",
        {
            "mode": "scouting_watchlist_digest",
            "person_uids": ["PERS-STAR-01"],
            "date_from": "2026-12-01",
            "date_to": "2026-12-31",
        },
        _PUB_AUTH,
    )
    assert sw_res["all_age_parity"] is True
    assert len(sw_res["players"]) == 1
    p_dig = sw_res["players"][0]
    assert p_dig["person_uid"] == "PERS-STAR-01"
    assert p_dig["games_in_window"] == 3
    assert set(p_dig["evidence_game_ids"]) == {"G-01", "G-02", "G-03"}
    assert "confirmed_trajectories" in p_dig and "candidate_trajectories" in p_dig

    # 6. Dual-sponsor AFU compatibility (ENG-298-E5): 广厦（浙江浙商证券） vs 吉林（长白山恩都里）
    afus = build_game_atomic_fact_units(
        match_header={
            "home_org_id": GS_ORG, "away_org_id": JL_ORG,
            "home_team_name": "广厦（浙江浙商证券）", "away_team_name": "吉林（长白山恩都里）",
            "home_score": 108, "away_score": 96,
        },
        quarter_scores={"home": [28, 26, 27, 27], "away": [24, 22, 25, 25]},
        team_totals={"home": {"fgm": 40, "fga": 80, "fg3m": 12, "fg3a": 30}, "away": {"fgm": 35, "fga": 78, "fg3m": 10, "fg3a": 28}},
        boxscore=None,
        team_names={
            "home": {"canonical_name": "浙江广厦", "short_name": "广厦", "competition_name": "广厦（浙江浙商证券）", "aliases": ["浙江浙商证券", "广厦"]},
            "away": {"canonical_name": "吉林东北虎", "short_name": "吉林", "competition_name": "吉林（长白山恩都里）", "aliases": ["长白山恩都里", "吉林"]},
        },
    )
    home_score_afu = next(u for u in afus if u["metric_family"] == "team_score" and u["entity_id"] == GS_ORG)
    away_score_afu = next(u for u in afus if u["metric_family"] == "team_score" and u["entity_id"] == JL_ORG)
    h_vars = " ".join(home_score_afu.get("accepted_variants_zh") or ())
    a_vars = " ".join(away_score_afu.get("accepted_variants_zh") or ())
    assert "广厦" in h_vars and "浙江浙商证券" in h_vars, f"Home dual-sponsor AFU missing aliases: {home_score_afu}"
    assert "吉林" in a_vars and "长白山恩都里" in a_vars, f"Away dual-sponsor AFU missing aliases: {away_score_afu}"
    assert "浙江浙商证券" in (home_score_afu.get("team_name_aliases") or ())
    assert "长白山恩都里" in (away_score_afu.get("team_name_aliases") or ())
