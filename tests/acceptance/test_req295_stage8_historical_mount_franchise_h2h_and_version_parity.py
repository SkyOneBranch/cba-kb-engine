"""Frozen acceptance tests for REQ-295 (Phase 3 · Stage 8.0 · cba-kb-engine v2.9.5).

Covers:
- ENG-295-E0: Version alignment ("2.9.5"), line ceilings (mcp_domains/*.py <= 950L,
  refresh_stages/pipeline.py <= 1,050L, site_and_lineage.py <= 1,050L,
  instance_refresh.py & mcp_tools.py <= 250L, historical_mount_bridge.py <= 400L,
  franchise_h2h_and_records.py <= 480L), T2 naming ban, 15-tool lock, zero dependencies,
  KnowledgeDataset identity, and Wire Contract v3.6.0 0-byte freeze (3,071B).
- ENG-295-E1: Read-only O(1) discovery & mount of <INSTANCE_ROOT>/runtime/approved_history/current
  (sqlite3 ?mode=ro, zero -wal/-shm, zero .sqlite3 in shards/*.tar.gz), graceful degradation
  when absent or corrupt, and history_manifest_sha256 integration in same_batch_short_circuit.py
  (double-unchanged <200ms short-circuit + history-only upgrade invalidation).
- ENG-295-E2: 32-season (1995-2027) cross-cold/hot deduplicated H2H (historical_h2h_summary)
  and controlled franchise_leaderboard_chase in get_game_dossier, compare_entities,
  get_research_pack.matchup_context, and materialized_analytics_v1.json; ORG-CBA-SHENZHEN (29131)
  merges Dongguan (2005-2015) + Shenzhen (2015-present) with 100002945 Yikang 100% isolated,
  NO_BOXSCORE_OR_FORFEIT excluded from score/margin extremes, and Unknown != 0 rank suppression.
- ENG-295-E3: PEP 440 version parity ("2.9.5") across pyproject.toml, cba_kb.__version__,
  refresh_receipt.json, materialized_analytics_v1.json, kb_status, and HTTP /healthz,
  plus .postN version comparison support.
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import importlib.util
import json
import sqlite3
import tarfile
import time
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import cba_kb
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.definitions import TIERED_TOOL_DEFINITIONS
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset as FacadeKnowledgeDataset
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
YK_ORG = "ORG-CBA-HIST-SHENZHEN-YIKANG"

_PUB_AUTH = AuthContext(
    effective_tier="public",
    client_kind="test-req295",
    principal_masked="test:req295",
    authenticated=True,
)


def _require_module(dotted_name: str) -> Any:
    spec = importlib.util.find_spec(dotted_name)
    assert spec is not None, f"Missing required v2.9.5 module: {dotted_name}"
    return importlib.import_module(dotted_name)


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
    home_players: List[Dict[str, Any]],
    away_players: List[Dict[str, Any]],
    home_pts: List[int],
    away_pts: List[int],
) -> List[Dict[str, Any]]:
    logs: List[Dict[str, Any]] = []
    for idx, (p, pts) in enumerate(zip(home_players, home_pts)):
        logs.append(
            _mk_game_log(
                gid=gid, gdate=gdate, season=season,
                uid=p["person_uid"], pname=p["canonical_name"],
                oid=home_oid, opp_oid=away_oid, pts=pts, reb=4 + idx, ast=2 + idx, fg3m=1,
            )
        )
    for idx, (p, pts) in enumerate(zip(away_players, away_pts)):
        logs.append(
            _mk_game_log(
                gid=gid, gdate=gdate, season=season,
                uid=p["person_uid"], pname=p["canonical_name"],
                oid=away_oid, opp_oid=home_oid, pts=pts, reb=3 + idx, ast=2, fg3m=1,
            )
        )
    return logs


def _build_hot_snapshot(
    snap_dir: Path,
    *,
    batch_id: str,
    observed_until: str,
    matches: List[Dict[str, Any]],
    game_logs: List[Dict[str, Any]],
    sz_players: List[Dict[str, Any]],
    gd_players: List[Dict[str, Any]],
    gs_players: List[Dict[str, Any]],
) -> Path:
    orgs = [
        {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪烈豹", "short_name": "深圳马可波罗", "org_type": "CLUB", "status": "ACTIVE"},
        {"organization_id": GD_ORG, "canonical_name": "广东宏远华南虎", "short_name": "广东东阳光", "org_type": "CLUB", "status": "ACTIVE"},
        {"organization_id": GS_ORG, "canonical_name": "浙江广厦雄狮", "short_name": "浙江方兴渡", "org_type": "CLUB", "status": "ACTIVE"},
    ]
    persons = [*sz_players, *gd_players, *gs_players]
    roster = [
        *[_mk_roster_row(p["person_uid"], p["canonical_name"], SZ_ORG, "深圳马可波罗") for p in sz_players],
        *[_mk_roster_row(p["person_uid"], p["canonical_name"], GD_ORG, "广东东阳光") for p in gd_players],
        *[_mk_roster_row(p["person_uid"], p["canonical_name"], GS_ORG, "浙江方兴渡") for p in gs_players],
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
        for p in persons
    ]
    _write_json(snap_dir / "organization_profiles.json", {"schema": "cba-kb.organization-profiles.v1", "organizations": orgs})
    _write_json(snap_dir / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    _write_jsonl(snap_dir / "club_season_roster_ledger.jsonl", roster)
    _write_jsonl(snap_dir / "season_stats.jsonl", season_stats)
    _write_jsonl(snap_dir / "match_results.jsonl", matches)
    _write_jsonl(snap_dir / "game_logs" / "game_logs.jsonl", game_logs)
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


def _build_synthetic_approved_history(
    runtime_dir: Path,
    *,
    hist_tag: str = "hist-req295a1",
    matches: List[Dict[str, Any]],
    player_stats: List[Dict[str, Any]],
    person_links: List[Dict[str, Any]],
    extra_manifest_tag: str = "v1",
) -> tuple[Path, Path, str]:
    hist_root = runtime_dir / "approved_history" / hist_tag
    hist_root.mkdir(parents=True, exist_ok=True)
    db_path = hist_root / "history_index_1995_2025.sqlite3"
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute(
            """
            CREATE TABLE historical_matches (
                game_id TEXT PRIMARY KEY,
                season TEXT NOT NULL,
                season_code INTEGER NOT NULL,
                match_type TEXT NOT NULL,
                match_type_id INTEGER NOT NULL,
                date TEXT NOT NULL,
                home_team_id TEXT NOT NULL,
                away_team_id TEXT NOT NULL,
                home_org_id TEXT NOT NULL,
                away_org_id TEXT NOT NULL,
                home_team_name TEXT NOT NULL,
                away_team_name TEXT NOT NULL,
                home_score INTEGER NOT NULL,
                away_score INTEGER NOT NULL,
                boxscore_quality TEXT NOT NULL,
                exclude_from_score_extremes INTEGER NOT NULL DEFAULT 0,
                franchise_era TEXT
            );
            """
        )
        conn.execute(
            "CREATE INDEX idx_hm_pair ON historical_matches(home_org_id, away_org_id, match_type, date);"
        )
        conn.execute(
            """
            CREATE TABLE historical_player_season_stats (
                record_id TEXT PRIMARY KEY,
                provider_player_id TEXT NOT NULL,
                player_name TEXT NOT NULL,
                season TEXT NOT NULL,
                season_code INTEGER NOT NULL,
                match_type TEXT NOT NULL,
                team_id TEXT NOT NULL,
                organization_id TEXT NOT NULL,
                team_name TEXT NOT NULL,
                games_played INTEGER NOT NULL,
                points_total INTEGER NOT NULL,
                rebounds_total INTEGER NOT NULL,
                assists_total INTEGER NOT NULL,
                tpm_total INTEGER NOT NULL
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE curated_person_links (
                provider_player_id TEXT PRIMARY KEY,
                historical_name TEXT NOT NULL,
                person_uid TEXT NOT NULL,
                link_status TEXT NOT NULL,
                link_type TEXT NOT NULL,
                auto_merge_allowed INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        for m in matches:
            conn.execute(
                """
                INSERT INTO historical_matches (
                    game_id, season, season_code, match_type, match_type_id, date,
                    home_team_id, away_team_id, home_org_id, away_org_id,
                    home_team_name, away_team_name, home_score, away_score,
                    boxscore_quality, exclude_from_score_extremes, franchise_era
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    str(m["game_id"]),
                    str(m["season"]),
                    int(m["season_code"]),
                    str(m["match_type"]),
                    int(m.get("match_type_id", 2 if m["match_type"] in ("PLAYOFF", "PLAYOFFS") else 1)),
                    str(m["date"]),
                    str(m["home_team_id"]),
                    str(m["away_team_id"]),
                    str(m["home_org_id"]),
                    str(m["away_org_id"]),
                    str(m["home_team_name"]),
                    str(m["away_team_name"]),
                    int(m["home_score"]),
                    int(m["away_score"]),
                    str(m.get("boxscore_quality", "CONSERVED")),
                    int(m.get("exclude_from_score_extremes", 0)),
                    str(m.get("franchise_era", "")),
                ),
            )
        for s in player_stats:
            conn.execute(
                """
                INSERT INTO historical_player_season_stats (
                    record_id, provider_player_id, player_name, season, season_code,
                    match_type, team_id, organization_id, team_name, games_played,
                    points_total, rebounds_total, assists_total, tpm_total
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    str(s["record_id"]),
                    str(s["provider_player_id"]),
                    str(s["player_name"]),
                    str(s["season"]),
                    int(s["season_code"]),
                    str(s["match_type"]),
                    str(s["team_id"]),
                    str(s["organization_id"]),
                    str(s["team_name"]),
                    int(s["games_played"]),
                    int(s["points_total"]),
                    int(s["rebounds_total"]),
                    int(s["assists_total"]),
                    int(s["tpm_total"]),
                ),
            )
        for lk in person_links:
            conn.execute(
                """
                INSERT INTO curated_person_links (
                    provider_player_id, historical_name, person_uid, link_status, link_type, auto_merge_allowed
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (
                    str(lk["provider_player_id"]),
                    str(lk["historical_name"]),
                    str(lk["person_uid"]),
                    str(lk["link_status"]),
                    str(lk["link_type"]),
                    int(lk.get("auto_merge_allowed", 0)),
                ),
            )
        conn.commit()
        conn.execute("VACUUM;")
    finally:
        conn.close()

    db_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    manifest_doc = {
        "schema": "cba-kb.approved-history-manifest.v1",
        "cutoff_season": "2024-2025",
        "sqlite_filename": "history_index_1995_2025.sqlite3",
        "sqlite_sha256": db_sha,
        "quality_counts": {
            "total": len(matches),
            "CONSERVED": sum(1 for m in matches if m.get("boxscore_quality", "CONSERVED") == "CONSERVED"),
            "NO_BOXSCORE_OR_FORFEIT": sum(1 for m in matches if m.get("boxscore_quality") == "NO_BOXSCORE_OR_FORFEIT"),
            "HISTORICAL_BOX_DIFF": sum(1 for m in matches if m.get("boxscore_quality") == "HISTORICAL_BOX_DIFF"),
        },
        "metric_coverage_bounds": {
            "points": {"from_season": "1995-1996", "to_season": "2024-2025", "complete_for_franchise_since": "2005-2006"},
            "rebounds": {"from_season": "1995-1996", "to_season": "2024-2025", "complete_for_franchise_since": "2005-2006"},
            "assists": {"from_season": "1995-1996", "to_season": "2024-2025", "complete_for_franchise_since": "2005-2006"},
            "three_point_made": {"from_season": "2005-2006", "to_season": "2024-2025", "complete_for_franchise_since": "2005-2006"},
        },
        "revision_tag": extra_manifest_tag,
    }
    man_path = hist_root / "history_manifest.json"
    _write_json(man_path, manifest_doc)
    man_sha = hashlib.sha256(man_path.read_bytes()).hexdigest()
    cur_link = runtime_dir / "approved_history" / "current"
    if cur_link.is_symlink() or cur_link.exists():
        cur_link.unlink()
    cur_link.symlink_to(hist_root.name)
    return cur_link, db_path, man_sha


# ---------------------------------------------------------------------------
# ENG-295-E0: Governance, Version "2.9.5", Line Ceilings, T2 Naming, v3.6 Freeze
# ---------------------------------------------------------------------------

def test_req295_e0_governance_version_line_caps_t2_naming_and_contract_freeze() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = str(pyproject["project"]["version"])
    pkg_ver = str(cba_kb.__version__)
    from cba_kb.mcp_domains.upstream_health import parse_pep440_version_tuple
    assert proj_ver == pkg_ver, f"Expected pyproject version == cba_kb.__version__, got {proj_ver!r} != {pkg_ver!r}"
    assert (parse_pep440_version_tuple(pkg_ver) or (0, 0, 0, 0)) >= (2, 9, 5, 0), f"Expected cba_kb.__version__ >= '2.9.5', got {pkg_ver!r}"
    assert list(pyproject["project"].get("dependencies") or []) == [], "Runtime dependencies must remain []"
    assert len(TIERED_TOOL_DEFINITIONS) == 15, f"15-tool lock violated: {len(TIERED_TOOL_DEFINITIONS)}"
    assert FacadeKnowledgeDataset is KnowledgeDataset, "KnowledgeDataset identity lock violated"

    # Line ceilings & untouched high-risk files
    assert len((SRC_PKG / "instance_refresh.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "mcp_tools.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "refresh_stages" / "pipeline.py").read_text(encoding="utf-8").splitlines()) <= 1050
    assert len((SRC_PKG / "refresh_stages" / "site_and_lineage.py").read_text(encoding="utf-8").splitlines()) <= 1050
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

    mount_mod = _require_module("cba_kb.refresh_stages.historical_mount_bridge")
    h2h_mod = _require_module("cba_kb.mcp_domains.franchise_h2h_and_records")
    assert hasattr(mount_mod, "probe_approved_history_mount")
    assert hasattr(h2h_mod, "compare_entities")

    mount_p = SRC_PKG / "refresh_stages" / "historical_mount_bridge.py"
    h2h_p = SRC_PKG / "mcp_domains" / "franchise_h2h_and_records.py"
    assert len(mount_p.read_text(encoding="utf-8").splitlines()) <= 400
    assert len(h2h_p.read_text(encoding="utf-8").splitlines()) <= 480
    for p in (mount_p, h2h_p):
        low = p.name.lower()
        assert not low.startswith("drive")
        for bad in _T2_FORBIDDEN_SUBSTRINGS:
            assert bad not in low

    # Wire Contract v3.6.0 0-byte freeze
    raw_v36 = CONTRACT_V36_PATH.read_bytes()
    assert len(raw_v36) == 3071
    assert hashlib.sha256(raw_v36).hexdigest() == CONTRACT_V36_SHA256


# ---------------------------------------------------------------------------
# ENG-295-E1: Read-Only Mount Discovery, Zero .sqlite3 in Tarballs & Short-Circuit
# ---------------------------------------------------------------------------

def test_req295_e1_readonly_history_mount_discovery_graceful_degrade_and_short_circuit(
    tmp_path: Path, monkeypatch: Any
) -> None:
    mount_mod = _require_module("cba_kb.refresh_stages.historical_mount_bridge")

    sz = [_mk_player(f"PERS-SZ-295E10{i}", f"深圳甲{i}", SZ_ORG, "深圳马可波罗") for i in range(1, 6)]
    gd = [_mk_player(f"PERS-GD-295E10{i}", f"广东乙{i}", GD_ORG, "广东东阳光") for i in range(1, 6)]
    gs = [_mk_player(f"PERS-GS-295E10{i}", f"广厦丙{i}", GS_ORG, "浙江方兴渡") for i in range(1, 6)]

    m_hot = {
        "game_id": "2026295101",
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
        gid="2026295101", gdate="2026-12-24", season=SEASON_2627,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_players=sz, away_players=gd,
        home_pts=[22, 20, 20, 20, 20], away_pts=[20, 19, 19, 19, 19],
    )
    inst_root = tmp_path / "instance"
    snap = _build_hot_snapshot(
        inst_root / "runtime" / "approved" / "batch-295e1",
        batch_id="batch-295e1",
        observed_until="2026-12-24",
        matches=[m_hot],
        game_logs=logs,
        sz_players=sz,
        gd_players=gd,
        gs_players=gs,
    )

    # 1. Graceful degradation when approved_history/current is missing
    monkeypatch.delenv("CBA_KB_APPROVED_HISTORY_DIR", raising=False)
    out_nomount = tmp_path / "out_nomount"
    rec_nomount = refresh_instance_shards(
        snap, out_nomount, reject_synthetic_stubs=False, build_single_bundle=False
    )
    assert rec_nomount.get("historical_archive_mounted") is False
    assert rec_nomount.get("history_manifest_sha256") is None
    assert rec_nomount["semantic_invariants_passed"] is True

    # 2. Sibling auto-discovery + read-only mount + zero -wal/-shm + zero .sqlite3 in shards/*.tar.gz
    cold_matches = [
        {
            "game_id": "100008001",
            "season": "2010-2011",
            "season_code": 2010,
            "match_type": "REGULAR",
            "date": "2010-12-15",
            "home_team_id": "29131",
            "away_team_id": "29124",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team_name": "东莞新世纪",
            "away_team_name": "广东宏远",
            "home_score": 98,
            "away_score": 95,
            "boxscore_quality": "CONSERVED",
            "exclude_from_score_extremes": 0,
            "franchise_era": "DONGGUAN_2005_2015",
        }
    ]
    cur_hist, db_path, man_sha_v1 = _build_synthetic_approved_history(
        inst_root / "runtime",
        hist_tag="hist-e1-v1",
        matches=cold_matches,
        player_stats=[],
        person_links=[],
        extra_manifest_tag="v1",
    )

    # Check discovery order: explicit -> env -> sibling
    explicit_dir = tmp_path / "explicit_hist"
    explicit_dir.mkdir()
    (explicit_dir / "history_index_1995_2025.sqlite3").write_bytes(db_path.read_bytes())
    (explicit_dir / "history_manifest.json").write_bytes((cur_hist / "history_manifest.json").read_bytes())
    monkeypatch.setenv("CBA_KB_APPROVED_HISTORY_DIR", str(cur_hist))
    assert mount_mod.discover_approved_history_dir(snap, history_snapshot_dir=explicit_dir).resolve() == explicit_dir.resolve()
    assert mount_mod.discover_approved_history_dir(snap).resolve() == cur_hist.resolve()
    monkeypatch.delenv("CBA_KB_APPROVED_HISTORY_DIR", raising=False)
    assert mount_mod.discover_approved_history_dir(snap).resolve() == cur_hist.resolve()

    out_mounted = tmp_path / "out_mounted"
    rec_mounted = refresh_instance_shards(
        snap, out_mounted, reject_synthetic_stubs=False, build_single_bundle=True
    )
    assert rec_mounted.get("historical_archive_mounted") is True
    assert rec_mounted.get("history_manifest_sha256") == man_sha_v1
    assert rec_mounted["semantic_invariants_passed"] is True
    assert rec_mounted["semantic_invariant_violations"] == 0
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()
    for tgz in (out_mounted / "shards").glob("*.tar.gz"):
        with tarfile.open(tgz, "r:gz") as tf:
            assert not any(m.name.endswith(".sqlite3") for m in tf.getmembers()), f"Found .sqlite3 in {tgz}"

    # 3. Same-batch short-circuit: double unchanged <200ms vs history-only upgrade invalidation
    t0 = time.monotonic()
    sc_hit = check_unchanged_batch_short_circuit(
        snap,
        out_mounted,
        current_engine_version=cba_kb.__version__,
        reject_synthetic_stubs=False,
        build_single_bundle=True,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert sc_hit is not None, "Expected sub-200ms short-circuit hit when both hot & history are unchanged"
    assert sc_hit["noop_business_short_circuit"] is True
    assert sc_hit.get("history_manifest_sha256") == man_sha_v1
    assert sc_hit.get("historical_archive_mounted") is True
    assert elapsed_ms < 200.0

    # Upgrade ONLY approved_history/current (hot snapshot untouched!) -> short-circuit MUST invalidate
    _, _, man_sha_v2 = _build_synthetic_approved_history(
        inst_root / "runtime",
        hist_tag="hist-e1-v2",
        matches=[
            *cold_matches,
            {
                "game_id": "100008002",
                "season": "2016-2017",
                "season_code": 2016,
                "match_type": "REGULAR",
                "date": "2016-12-20",
                "home_team_id": "29131",
                "away_team_id": "29124",
                "home_org_id": SZ_ORG,
                "away_org_id": GD_ORG,
                "home_team_name": "深圳马可波罗",
                "away_team_name": "广东宏远",
                "home_score": 108,
                "away_score": 101,
                "boxscore_quality": "CONSERVED",
                "exclude_from_score_extremes": 0,
                "franchise_era": "SHENZHEN_2015_PRESENT",
            },
        ],
        player_stats=[],
        person_links=[],
        extra_manifest_tag="v2",
    )
    assert man_sha_v2 != man_sha_v1
    sc_miss = check_unchanged_batch_short_circuit(
        snap,
        out_mounted,
        current_engine_version=cba_kb.__version__,
        reject_synthetic_stubs=False,
        build_single_bundle=True,
    )
    assert sc_miss is None, "Short-circuit must invalidate when only history_manifest_sha256 changed"

    out_mounted_v2 = tmp_path / "out_mounted_v2"
    rec_v2 = refresh_instance_shards(
        snap,
        out_mounted_v2,
        previous_output_dir=out_mounted,
        reject_synthetic_stubs=False,
        build_single_bundle=True,
    )
    assert rec_v2["noop_business_short_circuit"] is False
    assert rec_v2["history_manifest_sha256"] == man_sha_v2
    ds_v2 = KnowledgeDataset.from_sharded_dir(out_mounted_v2 / "shards")
    assert ds_v2.materialized_analytics["historical_archive"]["history_manifest_sha256"] == man_sha_v2
    gd_v2 = ds_v2.tool_get_game_dossier({"game_id": "2026295101"}, _PUB_AUTH)
    assert gd_v2["historical_h2h_summary"]["all_franchise_h2h"]["total_games"] == 3


# ---------------------------------------------------------------------------
# ENG-295-E2: 32-Season H2H, 29131 Lineage, 100002945 Isolation, Forfeit Exclusion & Chase
# ---------------------------------------------------------------------------

def test_req295_e2_shenzhen_32_season_h2h_yikang_isolation_forfeit_exclusion_and_leaderboard_chase(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv("CBA_KB_APPROVED_HISTORY_DIR", raising=False)
    h2h_mod = _require_module("cba_kb.mcp_domains.franchise_h2h_and_records")

    sz = [
        _mk_player("PERS-SZ-ACTIVE1", "深圳核心甲", SZ_ORG, "深圳马可波罗"),
        _mk_player("PERS-SZ-ACTIVE2", "深圳射手乙", SZ_ORG, "深圳马可波罗"),
        *[_mk_player(f"PERS-SZ-295E20{i}", f"深圳替补{i}", SZ_ORG, "深圳马可波罗") for i in range(3, 6)],
    ]
    gd = [_mk_player(f"PERS-GD-295E20{i}", f"广东主力{i}", GD_ORG, "广东东阳光") for i in range(1, 6)]
    gs = [_mk_player(f"PERS-GS-295E20{i}", f"广厦主力{i}", GS_ORG, "浙江方兴渡") for i in range(1, 6)]

    # Cold 1995-2025 matches:
    # - 2 Dongguan-era regular + 1 Dongguan-era playoff vs Guangdong
    # - 2 Shenzhen-era regular + 1 Shenzhen-era playoff vs Guangdong
    # - 1 NO_BOXSCORE_OR_FORFEIT (20:0) vs Guangdong (must be excluded from score/margin extremes!)
    # - 1 overlapping game_id ("2024295999") also present in hot snapshot (must dedup!)
    # - 2 games of 100002945 Yikang vs Guangdong (must NEVER enter ORG-CBA-SHENZHEN H2H!)
    cold_matches = [
        {
            "game_id": "100007107",
            "season": "2001-2002",
            "season_code": 2001,
            "match_type": "REGULAR",
            "date": "2001-12-09",
            "home_team_id": "100002945",
            "away_team_id": "29124",
            "home_org_id": YK_ORG,
            "away_org_id": GD_ORG,
            "home_team_name": "深圳润讯易康",
            "away_team_name": "广东宏远",
            "home_score": 78,
            "away_score": 110,
            "boxscore_quality": "CONSERVED",
            "exclude_from_score_extremes": 0,
            "franchise_era": "YIKANG_2001_2002_ISOLATED",
        },
        {
            "game_id": "100007108",
            "season": "2001-2002",
            "season_code": 2001,
            "match_type": "REGULAR",
            "date": "2002-01-05",
            "home_team_id": "29124",
            "away_team_id": "100002945",
            "home_org_id": GD_ORG,
            "away_org_id": YK_ORG,
            "home_team_name": "广东宏远",
            "away_team_name": "深圳润讯易康",
            "home_score": 105,
            "away_score": 82,
            "boxscore_quality": "CONSERVED",
            "exclude_from_score_extremes": 0,
            "franchise_era": "YIKANG_2001_2002_ISOLATED",
        },
        {
            "game_id": "100008101",
            "season": "2008-2009",
            "season_code": 2008,
            "match_type": "REGULAR",
            "date": "2008-12-10",
            "home_team_id": "29131",
            "away_team_id": "29124",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team_name": "东莞新世纪",
            "away_team_name": "广东宏远",
            "home_score": 112,
            "away_score": 100,
            "boxscore_quality": "CONSERVED",
            "exclude_from_score_extremes": 0,
            "franchise_era": "DONGGUAN_2005_2015",
        },
        {
            "game_id": "100008102",
            "season": "2009-2010",
            "season_code": 2009,
            "match_type": "REGULAR",
            "date": "2010-01-15",
            "home_team_id": "29124",
            "away_team_id": "29131",
            "home_org_id": GD_ORG,
            "away_org_id": SZ_ORG,
            "home_team_name": "广东宏远",
            "away_team_name": "东莞新世纪",
            "home_score": 104,
            "away_score": 99,
            "boxscore_quality": "CONSERVED",
            "exclude_from_score_extremes": 0,
            "franchise_era": "DONGGUAN_2005_2015",
        },
        {
            "game_id": "100008103",
            "season": "2010-2011",
            "season_code": 2010,
            "match_type": "PLAYOFFS",
            "match_type_id": 2,
            "date": "2011-04-03",
            "home_team_id": "29131",
            "away_team_id": "29124",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team_name": "东莞新世纪",
            "away_team_name": "广东宏远",
            "home_score": 101,
            "away_score": 96,
            "boxscore_quality": "CONSERVED",
            "exclude_from_score_extremes": 0,
            "franchise_era": "DONGGUAN_2005_2015",
        },
        {
            "game_id": "100008104",
            "season": "2018-2019",
            "season_code": 2018,
            "match_type": "PLAYOFFS",
            "match_type_id": 2,
            "date": "2019-04-12",
            "home_team_id": "29124",
            "away_team_id": "29131",
            "home_org_id": GD_ORG,
            "away_org_id": SZ_ORG,
            "home_team_name": "广东东莞银行",
            "away_team_name": "深圳新世纪",
            "home_score": 115,
            "away_score": 108,
            "boxscore_quality": "CONSERVED",
            "exclude_from_score_extremes": 0,
            "franchise_era": "SHENZHEN_2015_PRESENT",
        },
        {
            "game_id": "100008105",
            "season": "2021-2022",
            "season_code": 2021,
            "match_type": "REGULAR",
            "date": "2022-01-10",
            "home_team_id": "29124",
            "away_team_id": "29131",
            "home_org_id": GD_ORG,
            "away_org_id": SZ_ORG,
            "home_team_name": "广东东莞大益",
            "away_team_name": "深圳马可波罗",
            "home_score": 20,
            "away_score": 0,
            "boxscore_quality": "NO_BOXSCORE_OR_FORFEIT",
            "exclude_from_score_extremes": 1,
            "franchise_era": "SHENZHEN_2015_PRESENT",
        },
        {
            "game_id": "100008106",
            "season": "2023-2024",
            "season_code": 2023,
            "match_type": "REGULAR",
            "date": "2024-03-01",
            "home_team_id": "29124",
            "away_team_id": "29131",
            "home_org_id": GD_ORG,
            "away_org_id": SZ_ORG,
            "home_team_name": "广东华南虎",
            "away_team_name": "深圳马可波罗",
            "home_score": 102,
            "away_score": 106,
            "boxscore_quality": "CONSERVED",
            "exclude_from_score_extremes": 0,
            "franchise_era": "SHENZHEN_2015_PRESENT",
        },
        {
            "game_id": "2024295999",
            "season": "2024-2025",
            "season_code": 2024,
            "match_type": "REGULAR",
            "date": "2024-11-20",
            "home_team_id": "29131",
            "away_team_id": "29124",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team_name": "深圳马可波罗",
            "away_team_name": "广东东阳光",
            "home_score": 90,
            "away_score": 88,
            "boxscore_quality": "CONSERVED",
            "exclude_from_score_extremes": 0,
            "franchise_era": "SHENZHEN_2015_PRESENT",
        },
    ]

    # Player leaderboard chase fixtures:
    # - Verified Legend: 3000 pts, 500 reb, 300 ast, 200 tpm
    # - PERS-SZ-ACTIVE1 (LINK_APPROVED_AUTO): 2880 cold + 100 hot = 2980 pts (gap 20 to Legend)
    #   and for rebounds: an UNMERGED_ISOLATED historical player has 900 reb -> blocks exact rank claim!
    # - Homonym "深圳核心甲" (UNMERGED_ISOLATED, pid "H-HOMO-99") has 1500 pts -> MUST NOT merge!
    cold_player_stats = [
        {
            "record_id": "hs-legend-1",
            "provider_player_id": "H-LEGEND-1",
            "player_name": "深圳名宿甲",
            "season": "2018-2019",
            "season_code": 2018,
            "match_type": "REGULAR",
            "team_id": "29131",
            "organization_id": SZ_ORG,
            "team_name": "深圳新世纪",
            "games_played": 40,
            "points_total": 3000,
            "rebounds_total": 500,
            "assists_total": 300,
            "tpm_total": 200,
        },
        {
            "record_id": "hs-active1-1",
            "provider_player_id": "H-ACT-1",
            "player_name": "深圳核心甲",
            "season": "2023-2024",
            "season_code": 2023,
            "match_type": "REGULAR",
            "team_id": "29131",
            "organization_id": SZ_ORG,
            "team_name": "深圳新世纪",
            "games_played": 45,
            "points_total": 2880,
            "rebounds_total": 400,
            "assists_total": 280,
            "tpm_total": 180,
        },
        {
            "record_id": "hs-homonym-1",
            "provider_player_id": "H-HOMO-99",
            "player_name": "深圳核心甲",
            "season": "2007-2008",
            "season_code": 2007,
            "match_type": "REGULAR",
            "team_id": "29131",
            "organization_id": SZ_ORG,
            "team_name": "东莞新世纪",
            "games_played": 30,
            "points_total": 1500,
            "rebounds_total": 900,
            "assists_total": 100,
            "tpm_total": 50,
        },
    ]
    person_links = [
        {
            "provider_player_id": "H-LEGEND-1",
            "historical_name": "深圳名宿甲",
            "person_uid": "PERS-HIST-LEGEND01",
            "link_status": "LINK_APPROVED_HUMAN",
            "link_type": "CURATED_HUMAN_WHITELIST",
            "auto_merge_allowed": 0,
        },
        {
            "provider_player_id": "H-ACT-1",
            "historical_name": "深圳核心甲",
            "person_uid": "PERS-SZ-ACTIVE1",
            "link_status": "LINK_APPROVED_AUTO",
            "link_type": "EXACT_PROVIDER_ID_MATCH",
            "auto_merge_allowed": 1,
        },
        {
            "provider_player_id": "H-HOMO-99",
            "historical_name": "深圳核心甲",
            "person_uid": "PERS-HIST-RAW-H-HOMO-99",
            "link_status": "UNMERGED_ISOLATED",
            "link_type": "NAME_CANDIDATE_MANUAL_REVIEW",
            "auto_merge_allowed": 0,
        },
    ]

    hot_matches = [
        # Duplicate game_id from cold (hot correction 94:88 replaces cold 90:88!)
        {
            "game_id": "2024295999",
            "season": SEASON_2425,
            "match_type": "REGULAR",
            "game_date": "2024-11-20",
            "status": "FINAL",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team": "深圳马可波罗",
            "away_team": "广东东阳光",
            "home_score": 94,
            "away_score": 88,
            "quarter_scores": {"home": [24, 24, 23, 23], "away": [22, 22, 22, 22]},
            "visibility": "public_safe",
        },
        {
            "game_id": "2026295201",
            "season": SEASON_2627,
            "match_type": "REGULAR",
            "game_date": "2026-12-24",
            "status": "FINAL",
            "home_org_id": SZ_ORG,
            "away_org_id": GD_ORG,
            "home_team": "深圳马可波罗",
            "away_team": "广东东阳光",
            "home_score": 118,
            "away_score": 100,
            "quarter_scores": {"home": [30, 30, 28, 30], "away": [25, 25, 25, 25]},
            "visibility": "public_safe",
        },
        {
            "game_id": "2026295202",
            "season": SEASON_2627,
            "match_type": "REGULAR",
            "game_date": "2026-12-26",
            "status": "SCHEDULED",
            "home_org_id": GD_ORG,
            "away_org_id": SZ_ORG,
            "home_team": "广东东阳光",
            "away_team": "深圳马可波罗",
            "home_score": None,
            "away_score": None,
            "visibility": "public_safe",
        },
    ]
    hot_logs = [
        *_mk_5v5_logs(
            gid="2024295999", gdate="2024-11-20", season=SEASON_2425,
            home_oid=SZ_ORG, away_oid=GD_ORG, home_players=sz, away_players=gd,
            home_pts=[24, 20, 18, 16, 16], away_pts=[20, 18, 18, 16, 16],
        ),
        *_mk_5v5_logs(
            gid="2026295201", gdate="2026-12-24", season=SEASON_2627,
            home_oid=SZ_ORG, away_oid=GD_ORG, home_players=sz, away_players=gd,
            home_pts=[38, 22, 20, 20, 18], away_pts=[22, 20, 20, 20, 18],
        ),
    ]
    inst_root = tmp_path / "inst_e2"
    snap = _build_hot_snapshot(
        inst_root / "runtime" / "approved" / "batch-295e2",
        batch_id="batch-295e2",
        observed_until="2026-12-25",
        matches=hot_matches,
        game_logs=hot_logs,
        sz_players=sz,
        gd_players=gd,
        gs_players=gs,
    )
    _build_synthetic_approved_history(
        inst_root / "runtime",
        hist_tag="hist-e2",
        matches=cold_matches,
        player_stats=cold_player_stats,
        person_links=person_links,
    )

    out_dir = tmp_path / "out_e2"
    rec = refresh_instance_shards(snap, out_dir, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec["semantic_invariants_passed"] is True
    assert rec["semantic_invariant_violations"] == 0
    inv = run_semantic_invariants(out_dir, fail_closed=False)
    assert inv["total_violations"] == 0

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    # Check materialized_analytics_v1.json directly
    mat_gd = ds.materialized_analytics["game_dossier"]["2026295201"]
    assert "historical_h2h_summary" in mat_gd
    assert "franchise_leaderboard_chase" in mat_gd

    # Final game dossier includes 2026295201 (7 cold SZ-GD after 2024295999 dedup + 1 hot FINAL 2026295201 = 8 games; Yikang 0!)
    gd_final = ds.tool_get_game_dossier({"game_id": "2026295201"}, _PUB_AUTH)
    h2h = gd_final["historical_h2h_summary"]
    assert h2h["yikang_100002945_isolated"] is True
    assert h2h["excluded_forfeit_or_disputed_count"] == 1
    assert h2h["all_franchise_h2h"]["total_games"] == 8, h2h
    assert "东莞新世纪" in h2h["franchise_scope_note_zh"]
    assert h2h["regular_season_total"]["total_games"] == 6
    assert h2h["playoff_total"]["total_games"] == 2
    assert h2h["since_2015_shenzhen_era_h2h"]["total_games"] == 5
    assert len(h2h["last_5_meetings"]) == 5
    assert all(m["game_id"] not in ("100007107", "100007108") for m in h2h["last_5_meetings"])
    # Forfeit (20:0) must NOT win min_score or max_win_margin extremes
    min_sc_game = h2h["all_franchise_h2h"]["min_score_game"]
    assert min_sc_game is not None and min_sc_game["game_id"] != "100008105"
    assert h2h["most_recent_road_meeting"]["game_id"] == "100008106"

    # Pregame SCHEDULED dossier (2026-12-26) excludes itself (still 8 prior games: 6 regular + 2 playoff)
    gd_pre = ds.tool_get_game_dossier({"game_id": "2026295202"}, _PUB_AUTH)
    h2h_pre = gd_pre["historical_h2h_summary"]
    assert h2h_pre["all_franchise_h2h"]["total_games"] == 8
    assert h2h_pre["regular_season_total"]["total_games"] == 6
    assert all(m["game_id"] != "2026295202" for m in h2h_pre["last_5_meetings"])
    assert h2h_mod.compare_entities(ds, SZ_ORG, GD_ORG, as_of="2026-12-23")["historical_h2h_summary"]["all_franchise_h2h"]["total_games"] == 7

    # Franchise leaderboard chase:
    # Active1 cold 2880 + hot (2025/2026+ only; 2024-2025 2024295999 is <= cutoff_season so check no homonym merge!)
    chase = gd_final["franchise_leaderboard_chase"]
    pts_chase = [c for c in chase if c["person_uid"] == "PERS-SZ-ACTIVE1" and c["metric"] == "points"]
    assert len(pts_chase) == 1
    pc = pts_chase[0]
    assert pc["current_total"] < 4000, "Homonym UNMERGED_ISOLATED 1500 pts must NEVER be merged!"
    assert pc["coverage_note_zh"]
    reb_chase = [c for c in chase if c["person_uid"] == "PERS-SZ-ACTIVE1" and c["metric"] == "rebounds"]
    assert len(reb_chase) == 1
    rc = reb_chase[0]
    assert rc["rank_claim_allowed"] is False, "Unmerged 900-reb player blocks exact rank claim (Unknown != 0)"
    assert rc["verified_franchise_rank"] is None

    # compare_entities & get_research_pack.matchup_context parity
    cmp_res = h2h_mod.compare_entities(ds, SZ_ORG, GD_ORG, as_of="2026-12-25")
    assert cmp_res["historical_h2h_summary"]["all_franchise_h2h"]["total_games"] == 8
    assert cmp_res["franchise_leaderboard_chase"]
    srv = TieredKnowledgeMCPServer(ds)
    pack = _call_tool(srv, "get_research_pack", {"subject": SZ_ORG, "opponent": GD_ORG, "season": SEASON_2627})
    assert pack["matchup_context"]["historical_h2h_summary"]["all_franchise_h2h"]["total_games"] == 8
    assert isinstance(pack["matchup_context"]["franchise_leaderboard_chase"], list)


# ---------------------------------------------------------------------------
# ENG-295-E3: PEP 440 Version Parity Across Receipt, /healthz & .postN Parser
# ---------------------------------------------------------------------------

def test_req295_e3_pep440_version_parity_across_receipt_healthz_and_post_parser(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv("CBA_KB_APPROVED_HISTORY_DIR", raising=False)
    uh_mod = importlib.import_module("cba_kb.mcp_domains.upstream_health")
    parse_fn = getattr(uh_mod, "parse_pep440_version_tuple", None)
    assert callable(parse_fn), "Missing parse_pep440_version_tuple in mcp_domains/upstream_health.py"
    assert parse_fn("2.9.4.post1") < parse_fn("2.9.5") < parse_fn("2.9.5.post1")
    assert parse_fn("v2.9.5") == (2, 9, 5, 0)

    sz = [_mk_player(f"PERS-SZ-295E30{i}", f"深圳戊{i}", SZ_ORG, "深圳马可波罗") for i in range(1, 6)]
    gd = [_mk_player(f"PERS-GD-295E30{i}", f"广东己{i}", GD_ORG, "广东东阳光") for i in range(1, 6)]
    gs = [_mk_player(f"PERS-GS-295E30{i}", f"广厦庚{i}", GS_ORG, "浙江方兴渡") for i in range(1, 6)]
    m1 = {
        "game_id": "2026295301",
        "season": SEASON_2627,
        "match_type": "REGULAR",
        "game_date": "2026-12-24",
        "status": "FINAL",
        "home_org_id": SZ_ORG,
        "away_org_id": GD_ORG,
        "home_team": "深圳马可波罗",
        "away_team": "广东东阳光",
        "home_score": 99,
        "away_score": 95,
        "quarter_scores": {"home": [25, 25, 24, 25], "away": [24, 24, 24, 23]},
        "visibility": "public_safe",
    }
    logs = _mk_5v5_logs(
        gid="2026295301", gdate="2026-12-24", season=SEASON_2627,
        home_oid=SZ_ORG, away_oid=GD_ORG, home_players=sz, away_players=gd,
        home_pts=[21, 20, 20, 19, 19], away_pts=[19, 19, 19, 19, 19],
    )
    inst_root = tmp_path / "inst_e3"
    snap = _build_hot_snapshot(
        inst_root / "runtime" / "approved" / "batch-295e3",
        batch_id="batch-295e3",
        observed_until="2026-12-24",
        matches=[m1],
        game_logs=logs,
        sz_players=sz,
        gd_players=gd,
        gs_players=gs,
    )
    _, _, man_sha = _build_synthetic_approved_history(
        inst_root / "runtime",
        hist_tag="hist-e3",
        matches=[],
        player_stats=[],
        person_links=[],
    )
    out_dir = tmp_path / "out_e3"
    rec = refresh_instance_shards(snap, out_dir, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec["engine_version"] == cba_kb.__version__ and (parse_fn(cba_kb.__version__) or (0, 0, 0, 0)) >= (2, 9, 5, 0)
    mat_doc = json.loads((out_dir / "staging" / "materialized_analytics_v1.json").read_text(encoding="utf-8"))
    assert mat_doc.get("engine_version") == cba_kb.__version__ and (parse_fn(cba_kb.__version__) or (0, 0, 0, 0)) >= (2, 9, 5, 0)

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    srv = TieredKnowledgeMCPServer(ds)
    kb_status = _call_tool(srv, "kb_status", {})
    assert kb_status["engine_version"] == cba_kb.__version__ and (parse_fn(cba_kb.__version__) or (0, 0, 0, 0)) >= (2, 9, 5, 0)

    code, _, body = handle_mcp_http_request("GET", "/healthz", {}, b"", server=srv)
    assert code == 200
    hz = json.loads(body.decode("utf-8"))
    assert hz.get("engine_version") == cba_kb.__version__ and (parse_fn(cba_kb.__version__) or (0, 0, 0, 0)) >= (2, 9, 5, 0)
    assert hz.get("historical_archive_mounted") is True
    assert hz.get("history_manifest_sha256") == man_sha
