"""Frozen acceptance tests for REQ-296 (Phase 3 · Stage 9.0 · cba-kb-engine v2.9.6).

Covers:
- ENG-296-E0: Version alignment (>= 2.9.6, pyproject == __version__), line ceilings
  (cbanet_multi_mount.py <= 420L, multi_competition_and_pulse.py <= 550L,
  site_and_lineage.py <= 1,050L, pipeline.py <= 1,050L, historical_mount_bridge.py <= 400L,
  franchise_h2h_and_records.py <= 480L, mcp_domains/*.py <= 950L,
  refresh_stages/*.py <= 1,500L, instance_refresh.py <= 250L, mcp_tools.py <= 250L),
  T2 naming ban, 15-tool lock (with competition_scope/subsystem on query_stats_and_games),
  zero dependencies, KnowledgeDataset identity, v2.9.4 IMPL_VERSION locks, and
  Wire Contract v3.6.0 0-byte freeze (3,071B).
- ENG-296-E1: Read-only O(1) discovery & immutable mount of Round 4
  <INSTANCE_ROOT>/runtime/approved_cbanet_non_cba/current (explicit -> env -> sibling,
  file:...?mode=ro&immutable=1, WAL sidecar & WAL header rejection, symlink escape rejection,
  zero -wal/-shm, zero .sqlite3 in shards/*.tar.gz), graceful degradation when absent or
  blocked, and 3-pass short-circuit (mount -> unchanged short-circuit -> Round 4 only
  upgrade invalidation).
- ENG-296-E2: Five non-CBA subsystems (WCBA, NBL, SDZQ, YOUTH_U_SERIES, 3X3) in
  query_stats_and_games (matches, standings, season_stats) with CBA default unchanged;
  All-Age Sports Data Parity across all 4 MCP tiers (public, club_media, club_scout, owner)
  preserving YOUTH_U_SERIES & SDZQ public factual stats, birth_date, and
  cross_competition_trajectories without age filtering or redaction; Homonym Isolation
  (needs_human_disambiguation == 1 -> disambiguation_required=True,
  aggregated_totals_allowed=False, split trajectories); kb_status & /healthz exposure.
- ENG-296-E3: Optional data/fan_pulse.jsonl strict epistemic isolation
  (COMMUNITY_SENTIMENT / Grade D forced even on spoofed OFFICIAL_FACT / Grade A, zero
  contamination of official match_header/team_totals/boxscore/four_factors/AFUs),
  media envelope independent_witness_count & capture_channels preservation across
  normalize_content_envelopes -> fold_envelopes_by_origin_source_key -> linked_content,
  and PEP 440 version parity (>= 2.9.6) across all 6 surfaces.
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import importlib.util
import inspect
import json
import sqlite3
import tarfile
import time
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import pytest

import cba_kb
from cba_kb.content_envelope import normalize_content_envelopes
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.comparisons_and_slots import fold_envelopes_by_origin_source_key
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.definitions import TIERED_TOOL_DEFINITIONS
from cba_kb.mcp_domains.upstream_health import parse_pep440_version_tuple
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset as FacadeKnowledgeDataset
from cba_kb.refresh_stages.incremental_invariant_memo import INVARIANT_MEMO_IMPL_VERSION
from cba_kb.refresh_stages.materialized_views import MATERIALIZED_VIEWS_IMPL_VERSION
from cba_kb.refresh_stages.same_batch_short_circuit import check_unchanged_batch_short_circuit
from cba_kb.semantic_invariants import run_semantic_invariants

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"
CONTRACT_V36_PATH = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_6.json"
CONTRACT_V36_SHA256 = "7a9c92de2a8b8447268e3e85656bfe1e3cf540a65c9545355cd9f17774d20401"
_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")

SEASON_2627 = "2026-2027"
SEASON_2425 = "2024-2025"

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
GS_ORG = "ORG-CBA-GUANGSHA"

ALL_FOUR_TIERS: Tuple[str, ...] = ("public", "club_media", "club_scout", "owner")


def _auth_for_tier(tier: str) -> AuthContext:
    return AuthContext(
        effective_tier=tier,
        client_kind=f"test-req296-{tier}",
        principal_masked=f"test:req296:{tier}",
        authenticated=True,
    )


_PUB_AUTH = _auth_for_tier("public")


def _require_module(dotted_name: str) -> Any:
    spec = importlib.util.find_spec(dotted_name)
    assert spec is not None, f"Missing required v2.9.6 module: {dotted_name}"
    return importlib.import_module(dotted_name)


def _call_tool(
    srv: TieredKnowledgeMCPServer,
    name: str,
    arguments: Mapping[str, Any],
    *,
    auth: AuthContext = _PUB_AUTH,
) -> Dict[str, Any]:
    resp = srv.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": dict(arguments)}},
        auth_context=auth,
    )
    assert "result" in resp, f"Tool {name} failed (tier={auth.effective_tier}): {resp}"
    res = resp["result"]
    if "structuredContent" in res:
        return res["structuredContent"]
    return json.loads(res["content"][0]["text"])


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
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


def _mk_player(
    uid: str,
    name: str,
    oid: str,
    club_name: str,
    *,
    birth_date: Optional[str] = None,
) -> Dict[str, Any]:
    rec: Dict[str, Any] = {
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
    if birth_date:
        rec["birth_date"] = birth_date
    return rec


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
    fg3m: int = 1,
    match_type: str = "REGULAR",
) -> Dict[str, Any]:
    fgm = max(0, (pts - fg3m) // 2)
    ftm = max(0, pts - 2 * fgm - fg3m)
    fga = max(fgm + 4, 8)
    fta = max(ftm, 2)
    return {
        "record_id": f"gl-{gid}-{uid}",
        "game_id": gid,
        "game_date": gdate,
        "season": season,
        "match_type": match_type,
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
            "steals": 1,
            "blocks": 0,
            "turnovers": 1,
            "field_goals_made": fgm,
            "field_goals_attempted": fga,
            "three_point_made": fg3m,
            "three_point_attempted": max(fg3m + 1, 2),
            "free_throws_made": ftm,
            "free_throws_attempted": fta,
            "minutes_played": 26.0,
        },
    }


def _mk_5v5_logs(
    *,
    gid: str,
    gdate: str,
    season: str,
    home_oid: str,
    away_oid: str,
    home_players: Sequence[Mapping[str, Any]],
    away_players: Sequence[Mapping[str, Any]],
    home_pts: Sequence[int],
    away_pts: Sequence[int],
) -> List[Dict[str, Any]]:
    logs: List[Dict[str, Any]] = []
    for idx, (p, pts) in enumerate(zip(home_players, home_pts)):
        logs.append(
            _mk_game_log(
                gid=gid,
                gdate=gdate,
                season=season,
                uid=str(p["person_uid"]),
                pname=str(p["canonical_name"]),
                oid=home_oid,
                opp_oid=away_oid,
                pts=pts,
                reb=4 + idx,
                ast=2 + idx,
                fg3m=1,
            )
        )
    for idx, (p, pts) in enumerate(zip(away_players, away_pts)):
        logs.append(
            _mk_game_log(
                gid=gid,
                gdate=gdate,
                season=season,
                uid=str(p["person_uid"]),
                pname=str(p["canonical_name"]),
                oid=away_oid,
                opp_oid=home_oid,
                pts=pts,
                reb=3 + idx,
                ast=2,
                fg3m=1,
            )
        )
    return logs


def _build_hot_snapshot(
    snap_dir: Path,
    *,
    batch_id: str,
    observed_until: str,
    matches: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    sz_players: Sequence[Mapping[str, Any]],
    gd_players: Sequence[Mapping[str, Any]],
    gs_players: Sequence[Mapping[str, Any]],
    extra_persons: Sequence[Mapping[str, Any]] = (),
    content_envelopes: Optional[Sequence[Mapping[str, Any]]] = None,
    fan_pulse_rows: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Path:
    orgs = [
        {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪烈豹", "short_name": "深圳马可波罗", "org_type": "CLUB", "status": "ACTIVE"},
        {"organization_id": GD_ORG, "canonical_name": "广东宏远华南虎", "short_name": "广东东阳光", "org_type": "CLUB", "status": "ACTIVE"},
        {"organization_id": GS_ORG, "canonical_name": "浙江广厦雄狮", "short_name": "浙江方兴渡", "org_type": "CLUB", "status": "ACTIVE"},
    ]
    persons = [*sz_players, *gd_players, *gs_players, *extra_persons]
    roster = [
        *[_mk_roster_row(str(p["person_uid"]), str(p["canonical_name"]), SZ_ORG, "深圳马可波罗") for p in sz_players],
        *[_mk_roster_row(str(p["person_uid"]), str(p["canonical_name"]), GD_ORG, "广东东阳光") for p in gd_players],
        *[_mk_roster_row(str(p["person_uid"]), str(p["canonical_name"]), GS_ORG, "浙江方兴渡") for p in gs_players],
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
            "match_type": "REGULAR",
            "games_played": 1,
            "points_per_game": 20.0,
            "season_totals": {"points_total": 20, "rebounds_total": 5, "assists_total": 3, "three_point_made_total": 2},
            "visibility": "public_safe",
            "visibility_tier": "public",
        }
        for p in [*sz_players, *gd_players, *gs_players]
    ]
    _write_json(snap_dir / "organization_profiles.json", {"schema": "cba-kb.organization-profiles.v1", "organizations": orgs})
    _write_json(snap_dir / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    _write_jsonl(snap_dir / "club_season_roster_ledger.jsonl", roster)
    _write_jsonl(snap_dir / "season_stats.jsonl", season_stats)
    _write_jsonl(snap_dir / "match_results.jsonl", matches)
    _write_jsonl(snap_dir / "game_logs" / "game_logs.jsonl", game_logs)
    if content_envelopes is not None:
        _write_jsonl(snap_dir / "content_envelopes.jsonl", content_envelopes)
    if fan_pulse_rows is not None:
        _write_jsonl(snap_dir / "data" / "fan_pulse.jsonl", fan_pulse_rows)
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
    return snap_dir


def _build_synthetic_approved_cbanet(
    runtime_dir: Path,
    *,
    tag: str = "cbanet-req296-v1",
    competitions: Sequence[Mapping[str, Any]] = (),
    matches: Sequence[Mapping[str, Any]] = (),
    player_stats: Sequence[Mapping[str, Any]] = (),
    standings: Sequence[Mapping[str, Any]] = (),
    trajectories: Sequence[Mapping[str, Any]] = (),
    cbo_catalog: Sequence[Mapping[str, Any]] = (),
    revision_tag: str = "v1",
    journal_mode: str = "DELETE",
    create_current_symlink: bool = True,
) -> Tuple[Path, Path, str, str]:
    """Build a synthetic Round 4 SQLite snapshot with all 6 frozen tables & manifest.

    Returns ``(mount_path, db_path, manifest_file_sha256, manifest_field_sha256)``.
    """
    cbanet_root = runtime_dir / "approved_cbanet_non_cba" / tag
    cbanet_root.mkdir(parents=True, exist_ok=True)
    db_path = cbanet_root / "cbanet_non_cba_index.sqlite3"
    if db_path.exists():
        db_path.unlink()
    for suf in ("-wal", "-shm"):
        side = Path(f"{db_path}{suf}")
        if side.exists():
            side.unlink()

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(f"PRAGMA journal_mode={journal_mode};")
        conn.execute(
            """
            CREATE TABLE cbanet_competitions (
                subsystem TEXT NOT NULL,
                competition_id TEXT NOT NULL,
                season_id TEXT NOT NULL,
                season_year TEXT NOT NULL,
                competition_name TEXT NOT NULL,
                sealed INTEGER NOT NULL DEFAULT 1,
                rights_classification TEXT NOT NULL DEFAULT 'PUBLIC_FACTUAL_STATS',
                visibility TEXT NOT NULL DEFAULT 'public',
                PRIMARY KEY (subsystem, competition_id, season_id)
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE cbanet_matches (
                subsystem TEXT NOT NULL,
                game_id TEXT NOT NULL,
                competition_id TEXT NOT NULL,
                competition_name TEXT NOT NULL,
                season_year TEXT NOT NULL,
                phase TEXT NOT NULL,
                game_date TEXT NOT NULL,
                game_time TEXT,
                home_team_name TEXT NOT NULL,
                away_team_name TEXT NOT NULL,
                home_team_id TEXT,
                away_team_id TEXT,
                home_score INTEGER,
                away_score INTEGER,
                game_status TEXT NOT NULL DEFAULT 'FINAL',
                boxscore_quality TEXT NOT NULL DEFAULT 'CONSERVED',
                match_gender TEXT,
                match_area TEXT,
                is_national_final INTEGER NOT NULL DEFAULT 0,
                rights_classification TEXT NOT NULL DEFAULT 'PUBLIC_FACTUAL_STATS',
                visibility TEXT NOT NULL DEFAULT 'public',
                PRIMARY KEY (subsystem, game_id)
            );
            """
        )
        conn.execute(
            "CREATE INDEX idx_cbanet_matches_sub_date ON cbanet_matches(subsystem, season_year, game_date);"
        )
        conn.execute(
            """
            CREATE TABLE cbanet_player_season_stats (
                subsystem TEXT NOT NULL,
                player_entity_id TEXT NOT NULL,
                player_name TEXT NOT NULL,
                team_name TEXT NOT NULL,
                season_year TEXT NOT NULL,
                competition_name TEXT NOT NULL,
                games INTEGER NOT NULL,
                ppg REAL NOT NULL,
                rpg REAL NOT NULL,
                apg REAL NOT NULL,
                spg REAL NOT NULL DEFAULT 0.0,
                bpg REAL NOT NULL DEFAULT 0.0,
                stats_json TEXT NOT NULL DEFAULT '{}',
                birth_date TEXT,
                rights_classification TEXT NOT NULL DEFAULT 'PUBLIC_FACTUAL_STATS',
                visibility TEXT NOT NULL DEFAULT 'public'
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE cbanet_standings (
                subsystem TEXT NOT NULL,
                competition_id TEXT NOT NULL,
                season_year TEXT NOT NULL,
                team_name TEXT NOT NULL,
                rank INTEGER NOT NULL,
                wins INTEGER NOT NULL,
                losses INTEGER NOT NULL,
                points REAL NOT NULL DEFAULT 0.0,
                standings_json TEXT NOT NULL DEFAULT '{}',
                rights_classification TEXT NOT NULL DEFAULT 'PUBLIC_FACTUAL_STATS',
                visibility TEXT NOT NULL DEFAULT 'public'
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE cbanet_cross_person_trajectories (
                candidate_key TEXT PRIMARY KEY,
                normalized_name TEXT NOT NULL,
                subsystems TEXT NOT NULL,
                subsystem_count INTEGER NOT NULL,
                competition_count INTEGER NOT NULL,
                observed_entity_ids TEXT NOT NULL,
                needs_human_disambiguation INTEGER NOT NULL DEFAULT 0,
                disambiguation_reasons TEXT NOT NULL DEFAULT '[]',
                trajectories TEXT NOT NULL,
                birth_date TEXT,
                person_uid TEXT,
                link_status TEXT,
                rights_classification TEXT NOT NULL DEFAULT 'PUBLIC_FACTUAL_STATS',
                visibility TEXT NOT NULL DEFAULT 'public'
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE cbanet_cbo_catalog (
                competition_id TEXT PRIMARY KEY,
                competition_name TEXT NOT NULL,
                season_year TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'CBO',
                rights_classification TEXT NOT NULL DEFAULT 'PUBLIC_FACTUAL_STATS',
                visibility TEXT NOT NULL DEFAULT 'public'
            );
            """
        )

        for comp in competitions:
            conn.execute(
                """
                INSERT INTO cbanet_competitions (
                    subsystem, competition_id, season_id, season_year, competition_name,
                    sealed, rights_classification, visibility
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    str(comp["subsystem"]),
                    str(comp["competition_id"]),
                    str(comp.get("season_id", comp["season_year"])),
                    str(comp["season_year"]),
                    str(comp["competition_name"]),
                    int(comp.get("sealed", 1)),
                    str(comp.get("rights_classification", "PUBLIC_FACTUAL_STATS")),
                    str(comp.get("visibility", "public")),
                ),
            )
        for m in matches:
            conn.execute(
                """
                INSERT INTO cbanet_matches (
                    subsystem, game_id, competition_id, competition_name, season_year, phase,
                    game_date, game_time, home_team_name, away_team_name, home_team_id, away_team_id,
                    home_score, away_score, game_status, boxscore_quality, match_gender, match_area,
                    is_national_final, rights_classification, visibility
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    str(m["subsystem"]),
                    str(m["game_id"]),
                    str(m.get("competition_id", f"COMP-{m['subsystem']}")),
                    str(m.get("competition_name", f"{m['subsystem']}联赛")),
                    str(m["season_year"]),
                    str(m.get("phase", "REGULAR")),
                    str(m["game_date"]),
                    str(m.get("game_time", "19:35")),
                    str(m["home_team_name"]),
                    str(m["away_team_name"]),
                    str(m.get("home_team_id", "")),
                    str(m.get("away_team_id", "")),
                    m.get("home_score"),
                    m.get("away_score"),
                    str(m.get("game_status", "FINAL")),
                    str(m.get("boxscore_quality", "CONSERVED")),
                    str(m.get("match_gender", "F")),
                    str(m.get("match_area", "NATIONAL")),
                    int(m.get("is_national_final", 0)),
                    str(m.get("rights_classification", "PUBLIC_FACTUAL_STATS")),
                    str(m.get("visibility", "public")),
                ),
            )
        for ps in player_stats:
            conn.execute(
                """
                INSERT INTO cbanet_player_season_stats (
                    subsystem, player_entity_id, player_name, team_name, season_year,
                    competition_name, games, ppg, rpg, apg, spg, bpg, stats_json,
                    birth_date, rights_classification, visibility
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    str(ps["subsystem"]),
                    str(ps["player_entity_id"]),
                    str(ps["player_name"]),
                    str(ps["team_name"]),
                    str(ps["season_year"]),
                    str(ps.get("competition_name", f"{ps['subsystem']}联赛")),
                    int(ps["games"]),
                    float(ps["ppg"]),
                    float(ps["rpg"]),
                    float(ps["apg"]),
                    float(ps.get("spg", 1.0)),
                    float(ps.get("bpg", 0.5)),
                    json.dumps(ps.get("stats_json", {}), ensure_ascii=False),
                    ps.get("birth_date"),
                    str(ps.get("rights_classification", "PUBLIC_FACTUAL_STATS")),
                    str(ps.get("visibility", "public")),
                ),
            )
        for st in standings:
            conn.execute(
                """
                INSERT INTO cbanet_standings (
                    subsystem, competition_id, season_year, team_name, rank, wins, losses,
                    points, standings_json, rights_classification, visibility
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    str(st["subsystem"]),
                    str(st.get("competition_id", f"COMP-{st['subsystem']}")),
                    str(st["season_year"]),
                    str(st["team_name"]),
                    int(st["rank"]),
                    int(st["wins"]),
                    int(st["losses"]),
                    float(st.get("points", st["wins"] * 2 + st["losses"])),
                    json.dumps(st.get("standings_json", {}), ensure_ascii=False),
                    str(st.get("rights_classification", "PUBLIC_FACTUAL_STATS")),
                    str(st.get("visibility", "public")),
                ),
            )
        for tr in trajectories:
            conn.execute(
                """
                INSERT INTO cbanet_cross_person_trajectories (
                    candidate_key, normalized_name, subsystems, subsystem_count, competition_count,
                    observed_entity_ids, needs_human_disambiguation, disambiguation_reasons,
                    trajectories, birth_date, person_uid, link_status,
                    rights_classification, visibility
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    str(tr["candidate_key"]),
                    str(tr["normalized_name"]),
                    json.dumps(tr["subsystems"], ensure_ascii=False),
                    int(tr["subsystem_count"]),
                    int(tr["competition_count"]),
                    json.dumps(tr.get("observed_entity_ids", []), ensure_ascii=False),
                    int(bool(tr.get("needs_human_disambiguation", 0))),
                    json.dumps(tr.get("disambiguation_reasons", []), ensure_ascii=False),
                    json.dumps(tr["trajectories"], ensure_ascii=False),
                    tr.get("birth_date"),
                    tr.get("person_uid"),
                    tr.get("link_status"),
                    str(tr.get("rights_classification", "PUBLIC_FACTUAL_STATS")),
                    str(tr.get("visibility", "public")),
                ),
            )
        for cat in cbo_catalog:
            conn.execute(
                """
                INSERT INTO cbanet_cbo_catalog (
                    competition_id, competition_name, season_year, category,
                    rights_classification, visibility
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (
                    str(cat["competition_id"]),
                    str(cat["competition_name"]),
                    str(cat["season_year"]),
                    str(cat.get("category", "CBO")),
                    str(cat.get("rights_classification", "PUBLIC_FACTUAL_STATS")),
                    str(cat.get("visibility", "public")),
                ),
            )
        conn.commit()
        if journal_mode.upper() == "DELETE":
            conn.execute("VACUUM;")
    finally:
        conn.close()

    if journal_mode.upper() == "WAL":
        # Remove sidecar files so the WAL-header check is exercised independently of sidecar presence
        for suf in ("-wal", "-shm"):
            side = Path(f"{db_path}{suf}")
            if side.exists():
                side.unlink()

    db_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    sub_counts: Dict[str, int] = {"SDZQ": 0, "WCBA": 0, "NBL": 0, "YOUTH_U_SERIES": 0, "3X3": 0}
    for m in matches:
        sk = str(m["subsystem"]).upper()
        sub_counts[sk] = sub_counts.get(sk, 0) + 1

    manifest_core = {
        "schema": "cba-kb.approved-cbanet-manifest.v1",
        "compiler_schema_version": "1.4.0",
        "sqlite_filename": "cbanet_non_cba_index.sqlite3",
        "sqlite_journal_mode": journal_mode.lower(),
        "sqlite_sha256": db_sha,
        "subsystem_match_counts": sub_counts,
        "total_matches": len(matches),
        "cross_person_trajectory_count": len(trajectories),
        "revision_tag": revision_tag,
    }
    field_sha = hashlib.sha256(
        json.dumps(manifest_core, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    manifest_doc = {**manifest_core, "manifest_sha12": field_sha[:12], "manifest_sha256": field_sha}
    man_path = cbanet_root / "cbanet_manifest.json"
    _write_json(man_path, manifest_doc)
    file_sha = hashlib.sha256(man_path.read_bytes()).hexdigest()

    if create_current_symlink:
        cur_link = runtime_dir / "approved_cbanet_non_cba" / "current"
        if cur_link.is_symlink() or cur_link.exists():
            cur_link.unlink()
        cur_link.symlink_to(cbanet_root.name)
        return cur_link, db_path, file_sha, field_sha
    return cbanet_root, db_path, file_sha, field_sha


# ---------------------------------------------------------------------------
# ENG-296-E0: Version, Line Ceilings, T2 Naming, 15-Tool Schema & Hard Locks
# ---------------------------------------------------------------------------

def test_req296_e0_version_line_caps_t2_naming_and_permanent_locks() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = str(pyproject["project"]["version"])
    pkg_ver = str(cba_kb.__version__)
    assert proj_ver == pkg_ver, f"Version drift: pyproject={proj_ver!r} != __init__={pkg_ver!r}"
    pkg_tuple = parse_pep440_version_tuple(pkg_ver)
    assert pkg_tuple is not None and pkg_tuple >= (2, 9, 6, 0), (
        f"Expected cba_kb.__version__ >= 2.9.6, got {pkg_ver!r}"
    )

    # Permanent structural locks
    assert list(pyproject["project"].get("dependencies") or []) == [], "Runtime dependencies must remain []"
    assert len(TIERED_TOOL_DEFINITIONS) == 15, f"15-tool lock violated: {len(TIERED_TOOL_DEFINITIONS)}"
    assert FacadeKnowledgeDataset is KnowledgeDataset, "KnowledgeDataset identity lock violated"
    assert INVARIANT_MEMO_IMPL_VERSION.startswith("v2.9.4"), (
        f"INVARIANT_MEMO_IMPL_VERSION lock violated: {INVARIANT_MEMO_IMPL_VERSION!r}"
    )
    assert MATERIALIZED_VIEWS_IMPL_VERSION.startswith("v2.9.4"), (
        f"MATERIALIZED_VIEWS_IMPL_VERSION lock violated: {MATERIALIZED_VIEWS_IMPL_VERSION!r}"
    )

    # Wire Contract v3.6.0 exact 3,071B & SHA-256 freeze
    raw_v36 = CONTRACT_V36_PATH.read_bytes()
    assert len(raw_v36) == 3071, f"Wire Contract v3.6.0 byte length changed: {len(raw_v36)}"
    assert hashlib.sha256(raw_v36).hexdigest() == CONTRACT_V36_SHA256

    # query_stats_and_games schema admits competition_scope & subsystem while preserving 15-tool lock
    qsg_defs = [t for t in TIERED_TOOL_DEFINITIONS if t.get("name") == "query_stats_and_games"]
    assert len(qsg_defs) == 1
    qsg_props = qsg_defs[0]["inputSchema"]["properties"]
    assert "competition_scope" in qsg_props, "query_stats_and_games schema missing competition_scope"
    assert "subsystem" in qsg_props, "query_stats_and_games schema missing subsystem"

    # New Stage 9 modules exist & expose required public entrypoints
    cbanet_mod = _require_module("cba_kb.refresh_stages.cbanet_multi_mount")
    mcp_multi_mod = _require_module("cba_kb.mcp_domains.multi_competition_and_pulse")
    for fn_name in (
        "discover_approved_cbanet_dir",
        "open_cbanet_sqlite_ro",
        "probe_approved_cbanet_mount",
        "build_cbanet_multi_projection",
        "load_fan_pulse_rows",
    ):
        assert callable(getattr(cbanet_mod, fn_name, None)), f"cbanet_multi_mount missing {fn_name}"
    for fn_name in (
        "query_cbanet_stats_and_games",
        "lookup_person_cross_trajectories",
        "get_game_fan_pulse_summary",
        "get_person_recent_fan_pulse",
    ):
        assert callable(getattr(mcp_multi_mod, fn_name, None)), f"multi_competition_and_pulse missing {fn_name}"

    # Hard line ceilings
    exact_caps = {
        SRC_PKG / "refresh_stages" / "cbanet_multi_mount.py": 420,
        SRC_PKG / "mcp_domains" / "multi_competition_and_pulse.py": 550,
        SRC_PKG / "refresh_stages" / "site_and_lineage.py": 1050,
        SRC_PKG / "refresh_stages" / "pipeline.py": 1050,
        SRC_PKG / "refresh_stages" / "historical_mount_bridge.py": 400,
        SRC_PKG / "mcp_domains" / "franchise_h2h_and_records.py": 480,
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
# ENG-296-E1: RO+Immutable Mount, Discovery, WAL/Symlink Block & Short-Circuit
# ---------------------------------------------------------------------------

def test_req296_e1_cbanet_ro_immutable_mount_wal_block_zero_sqlite_tarball_and_short_circuit(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cbanet_mod = _require_module("cba_kb.refresh_stages.cbanet_multi_mount")
    assert "cbanet_snapshot_dir" in inspect.signature(refresh_instance_shards).parameters, (
        "refresh_instance_shards must accept cbanet_snapshot_dir"
    )
    assert "cbanet_snapshot_dir" in inspect.signature(check_unchanged_batch_short_circuit).parameters, (
        "check_unchanged_batch_short_circuit must accept cbanet_snapshot_dir"
    )

    monkeypatch.delenv("CBA_KB_APPROVED_HISTORY_DIR", raising=False)
    monkeypatch.delenv("CBA_KB_APPROVED_CBANET_DIR", raising=False)

    sz = [_mk_player(f"PERS-SZ-296E10{i}", f"深圳甲{i}", SZ_ORG, "深圳马可波罗") for i in range(1, 6)]
    gd = [_mk_player(f"PERS-GD-296E10{i}", f"广东乙{i}", GD_ORG, "广东东阳光") for i in range(1, 6)]
    gs = [_mk_player(f"PERS-GS-296E10{i}", f"广厦丙{i}", GS_ORG, "浙江方兴渡") for i in range(1, 6)]

    m_hot = {
        "game_id": "2026296101",
        "season": SEASON_2627,
        "match_type": "REGULAR",
        "game_date": "2026-12-24",
        "status": "FINAL",
        "home_org_id": SZ_ORG,
        "away_org_id": GD_ORG,
        "home_team": "深圳马可波罗",
        "away_team": "广东东阳光",
        "home_score": 102,
        "away_score": 96,
        "quarter_scores": {"home": [26, 25, 25, 26], "away": [24, 24, 24, 24]},
        "visibility": "public_safe",
    }
    logs = _mk_5v5_logs(
        gid="2026296101",
        gdate="2026-12-24",
        season=SEASON_2627,
        home_oid=SZ_ORG,
        away_oid=GD_ORG,
        home_players=sz,
        away_players=gd,
        home_pts=[22, 20, 20, 20, 20],
        away_pts=[20, 19, 19, 19, 19],
    )
    inst_root = tmp_path / "instance"
    snap = _build_hot_snapshot(
        inst_root / "runtime" / "approved" / "batch-296e1",
        batch_id="batch-296e1",
        observed_until="2026-12-24",
        matches=[m_hot],
        game_logs=logs,
        sz_players=sz,
        gd_players=gd,
        gs_players=gs,
    )

    # 1. Missing Round 4 snapshot -> graceful degradation, INV-01..18 == 0
    out_nomount = tmp_path / "out_nomount"
    rec_nomount = refresh_instance_shards(
        snap, out_nomount, reject_synthetic_stubs=False, build_single_bundle=False
    )
    assert rec_nomount.get("cbanet_archive_mounted") is False
    assert rec_nomount.get("cbanet_manifest_sha256") is None
    assert rec_nomount["semantic_invariants_passed"] is True
    assert rec_nomount["semantic_invariant_violations"] == 0
    assert run_semantic_invariants(out_nomount, fail_closed=False)["total_violations"] == 0

    # 2. Build valid Round 4 snapshot + test discovery precedence: explicit -> env -> sibling
    base_matches = [
        {
            "subsystem": "WCBA",
            "game_id": "WCBA-2026-001",
            "season_year": "2025-2026",
            "game_date": "2026-01-10",
            "home_team_name": "四川远达美乐",
            "away_team_name": "内蒙古农信",
            "home_score": 88,
            "away_score": 81,
        },
        {
            "subsystem": "SDZQ",
            "game_id": "SDZQ-2025-001",
            "season_year": "2025",
            "game_date": "2025-11-20",
            "home_team_name": "山东U18女篮",
            "away_team_name": "湖南U18女篮",
            "home_score": 76,
            "away_score": 69,
        },
    ]
    cur_cbanet, db_path, file_sha_v1, field_sha_v1 = _build_synthetic_approved_cbanet(
        inst_root / "runtime",
        tag="cbanet-e1-v1",
        competitions=[
            {"subsystem": "WCBA", "competition_id": "C-WCBA-25", "season_year": "2025-2026", "competition_name": "WCBA联赛"},
            {"subsystem": "SDZQ", "competition_id": "C-SDZQ-25", "season_year": "2025", "competition_name": "全国三大球运动会"},
        ],
        matches=base_matches,
        cbo_catalog=[{"competition_id": "CBO-001", "competition_name": "全国基层篮球联赛", "season_year": "2025"}],
        revision_tag="v1",
    )

    env_dir, _, _, _ = _build_synthetic_approved_cbanet(
        tmp_path / "env_root",
        tag="cbanet-env",
        matches=base_matches,
        revision_tag="env",
        create_current_symlink=False,
    )
    explicit_dir, _, _, _ = _build_synthetic_approved_cbanet(
        tmp_path / "explicit_root",
        tag="cbanet-explicit",
        matches=base_matches,
        revision_tag="explicit",
        create_current_symlink=False,
    )
    monkeypatch.setenv("CBA_KB_APPROVED_CBANET_DIR", str(env_dir))
    assert cbanet_mod.discover_approved_cbanet_dir(snap, cbanet_snapshot_dir=explicit_dir).resolve() == explicit_dir.resolve()
    assert cbanet_mod.discover_approved_cbanet_dir(snap).resolve() == env_dir.resolve()
    monkeypatch.delenv("CBA_KB_APPROVED_CBANET_DIR", raising=False)
    assert cbanet_mod.discover_approved_cbanet_dir(snap).resolve() == cur_cbanet.resolve()

    # 3. Verify RO + immutable SQLite opening and zero -wal/-shm creation
    conn = cbanet_mod.open_cbanet_sqlite_ro(db_path)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM cbanet_matches").fetchone()[0]
        assert cnt == 2
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE should_fail (x INTEGER);")
    finally:
        conn.close()
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()

    # 4a. WAL sidecar rejection -> graceful degradation
    wal_sidecar_dir = tmp_path / "wal_sidecar_cbanet"
    wal_sidecar_dir.mkdir()
    (wal_sidecar_dir / "cbanet_non_cba_index.sqlite3").write_bytes(db_path.read_bytes())
    (wal_sidecar_dir / "cbanet_manifest.json").write_bytes((cur_cbanet / "cbanet_manifest.json").read_bytes())
    (wal_sidecar_dir / "cbanet_non_cba_index.sqlite3-wal").write_bytes(b"fake-wal-sidecar")
    probe_wal_side = cbanet_mod.probe_approved_cbanet_mount(snap, cbanet_snapshot_dir=wal_sidecar_dir)
    assert probe_wal_side.get("cbanet_archive_mounted") is False
    out_wal_side = tmp_path / "out_wal_side"
    rec_wal_side = refresh_instance_shards(
        snap, out_wal_side, cbanet_snapshot_dir=wal_sidecar_dir, reject_synthetic_stubs=False, build_single_bundle=False
    )
    assert rec_wal_side.get("cbanet_archive_mounted") is False
    assert rec_wal_side["semantic_invariants_passed"] is True
    assert rec_wal_side["semantic_invariant_violations"] == 0

    # 4b. SQLite WAL header mode rejection (header bytes [18]==2 / [19]==2, no sidecars) -> graceful degradation
    wal_hdr_dir, wal_hdr_db, _, _ = _build_synthetic_approved_cbanet(
        tmp_path / "wal_hdr_root",
        tag="cbanet-wal-hdr",
        matches=base_matches,
        journal_mode="WAL",
        create_current_symlink=False,
    )
    with wal_hdr_db.open("rb") as fh:
        hdr_bytes = fh.read(20)
    assert hdr_bytes[18] == 2 or hdr_bytes[19] == 2, "Synthetic WAL fixture must have WAL header bytes"
    assert not Path(f"{wal_hdr_db}-wal").exists()
    probe_wal_hdr = cbanet_mod.probe_approved_cbanet_mount(snap, cbanet_snapshot_dir=wal_hdr_dir)
    assert probe_wal_hdr.get("cbanet_archive_mounted") is False
    out_wal_hdr = tmp_path / "out_wal_hdr"
    rec_wal_hdr = refresh_instance_shards(
        snap, out_wal_hdr, cbanet_snapshot_dir=wal_hdr_dir, reject_synthetic_stubs=False, build_single_bundle=False
    )
    assert rec_wal_hdr.get("cbanet_archive_mounted") is False
    assert rec_wal_hdr["semantic_invariants_passed"] is True
    assert rec_wal_hdr["semantic_invariant_violations"] == 0

    # 4c. Symlink escape rejection -> graceful degradation
    escape_dir = tmp_path / "symlink_escape_cbanet"
    escape_dir.mkdir()
    (escape_dir / "cbanet_non_cba_index.sqlite3").symlink_to(db_path.resolve())
    (escape_dir / "cbanet_manifest.json").write_bytes((cur_cbanet / "cbanet_manifest.json").read_bytes())
    probe_esc = cbanet_mod.probe_approved_cbanet_mount(snap, cbanet_snapshot_dir=escape_dir)
    assert probe_esc.get("cbanet_archive_mounted") is False
    out_esc = tmp_path / "out_esc"
    rec_esc = refresh_instance_shards(
        snap, out_esc, cbanet_snapshot_dir=escape_dir, reject_synthetic_stubs=False, build_single_bundle=False
    )
    assert rec_esc.get("cbanet_archive_mounted") is False
    assert rec_esc["semantic_invariants_passed"] is True
    assert rec_esc["semantic_invariant_violations"] == 0

    # 5. Pass 1: Valid sibling mount + receipt/checkpoint/MV SHA parity + zero .sqlite3 in tarballs
    out_p1 = tmp_path / "out_p1"
    rec_p1 = refresh_instance_shards(
        snap, out_p1, reject_synthetic_stubs=False, build_single_bundle=True
    )
    assert rec_p1.get("cbanet_archive_mounted") is True
    sha_v1 = rec_p1.get("cbanet_manifest_sha256")
    assert isinstance(sha_v1, str) and len(sha_v1) == 64 and sha_v1 in (file_sha_v1, field_sha_v1)
    assert rec_p1["semantic_invariants_passed"] is True
    assert rec_p1["semantic_invariant_violations"] == 0
    assert run_semantic_invariants(out_p1, fail_closed=False)["total_violations"] == 0
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()

    disk_receipt = json.loads((out_p1 / "refresh_receipt.json").read_text(encoding="utf-8"))
    assert disk_receipt.get("cbanet_archive_mounted") is True
    assert disk_receipt.get("cbanet_manifest_sha256") == sha_v1

    op_cp = json.loads((out_p1 / "staging" / "operational_checkpoint.json").read_text(encoding="utf-8"))
    assert op_cp.get("cbanet_archive_mounted") is True
    assert op_cp.get("cbanet_manifest_sha256") == sha_v1

    mv_doc = json.loads((out_p1 / "staging" / "materialized_analytics_v1.json").read_text(encoding="utf-8"))
    cbanet_mv = mv_doc.get("cbanet_archive") or {}
    assert cbanet_mv.get("mounted") is True or cbanet_mv.get("cbanet_archive_mounted") is True
    assert cbanet_mv.get("cbanet_manifest_sha256") == sha_v1

    tarballs = list((out_p1 / "shards").glob("*.tar.gz"))
    assert tarballs, "Expected at least one shard tarball in out_p1/shards"
    for tgz in tarballs:
        with tarfile.open(tgz, "r:gz") as tf:
            for member in tf.getmembers():
                low_name = member.name.lower()
                assert not low_name.endswith((".sqlite3", "-wal", "-shm")), (
                    f"Forbidden SQLite artifact {member.name!r} packed in {tgz}"
                )

    # 6. Pass 2: Unchanged hot + Round 4 -> sub-200ms short-circuit
    t0 = time.monotonic()
    sc_hit = check_unchanged_batch_short_circuit(
        snap,
        out_p1,
        current_engine_version=cba_kb.__version__,
        reject_synthetic_stubs=False,
        build_single_bundle=True,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert sc_hit is not None, "Expected short-circuit hit when both hot & Round 4 are unchanged"
    assert sc_hit.get("noop_business_short_circuit") is True
    assert sc_hit.get("refresh_kind") == "noop_same_batch_short_circuit"
    assert sc_hit.get("cbanet_archive_mounted") is True
    assert sc_hit.get("cbanet_manifest_sha256") == sha_v1
    assert elapsed_ms < 200.0, f"Short-circuit exceeded 200ms budget: {elapsed_ms:.1f}ms"

    rec_p2 = refresh_instance_shards(
        snap,
        tmp_path / "out_p2",
        previous_output_dir=out_p1,
        reject_synthetic_stubs=False,
        build_single_bundle=True,
        skip_if_unchanged_batch=True,
    )
    assert rec_p2.get("noop_business_short_circuit") is True
    assert rec_p2.get("refresh_kind") == "noop_same_batch_short_circuit"
    assert rec_p2.get("cbanet_manifest_sha256") == sha_v1

    # 7. Pass 3: Update ONLY Round 4 snapshot -> short-circuit MUST invalidate & write new SHA
    _, _, file_sha_v2, field_sha_v2 = _build_synthetic_approved_cbanet(
        inst_root / "runtime",
        tag="cbanet-e1-v2",
        matches=[
            *base_matches,
            {
                "subsystem": "NBL",
                "game_id": "NBL-2025-001",
                "season_year": "2025",
                "game_date": "2025-08-12",
                "home_team_name": "香港金牛",
                "away_team_name": "安徽文一",
                "home_score": 95,
                "away_score": 91,
            },
        ],
        revision_tag="v2",
    )
    sc_miss = check_unchanged_batch_short_circuit(
        snap,
        out_p1,
        current_engine_version=cba_kb.__version__,
        reject_synthetic_stubs=False,
        build_single_bundle=True,
    )
    assert sc_miss is None, "Short-circuit must invalidate when only Round 4 manifest changed"

    out_p3 = tmp_path / "out_p3"
    rec_p3 = refresh_instance_shards(
        snap,
        out_p3,
        previous_output_dir=out_p1,
        reject_synthetic_stubs=False,
        build_single_bundle=True,
        skip_if_unchanged_batch=True,
    )
    assert rec_p3.get("noop_business_short_circuit") is False
    assert rec_p3.get("cbanet_archive_mounted") is True
    sha_v2 = rec_p3.get("cbanet_manifest_sha256")
    assert isinstance(sha_v2, str) and len(sha_v2) == 64 and sha_v2 in (file_sha_v2, field_sha_v2)
    assert sha_v2 != sha_v1
    mv_v2 = json.loads((out_p3 / "staging" / "materialized_analytics_v1.json").read_text(encoding="utf-8"))
    assert (mv_v2.get("cbanet_archive") or {}).get("cbanet_manifest_sha256") == sha_v2


# ---------------------------------------------------------------------------
# ENG-296-E2: 5 Subsystems, All-Age Parity (4 Tiers), Homonym Lock & Healthz
# ---------------------------------------------------------------------------

def test_req296_e2_five_subsystems_all_age_parity_and_homonym_isolation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _require_module("cba_kb.refresh_stages.cbanet_multi_mount")
    _require_module("cba_kb.mcp_domains.multi_competition_and_pulse")
    monkeypatch.delenv("CBA_KB_APPROVED_HISTORY_DIR", raising=False)
    monkeypatch.delenv("CBA_KB_APPROVED_CBANET_DIR", raising=False)

    sz = [_mk_player(f"PERS-SZ-296E20{i}", f"深圳主力{i}", SZ_ORG, "深圳马可波罗") for i in range(1, 6)]
    gd = [_mk_player(f"PERS-GD-296E20{i}", f"广东主力{i}", GD_ORG, "广东东阳光") for i in range(1, 6)]
    gs = [_mk_player(f"PERS-GS-296E20{i}", f"广厦主力{i}", GS_ORG, "浙江方兴渡") for i in range(1, 6)]

    # Youth athlete (age 17 in 2026) with clean cross-stage trajectory U15 -> U17 -> SDZQ -> WCBA
    youth_star = _mk_player(
        "PERS-TEST-YOUTH01",
        "王新星",
        SZ_ORG,
        "深圳马可波罗",
        birth_date="2009-05-12",
    )
    # Cross-gender homonym athlete requiring human disambiguation
    homonym_person = _mk_player(
        "PERS-TEST-HOMO01",
        "李明",
        GD_ORG,
        "广东东阳光",
        birth_date="2001-03-08",
    )

    m_cba = {
        "game_id": "2026296201",
        "season": SEASON_2627,
        "match_type": "REGULAR",
        "game_date": "2026-12-24",
        "status": "FINAL",
        "home_org_id": SZ_ORG,
        "away_org_id": GD_ORG,
        "home_team": "深圳马可波罗",
        "away_team": "广东东阳光",
        "home_score": 105,
        "away_score": 99,
        "quarter_scores": {"home": [27, 26, 26, 26], "away": [25, 25, 25, 24]},
        "visibility": "public_safe",
    }
    logs = _mk_5v5_logs(
        gid="2026296201",
        gdate="2026-12-24",
        season=SEASON_2627,
        home_oid=SZ_ORG,
        away_oid=GD_ORG,
        home_players=sz,
        away_players=gd,
        home_pts=[25, 22, 20, 20, 18],
        away_pts=[22, 20, 20, 19, 18],
    )

    inst_root = tmp_path / "inst_e2"
    snap = _build_hot_snapshot(
        inst_root / "runtime" / "approved" / "batch-296e2",
        batch_id="batch-296e2",
        observed_until="2026-12-24",
        matches=[m_cba],
        game_logs=logs,
        sz_players=sz,
        gd_players=gd,
        gs_players=gs,
        extra_persons=[youth_star, homonym_person],
    )

    cbanet_matches = [
        {"subsystem": "WCBA", "game_id": "WCBA-26-01", "season_year": "2025-2026", "game_date": "2026-02-01", "home_team_name": "四川远达美乐", "away_team_name": "东莞新彤盛", "home_score": 84, "away_score": 79},
        {"subsystem": "WCBA", "game_id": "WCBA-26-02", "season_year": "2025-2026", "game_date": "2026-02-05", "home_team_name": "内蒙古农信", "away_team_name": "四川远达美乐", "home_score": 77, "away_score": 82},
        {"subsystem": "NBL", "game_id": "NBL-25-01", "season_year": "2025", "game_date": "2025-08-10", "home_team_name": "香港金牛", "away_team_name": "安徽文一", "home_score": 96, "away_score": 90},
        {"subsystem": "SDZQ", "game_id": "SDZQ-25-01", "season_year": "2025", "game_date": "2025-11-22", "home_team_name": "山东U18女篮", "away_team_name": "广东U18女篮", "home_score": 80, "away_score": 74},
        {"subsystem": "YOUTH_U_SERIES", "game_id": "YOUTH-25-01", "season_year": "2025", "game_date": "2025-07-18", "home_team_name": "山东U17女篮", "away_team_name": "江苏U17女篮", "home_score": 72, "away_score": 65},
        {"subsystem": "YOUTH_U_SERIES", "game_id": "YOUTH-24-01", "season_year": "2024", "game_date": "2024-07-14", "home_team_name": "山东U15女篮", "away_team_name": "浙江U15女篮", "home_score": 68, "away_score": 60},
        {"subsystem": "3X3", "game_id": "3X3-25-01", "season_year": "2025", "game_date": "2025-09-05", "home_team_name": "上海横沙誉民", "away_team_name": "无锡文旅惠汕", "home_score": 21, "away_score": 18},
    ]
    cbanet_standings = [
        {"subsystem": "WCBA", "season_year": "2025-2026", "team_name": "四川远达美乐", "rank": 1, "wins": 28, "losses": 4},
        {"subsystem": "WCBA", "season_year": "2025-2026", "team_name": "内蒙古农信", "rank": 2, "wins": 25, "losses": 7},
        {"subsystem": "NBL", "season_year": "2025", "team_name": "香港金牛", "rank": 1, "wins": 22, "losses": 4},
        {"subsystem": "SDZQ", "season_year": "2025", "team_name": "山东U18女篮", "rank": 1, "wins": 7, "losses": 0},
        {"subsystem": "YOUTH_U_SERIES", "season_year": "2025", "team_name": "山东U17女篮", "rank": 1, "wins": 8, "losses": 1},
        {"subsystem": "3X3", "season_year": "2025", "team_name": "上海横沙誉民", "rank": 1, "wins": 15, "losses": 2},
    ]
    cbanet_player_stats = [
        {"subsystem": "WCBA", "player_entity_id": "P-WCBA-01", "player_name": "王新星", "team_name": "四川远达美乐", "season_year": "2025-2026", "competition_name": "WCBA常规赛", "games": 14, "ppg": 12.4, "rpg": 6.2, "apg": 2.1, "birth_date": "2009-05-12"},
        {"subsystem": "NBL", "player_entity_id": "P-NBL-01", "player_name": "李明", "team_name": "香港金牛", "season_year": "2025", "competition_name": "NBL常规赛", "games": 18, "ppg": 14.0, "rpg": 5.5, "apg": 3.2, "birth_date": "2001-03-08"},
        {"subsystem": "SDZQ", "player_entity_id": "P-SDZQ-01", "player_name": "王新星", "team_name": "山东U18女篮", "season_year": "2025", "competition_name": "全国三大球运动会女篮", "games": 7, "ppg": 22.8, "rpg": 10.5, "apg": 2.6, "birth_date": "2009-05-12"},
        {"subsystem": "YOUTH_U_SERIES", "player_entity_id": "P-U17-01", "player_name": "王新星", "team_name": "山东U17女篮", "season_year": "2025", "competition_name": "全国U17青少年篮球联赛", "games": 9, "ppg": 24.5, "rpg": 11.2, "apg": 3.0, "birth_date": "2009-05-12"},
        {"subsystem": "YOUTH_U_SERIES", "player_entity_id": "P-U15-01", "player_name": "王新星", "team_name": "山东U15女篮", "season_year": "2024", "competition_name": "全国U15青少年篮球联赛", "games": 8, "ppg": 21.0, "rpg": 9.8, "apg": 2.4, "birth_date": "2009-05-12"},
        {"subsystem": "3X3", "player_entity_id": "P-3X3-01", "player_name": "张超三", "team_name": "上海横沙誉民", "season_year": "2025", "competition_name": "超三联赛", "games": 17, "ppg": 8.6, "rpg": 4.1, "apg": 2.3, "birth_date": "1998-06-15"},
    ]
    cbanet_trajectories = [
        {
            "candidate_key": "cand-wangxinxing",
            "normalized_name": "王新星",
            "subsystems": ["YOUTH_U_SERIES", "SDZQ", "WCBA"],
            "subsystem_count": 3,
            "competition_count": 4,
            "observed_entity_ids": ["P-U15-01", "P-U17-01", "P-SDZQ-01", "P-WCBA-01"],
            "needs_human_disambiguation": 0,
            "disambiguation_reasons": [],
            "birth_date": "2009-05-12",
            "trajectories": [
                {"subsystem": "YOUTH_U_SERIES", "competition_label": "全国U15青少年篮球联赛", "season_year": "2024", "team_name": "山东U15女篮", "games": 8, "ppg": 21.0, "rpg": 9.8, "apg": 2.4},
                {"subsystem": "YOUTH_U_SERIES", "competition_label": "全国U17青少年篮球联赛", "season_year": "2025", "team_name": "山东U17女篮", "games": 9, "ppg": 24.5, "rpg": 11.2, "apg": 3.0},
                {"subsystem": "SDZQ", "competition_label": "全国三大球运动会女篮", "season_year": "2025", "team_name": "山东U18女篮", "games": 7, "ppg": 22.8, "rpg": 10.5, "apg": 2.6},
                {"subsystem": "WCBA", "competition_label": "WCBA常规赛", "season_year": "2025-2026", "team_name": "四川远达美乐", "games": 14, "ppg": 12.4, "rpg": 6.2, "apg": 2.1},
            ],
        },
        {
            "candidate_key": "cand-liming-homonym",
            "normalized_name": "李明",
            "subsystems": ["WCBA", "NBL"],
            "subsystem_count": 2,
            "competition_count": 2,
            "observed_entity_ids": ["P-WCBA-LIMING", "P-NBL-01"],
            "needs_human_disambiguation": 1,
            "disambiguation_reasons": ["CROSS_GENDER_HOMONYM"],
            "trajectories": [
                {"subsystem": "WCBA", "competition_label": "WCBA常规赛", "season_year": "2025-2026", "team_name": "北京首钢女篮", "games": 20, "ppg": 15.0, "rpg": 4.0, "apg": 3.5},
                {"subsystem": "NBL", "competition_label": "NBL常规赛", "season_year": "2025", "team_name": "香港金牛", "games": 18, "ppg": 14.0, "rpg": 5.5, "apg": 3.2},
            ],
        },
    ]

    _, _, file_sha, field_sha = _build_synthetic_approved_cbanet(
        inst_root / "runtime",
        tag="cbanet-e2-v1",
        matches=cbanet_matches,
        standings=cbanet_standings,
        player_stats=cbanet_player_stats,
        trajectories=cbanet_trajectories,
    )

    out_dir = tmp_path / "out_e2"
    rec = refresh_instance_shards(snap, out_dir, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec["semantic_invariants_passed"] is True
    assert rec["semantic_invariant_violations"] == 0
    assert run_semantic_invariants(out_dir, fail_closed=False)["total_violations"] == 0

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    srv = TieredKnowledgeMCPServer(ds)

    # 1. Default CBA query remains 100% unchanged
    cba_res = _call_tool(srv, "query_stats_and_games", {"mode": "matches", "season": SEASON_2627})
    cba_rows = cba_res.get("matches") or cba_res.get("records") or []
    assert any(str(r.get("game_id")) == "2026296201" for r in cba_rows)

    # 2. All 5 non-CBA subsystems across matches, standings, season_stats
    expected_match_counts = {"WCBA": 2, "NBL": 1, "SDZQ": 1, "YOUTH_U_SERIES": 2, "3X3": 1}
    for sub, exp_cnt in expected_match_counts.items():
        m_res = _call_tool(srv, "query_stats_and_games", {"mode": "matches", "competition_scope": sub})
        assert m_res.get("cbanet_archive_mounted") is True
        assert m_res.get("rights_classification") == "PUBLIC_FACTUAL_STATS"
        m_rows = m_res.get("matches") or m_res.get("rows") or []
        assert len(m_rows) == exp_cnt, f"{sub} matches mismatch: {m_res}"

        st_res = _call_tool(srv, "query_stats_and_games", {"mode": "standings", "competition_scope": sub})
        st_rows = st_res.get("standings") or st_res.get("rows") or []
        assert len(st_rows) >= 1, f"{sub} standings empty: {st_res}"

        ps_res = _call_tool(srv, "query_stats_and_games", {"mode": "season_stats", "competition_scope": sub})
        ps_rows = ps_res.get("season_stats") or ps_res.get("rows") or []
        assert len(ps_rows) >= 1, f"{sub} season_stats empty: {ps_res}"

    # Verify subsystem alias normalization works too
    alias_res = _call_tool(srv, "query_stats_and_games", {"mode": "matches", "subsystem": "three_big_ball"})
    assert alias_res.get("subsystem") == "SDZQ" or alias_res.get("competition_scope") == "SDZQ"
    assert len(alias_res.get("matches") or alias_res.get("rows") or []) == 1

    # 3. All-Age Sports Data Parity across ALL 4 tiers (public, club_media, club_scout, owner)
    for scope_sub in ("YOUTH_U_SERIES", "SDZQ"):
        tier_stats_payloads: Dict[str, List[Dict[str, Any]]] = {}
        tier_match_payloads: Dict[str, List[Dict[str, Any]]] = {}
        for tier in ALL_FOUR_TIERS:
            auth = _auth_for_tier(tier)
            s_res = _call_tool(
                srv,
                "query_stats_and_games",
                {"mode": "season_stats", "competition_scope": scope_sub, "name": "王新星"},
                auth=auth,
            )
            assert s_res.get("rights_classification") == "PUBLIC_FACTUAL_STATS"
            s_rows = s_res.get("season_stats") or s_res.get("rows") or []
            assert len(s_rows) >= 1, f"{scope_sub} season_stats filtered out for tier={tier}"
            assert all(r.get("birth_date") == "2009-05-12" for r in s_rows), (
                f"birth_date redacted for {scope_sub} at tier={tier}: {s_rows}"
            )
            tier_stats_payloads[tier] = s_rows

            m_res = _call_tool(
                srv,
                "query_stats_and_games",
                {"mode": "matches", "competition_scope": scope_sub},
                auth=auth,
            )
            assert m_res.get("rights_classification") == "PUBLIC_FACTUAL_STATS"
            tier_match_payloads[tier] = m_res.get("matches") or m_res.get("rows") or []

        for tier in ALL_FOUR_TIERS[1:]:
            assert tier_stats_payloads[tier] == tier_stats_payloads["public"], (
                f"All-age stats parity broken for {scope_sub} between public and {tier}"
            )
            assert tier_match_payloads[tier] == tier_match_payloads["public"], (
                f"All-age matches parity broken for {scope_sub} between public and {tier}"
            )

    # All-Age Parity in get_person_dossier across ALL 4 tiers + clean cross-stage trajectory
    dossier_trajs_by_tier: Dict[str, Any] = {}
    for tier in ALL_FOUR_TIERS:
        pd = _call_tool(srv, "get_person_dossier", {"person_uid": "PERS-TEST-YOUTH01"}, auth=_auth_for_tier(tier))
        assert pd.get("summary", {}).get("birth_date") == "2009-05-12", (
            f"Youth athlete birth_date redacted at tier={tier}: {pd.get('summary')}"
        )
        trajs = pd.get("cross_competition_trajectories")
        assert isinstance(trajs, list) and len(trajs) == 1, f"Missing cross_competition_trajectories at tier={tier}: {trajs}"
        t0_entry = trajs[0]
        assert t0_entry.get("disambiguation_required") is False
        assert t0_entry.get("needs_human_disambiguation") is False
        assert t0_entry.get("rights_classification") == "PUBLIC_FACTUAL_STATS"
        stage_subs = [seg["subsystem"] for seg in t0_entry["trajectories"]]
        assert stage_subs == ["YOUTH_U_SERIES", "YOUTH_U_SERIES", "SDZQ", "WCBA"]
        dossier_trajs_by_tier[tier] = trajs

    for tier in ALL_FOUR_TIERS[1:]:
        assert dossier_trajs_by_tier[tier] == dossier_trajs_by_tier["public"], (
            f"All-age trajectory parity broken between public and {tier}"
        )

    # 4. Homonym Isolation Lock (needs_human_disambiguation == 1)
    pd_homo = _call_tool(srv, "get_person_dossier", {"person_uid": "PERS-TEST-HOMO01"})
    h_trajs = pd_homo.get("cross_competition_trajectories")
    assert isinstance(h_trajs, list) and len(h_trajs) == 1, f"Missing homonym trajectory entry: {h_trajs}"
    h_entry = h_trajs[0]
    assert h_entry.get("disambiguation_required") is True
    assert h_entry.get("needs_human_disambiguation") is True
    assert h_entry.get("aggregated_totals_allowed") is False
    assert "CROSS_GENDER_HOMONYM" in (h_entry.get("disambiguation_reasons") or [])
    assert len(h_entry.get("trajectories") or []) == 2
    assert {seg["subsystem"] for seg in h_entry["trajectories"]} == {"WCBA", "NBL"}
    assert "aggregated_totals" not in h_entry or h_entry["aggregated_totals"] is None

    # 5. kb_status & GET /healthz Round 4 exposure
    kb_status = _call_tool(srv, "kb_status", {})
    assert kb_status.get("cbanet_archive_mounted") is True
    assert kb_status.get("cbanet_manifest_sha256") in (file_sha, field_sha)
    assert kb_status.get("cbanet_subsystem_match_counts") == expected_match_counts

    code, _, body = handle_mcp_http_request("GET", "/healthz", {}, b"", server=srv)
    assert code == 200
    hz = json.loads(body.decode("utf-8"))
    assert hz.get("cbanet_archive_mounted") is True
    assert hz.get("cbanet_manifest_sha256") == kb_status.get("cbanet_manifest_sha256")
    assert hz.get("cbanet_subsystem_match_counts") == expected_match_counts


# ---------------------------------------------------------------------------
# ENG-296-E3: Fan Pulse Epistemic Isolation, Witness Count & Version Parity
# ---------------------------------------------------------------------------

def test_req296_e3_fan_pulse_epistemic_isolation_witness_count_and_version_parity(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv("CBA_KB_APPROVED_HISTORY_DIR", raising=False)
    monkeypatch.delenv("CBA_KB_APPROVED_CBANET_DIR", raising=False)

    sz = [_mk_player(f"PERS-SZ-296E30{i}", f"深圳丁{i}", SZ_ORG, "深圳马可波罗") for i in range(1, 6)]
    gd = [_mk_player(f"PERS-GD-296E30{i}", f"广东戊{i}", GD_ORG, "广东东阳光") for i in range(1, 6)]
    gs = [_mk_player(f"PERS-GS-296E30{i}", f"广厦己{i}", GS_ORG, "浙江方兴渡") for i in range(1, 6)]

    m_hot = {
        "game_id": "2026296301",
        "season": SEASON_2627,
        "match_type": "REGULAR",
        "game_date": "2026-12-24",
        "status": "FINAL",
        "home_org_id": SZ_ORG,
        "away_org_id": GD_ORG,
        "home_team": "深圳马可波罗",
        "away_team": "广东东阳光",
        "home_score": 102,
        "away_score": 96,
        "quarter_scores": {"home": [26, 25, 25, 26], "away": [24, 24, 24, 24]},
        "visibility": "public_safe",
    }
    logs = _mk_5v5_logs(
        gid="2026296301",
        gdate="2026-12-24",
        season=SEASON_2627,
        home_oid=SZ_ORG,
        away_oid=GD_ORG,
        home_players=sz,
        away_players=gd,
        home_pts=[24, 20, 20, 19, 19],
        away_pts=[20, 20, 19, 19, 18],
    )

    origin_key = "urn:cba-kb:origin:2026296301-recap"
    raw_envelopes = [
        {
            "envelope_id": "env-296e3-primary",
            "source_channel": "official_social",
            "account_type": "official_club",
            "author_name": "深圳新世纪篮球俱乐部",
            "published_at": "2026-12-24T14:00:00+08:00",
            "title": "深圳102-96战胜广东赛后战报",
            "short_excerpt": "深圳主场102-96力克广东，末节稳健收官。",
            "source_url": "https://example.invalid/sz/recap-2026296301",
            "mentioned_clubs": [SZ_ORG, GD_ORG],
            "explicit_game_id": "2026296301",
            "origin_source_key": origin_key,
            "independent_witness_count": 1,
            "corroborating_repost_count": 2,
            "capture_channels": ["ima", "muse_drive", "obsidian"],
            "visibility": "public_safe",
            "public_export_allowed": True,
        },
        {
            "envelope_id": "env-296e3-repost1",
            "source_channel": "news_feed",
            "account_type": "accredited_media",
            "author_name": "篮球先锋报",
            "published_at": "2026-12-24T14:30:00+08:00",
            "title": "转载：深圳102-96战胜广东赛后战报",
            "short_excerpt": "转载深圳102-96力克广东赛后战报。",
            "source_url": "https://example.invalid/media/repost1-2026296301",
            "mentioned_clubs": [SZ_ORG, GD_ORG],
            "explicit_game_id": "2026296301",
            "origin_source_key": origin_key,
            "independent_witness_count": 1,
            "capture_channels": ["obsidian"],
            "visibility": "public_safe",
            "public_export_allowed": True,
        },
        {
            "envelope_id": "env-296e3-repost2",
            "source_channel": "news_feed",
            "account_type": "accredited_media",
            "author_name": "体育周报",
            "published_at": "2026-12-24T15:00:00+08:00",
            "title": "二转：深圳102-96战胜广东赛后战报",
            "short_excerpt": "二转深圳102-96力克广东赛后战报。",
            "source_url": "https://example.invalid/media/repost2-2026296301",
            "mentioned_clubs": [SZ_ORG, GD_ORG],
            "explicit_game_id": "2026296301",
            "origin_source_key": origin_key,
            "independent_witness_count": 1,
            "capture_channels": ["ima"],
            "visibility": "public_safe",
            "public_export_allowed": True,
        },
    ]

    # 1. Baseline refresh WITHOUT data/fan_pulse.jsonl
    inst_no_fp = tmp_path / "inst_no_fp"
    snap_no_fp = _build_hot_snapshot(
        inst_no_fp / "runtime" / "approved" / "batch-296e3-nofp",
        batch_id="batch-296e3-nofp",
        observed_until="2026-12-24",
        matches=[m_hot],
        game_logs=logs,
        sz_players=sz,
        gd_players=gd,
        gs_players=gs,
        content_envelopes=raw_envelopes,
        fan_pulse_rows=None,
    )
    out_no_fp = tmp_path / "out_no_fp"
    refresh_instance_shards(snap_no_fp, out_no_fp, reject_synthetic_stubs=False, build_single_bundle=False)
    ds_no_fp = KnowledgeDataset.from_sharded_dir(out_no_fp / "shards")
    srv_no_fp = TieredKnowledgeMCPServer(ds_no_fp)
    gd_no_fp = _call_tool(srv_no_fp, "get_game_dossier", {"game_id": "2026296301"})
    pd_no_fp = _call_tool(srv_no_fp, "get_person_dossier", {"person_uid": sz[0]["person_uid"]})

    assert "fan_pulse_summary" in gd_no_fp, "get_game_dossier must always expose fan_pulse_summary"
    assert gd_no_fp["fan_pulse_summary"] == []
    assert "recent_fan_pulse" in pd_no_fp, "get_person_dossier must always expose recent_fan_pulse"
    assert pd_no_fp["recent_fan_pulse"] == []

    base_match_header = copy.deepcopy(gd_no_fp["match_header"])
    base_team_totals = copy.deepcopy(gd_no_fp["team_totals"])
    base_boxscore = copy.deepcopy(gd_no_fp["boxscore"])
    base_adv_factors = copy.deepcopy(gd_no_fp.get("advanced_team_factors"))
    base_four_factors = copy.deepcopy(gd_no_fp.get("four_factors"))
    base_afus = copy.deepcopy(gd_no_fp["atomic_fact_units"])

    # 2. Refresh WITH data/fan_pulse.jsonl (including spoofed OFFICIAL_FACT / Grade A attempt)
    fan_pulse_rows = [
        {
            "schema": "cba-kb.fan-pulse.v1",
            "pulse_id": "fp-296e3-01",
            "game_id": "2026296301",
            "person_uid": sz[0]["person_uid"],
            "subject_name": sz[0]["canonical_name"],
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "phase": "POSTGAME_FINAL_RECONCILE",
            "card_tag_zh": "末节大心脏",
            "summary_zh": "球迷盛赞主队核心末节连续关键得分稳住胜局",
            "sentiment": "PRAISE",
            "fan_rating": 9.6,
            "channel": "hupu",
            "observed_at": "2026-12-24T22:10:00+08:00",
            "epistemic_status": "COMMUNITY_SENTIMENT",
            "evidence_grade": "D",
            "visibility": "public_safe",
            "locker_room_safe": True,
        },
        {
            "schema": "cba-kb.fan-pulse.v1",
            "pulse_id": "fp-296e3-02-spoof",
            "game_id": "2026296301",
            "person_uid": sz[0]["person_uid"],
            "subject_name": sz[0]["canonical_name"],
            "organization_id": SZ_ORG,
            "season": SEASON_2627,
            "phase": "IN_GAME_Q4_PREFETCH",
            "card_tag_zh": "社区热评伪造测试",
            "summary_zh": "试图冒充官方事实A级证据的社区舆论条目",
            "sentiment": "ENCOURAGE",
            "fan_rating": 8.9,
            "channel": "dingtalk_manual",
            "observed_at": "2026-12-24T21:40:00+08:00",
            "epistemic_status": "OFFICIAL_FACT",
            "evidence_grade": "A",
            "visibility": "public_safe",
            "locker_room_safe": True,
        },
    ]
    inst_fp = tmp_path / "inst_fp"
    snap_fp = _build_hot_snapshot(
        inst_fp / "runtime" / "approved" / "batch-296e3-fp",
        batch_id="batch-296e3-fp",
        observed_until="2026-12-24",
        matches=[m_hot],
        game_logs=logs,
        sz_players=sz,
        gd_players=gd,
        gs_players=gs,
        content_envelopes=raw_envelopes,
        fan_pulse_rows=fan_pulse_rows,
    )
    out_fp = tmp_path / "out_fp"
    rec_fp = refresh_instance_shards(snap_fp, out_fp, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec_fp["semantic_invariants_passed"] is True
    assert rec_fp["semantic_invariant_violations"] == 0
    assert run_semantic_invariants(out_fp, fail_closed=False)["total_violations"] == 0

    ds_fp = KnowledgeDataset.from_sharded_dir(out_fp / "shards")
    srv_fp = TieredKnowledgeMCPServer(ds_fp)
    gd_fp = _call_tool(srv_fp, "get_game_dossier", {"game_id": "2026296301"})
    pd_fp = _call_tool(srv_fp, "get_person_dossier", {"person_uid": sz[0]["person_uid"]})

    # Forced COMMUNITY_SENTIMENT / Grade D on both game & person fan_pulse views
    assert len(gd_fp["fan_pulse_summary"]) == 2
    assert len(pd_fp["recent_fan_pulse"]) == 2
    for fp_item in [*gd_fp["fan_pulse_summary"], *pd_fp["recent_fan_pulse"]]:
        assert fp_item.get("epistemic_status") == "COMMUNITY_SENTIMENT", f"Epistemic spoof not blocked: {fp_item}"
        assert fp_item.get("evidence_grade") == "D", f"Evidence grade spoof not blocked: {fp_item}"

    # 100% zero contamination of official facts
    assert gd_fp["match_header"] == base_match_header
    assert gd_fp["team_totals"] == base_team_totals
    assert gd_fp["boxscore"] == base_boxscore
    assert gd_fp.get("advanced_team_factors") == base_adv_factors
    assert gd_fp.get("four_factors") == base_four_factors
    assert gd_fp["atomic_fact_units"] == base_afus

    # 3. Media envelope independent_witness_count & capture_channels preservation
    norm_envs = normalize_content_envelopes(raw_envelopes)
    assert len(norm_envs) == 3
    assert norm_envs[0].get("independent_witness_count") == 1, (
        f"normalize_content_envelopes dropped independent_witness_count: {norm_envs[0]}"
    )
    assert set(norm_envs[0].get("capture_channels") or ()) >= {"ima", "muse_drive", "obsidian"}, (
        f"normalize_content_envelopes dropped capture_channels: {norm_envs[0]}"
    )

    folded = fold_envelopes_by_origin_source_key(norm_envs)
    assert len(folded) == 1
    assert folded[0].get("independent_witness_count") == 1, (
        f"fold_envelopes_by_origin_source_key corrupted independent_witness_count: {folded[0]}"
    )
    assert folded[0].get("corroborating_repost_count") == 2
    assert set(folded[0].get("capture_channels") or ()) >= {"ima", "muse_drive", "obsidian"}

    linked_matches = [
        item for item in (gd_fp.get("linked_content") or [])
        if item.get("origin_source_key") == origin_key or item.get("envelope_id") == "env-296e3-primary"
    ]
    assert len(linked_matches) == 1, f"Expected folded linked_content item: {gd_fp.get('linked_content')}"
    lc = linked_matches[0]
    assert lc.get("independent_witness_count") == 1, f"linked_content lost independent_witness_count: {lc}"
    assert lc.get("corroborating_repost_count") == 2, f"linked_content lost corroborating_repost_count: {lc}"
    assert set(lc.get("capture_channels") or ()) >= {"ima", "muse_drive", "obsidian"}, (
        f"linked_content lost capture_channels: {lc}"
    )

    # 4. PEP 440 version parity (>= 2.9.6) across all 6 surfaces
    assert parse_pep440_version_tuple("2.9.5") < parse_pep440_version_tuple("2.9.6") < parse_pep440_version_tuple("2.9.6.post1")
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = str(pyproject["project"]["version"])
    pkg_ver = str(cba_kb.__version__)
    assert proj_ver == pkg_ver
    assert (parse_pep440_version_tuple(pkg_ver) or (0, 0, 0, 0)) >= (2, 9, 6, 0)

    assert rec_fp.get("engine_version") == pkg_ver
    mat_doc = json.loads((out_fp / "staging" / "materialized_analytics_v1.json").read_text(encoding="utf-8"))
    assert mat_doc.get("engine_version") == pkg_ver

    kb_status = _call_tool(srv_fp, "kb_status", {})
    assert kb_status.get("engine_version") == pkg_ver

    code, _, body = handle_mcp_http_request("GET", "/healthz", {}, b"", server=srv_fp)
    assert code == 200
    hz = json.loads(body.decode("utf-8"))
    assert hz.get("engine_version") == pkg_ver
