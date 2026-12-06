"""REQ-268 (v2.6.8 · Stage 2.6 + Stage 3.5) Stage A frozen acceptance tests.

100% synthetic/desensitized fixtures. Zero writes to private instance, Oracle, or Google Drive.
Falsifies Release v2.6.7.post3 (032f96cff0a8c88ee372b89e56f63bcfd1820d47) across ENG-268-M1 ~ M6:
- T268-01 (M1): Numeric team_id ("29124") -> ORG-CBA-* bridge lighting up key_players/top_players
  and optional quarter_scores passthrough/sum validation (None when missing or mismatched).
- T268-02 (M2): 6 deterministic angle_candidates[] categories + inline claims[] matching
  authoritative_claims_index + causal as_of_game horizon + <5 logged players guard.
- T268-03 (M3): ContentEnvelope v1 & 3-tier deterministic Game Context Linker
  (EXACT_EXPLICIT, DETERMINISTIC_DUAL_CLUB_WINDOW, DETERMINISTIC_SINGLE_CLUB_RECAP_WINDOW),
  <=160 char public short_excerpt + source_url, and UNLINKED_MISSING_TIME / UNLINKED_AMBIGUOUS.
- T268-04 (M4): 11th read-only MCP tool `get_game_dossier` registration & end-to-end 9-key
  payload (incl. 20-player un-truncated boxscore, found=False for missing game, no .json/.jsonl).
- T268-05 (M5): Portal recent-5 cross-season fallback (2025-2026) with explicit season label,
  opponent club hyperlink & score, club recent-5 form summary & best-player column,
  get_club_roster.recent_form, and semantic_invariant_report counters.
- T268-06 (M6): Projection/MCP egress recipient_tier pre-filtering (Fail-Closed on unknown tier)
  + 100% sports equality for youth matches (CBDL/U-series) and young/rotation players under public.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import TIERED_TOOL_DEFINITIONS, KnowledgeDataset

GD_ORG = "ORG-CBA-GUANGDONG"
SD_ORG = "ORG-CBA-SHANDONG"
SZ_ORG = "ORG-CBA-SHENZHEN"
BJ_ORG = "ORG-CBA-BEIJING"
SH_ORG = "ORG-CBA-SHANGHAI"
ZJ_ORG = "ORG-CBA-ZHEJIANG"
LN_ORG = "ORG-CBA-LIAONING"
XJ_ORG = "ORG-CBA-XINJIANG"

SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

PUBLIC_AUTH = AuthContext("public", "test-req268", "test:public", True)
OWNER_AUTH = AuthContext("owner", "test-req268", "test:owner", True)
SOURCE_URL_BASE = "https://records.req268.test/official"

_CBA_NUMERIC_TEAM_IDS: Dict[str, str] = {
    GD_ORG: "29124",
    SD_ORG: "29130",
    SZ_ORG: "29125",
    BJ_ORG: "29121",
    SH_ORG: "29122",
    ZJ_ORG: "29123",
    LN_ORG: "29126",
    XJ_ORG: "29127",
}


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


def _all_21_orgs_with_numeric_ids() -> List[Dict[str, Any]]:
    orgs: List[Dict[str, Any]] = []
    for spec in _CLUB_SPECS:
        entry: Dict[str, Any] = {
            "organization_id": spec.organization_id,
            "canonical_name": spec.canonical_name,
            "short_name": spec.short_name,
            "aliases": list(dict.fromkeys([spec.canonical_name, spec.short_name, *spec.short_names, *spec.predecessors])),
            "status": spec.status,
            "seasons": [SEASON_2526, SEASON_2627] if spec.status != "HISTORICAL_DISSOLVED" else [SEASON_2526],
        }
        if spec.organization_id in _CBA_NUMERIC_TEAM_IDS:
            entry["cba_team_id"] = _CBA_NUMERIC_TEAM_IDS[spec.organization_id]
        orgs.append(entry)
    return orgs


def _init_seed(root: Path, *, observed_until: str = "2026-12-01", release_id: str = "seed-268") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "observed_until": observed_until,
            "target_season": SEASON_2627,
            "schema_version": "2.6.8",
        },
    )
    _write_json(root / "organization_profiles.json", {"organizations": _all_21_orgs_with_numeric_ids()})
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
    org_id: str = GD_ORG,
    birth_date: str = "2000-03-15",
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


def _roster_entry(uid: str, name: str, *, org_id: str = GD_ORG, ev_sha: str, season: str = SEASON_2627) -> Dict[str, Any]:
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


def _game_log_row(
    *,
    record_id: str,
    game_id: str,
    game_date: str,
    person_uid: str,
    player_name: str,
    team_id: str,
    opponent_team_id: str,
    ev_sha: str,
    season: str = SEASON_2627,
    team_name: Optional[str] = None,
    opponent_team_name: Optional[str] = None,
    club: Optional[str] = None,
    opponent: Optional[str] = None,
    home_away: Optional[str] = None,
    points: int = 18,
    rebounds: int = 6,
    assists: int = 4,
    three_point_made: int = 2,
    three_point_attempted: int = 5,
    free_throws_made: int = 2,
    free_throws_attempted: int = 3,
    turnovers: int = 2,
    match_type: str = "常规赛",
    competition: str = "CBA",
    captured_at: str = "2026-12-06T12:00:00Z",
    extra_fields: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    rem = max(0, points - 3 * three_point_made - free_throws_made)
    fgm = three_point_made + (rem // 2)
    fga = max(fgm + 3, three_point_attempted + 4)
    row: Dict[str, Any] = {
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
        "match_type": match_type,
        "game_id": game_id,
        "game_date": game_date,
        "round_label": "第12轮",
        "home_away": home_away,
        "team_id": team_id,
        "team_name": team_name,
        "club": club,
        "opponent_team_id": opponent_team_id,
        "opponent_team_name": opponent_team_name,
        "opponent": opponent,
        "did_not_play": False,
        "captured_at": captured_at,
        "metrics": {
            "minutes_played": 30.0,
            "points": points,
            "rebounds": rebounds,
            "assists": assists,
            "steals": 1,
            "blocks": 1,
            "turnovers": turnovers,
            "field_goals_attempted": fga,
            "field_goals_made": fgm,
            "three_point_attempted": three_point_attempted,
            "three_point_made": three_point_made,
            "free_throws_attempted": free_throws_attempted,
            "free_throws_made": free_throws_made,
        },
        "provenance": {
            "source_url": f"{SOURCE_URL_BASE}/games/{game_id}",
            "raw_sha256": ev_sha,
            "captured_at": captured_at,
        },
        "rights": {"classification": "PUBLIC_FACTUAL_STATS", "public_export_allowed": True},
    }
    if extra_fields:
        row.update(extra_fields)
    return row


def _match_row(
    *,
    game_id: str,
    game_date: str,
    home_org_id: str,
    away_org_id: str,
    home_score: Optional[int],
    away_score: Optional[int],
    ev_sha: str,
    home_team: Optional[str] = None,
    away_team: Optional[str] = None,
    home_team_name: Optional[str] = None,
    away_team_name: Optional[str] = None,
    quarter_scores: Optional[Dict[str, Any]] = None,
    season: str = SEASON_2627,
    round_label: str = "第12轮",
    match_type: str = "常规赛",
    competition: str = "CBA",
    status: str = "FINAL",
    captured_at: str = "2026-12-06T12:00:00Z",
) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "schema": "cba-kb.match-result.v1",
        "record_id": f"match:{game_id}:{captured_at}",
        "game_id": game_id,
        "competition": competition,
        "season": season,
        "match_type": match_type,
        "round_label": round_label,
        "game_date": game_date,
        "status": status,
        "home_org_id": home_org_id,
        "away_org_id": away_org_id,
        "home_team": home_team,
        "away_team": away_team,
        "home_team_name": home_team_name,
        "away_team_name": away_team_name,
        "home_score": home_score,
        "away_score": away_score,
        "venue": "合成测试体育馆",
        "captured_at": captured_at,
        "source_url": f"{SOURCE_URL_BASE}/matches/{game_id}",
        "raw_sha256": ev_sha,
    }
    if quarter_scores is not None:
        row["quarter_scores"] = quarter_scores
    return row


def _call_jsonrpc(server: TieredKnowledgeMCPServer, tool_name: str, arguments: Dict[str, Any], auth: AuthContext = PUBLIC_AUTH) -> Dict[str, Any]:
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
    text = resp["result"]["content"][0]["text"]
    return json.loads(text)


# ---------------------------------------------------------------------------
# T268-01 (ENG-268-M1): Numeric team_id bridge + quarter_scores contract
# ---------------------------------------------------------------------------


def test_t268_01_m1_numeric_team_id_bridge_and_quarter_scores_contract(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_m1")
    batch = tmp_path / "batch_m1"
    ev = _write_evidence(batch, "synthetic M1 numeric team_id bridge and quarter_scores evidence")

    gd_players = [
        ("PERS-268m10000001", "合成粤将甲", 26, 5, 7),
        ("PERS-268m10000002", "合成粤将乙", 19, 8, 3),
        ("PERS-268m10000003", "合成粤将丙", 14, 4, 2),
        ("PERS-268m10000004", "合成粤将丁", 11, 3, 1),
        ("PERS-268m10000005", "合成粤将戊", 8, 2, 1),
    ]
    sd_players = [
        ("PERS-268m10000011", "合成鲁将甲", 22, 6, 9),
        ("PERS-268m10000012", "合成鲁将乙", 18, 7, 2),
        ("PERS-268m10000013", "合成鲁将丙", 15, 5, 3),
        ("PERS-268m10000014", "合成鲁将丁", 10, 4, 1),
        ("PERS-268m10000015", "合成鲁将戊", 7, 3, 1),
    ]

    persons = [
        *[_person_entry(uid, name, org_id=GD_ORG) for uid, name, *_ in gd_players],
        *[_person_entry(uid, name, org_id=SD_ORG) for uid, name, *_ in sd_players],
    ]
    rosters = [
        *[_roster_entry(uid, name, org_id=GD_ORG, ev_sha=ev) for uid, name, *_ in gd_players],
        *[_roster_entry(uid, name, org_id=SD_ORG, ev_sha=ev) for uid, name, *_ in sd_players],
    ]

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-m1", "observed_until": "2026-12-06", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-06T06:00:00Z"))
    _write_json(batch / "organization_profiles.json", {"organizations": _all_21_orgs_with_numeric_ids()})
    _write_json(batch / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", rosters)

    # 3 FINAL games matching real production shape:
    # home_org_id/away_org_id set, home_team=None, away_team=None, home_team_name/away_team_name set.
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            _match_row(
                game_id="GAME-268-M1-VALID-QS",
                game_date="2026-12-05",
                home_org_id=GD_ORG,
                away_org_id=SD_ORG,
                home_team=None,
                away_team=None,
                home_team_name="广东东阳光",
                away_team_name="山东高速",
                home_score=108,
                away_score=101,
                quarter_scores={"home": [28, 25, 30, 25], "away": [24, 27, 26, 24], "overtime_periods": 0},
                ev_sha=ev,
            ),
            _match_row(
                game_id="GAME-268-M1-MISSING-QS",
                game_date="2026-12-03",
                home_org_id=GD_ORG,
                away_org_id=SD_ORG,
                home_team=None,
                away_team=None,
                home_team_name="广东东阳光",
                away_team_name="山东高速",
                home_score=96,
                away_score=90,
                quarter_scores=None,
                ev_sha=ev,
            ),
            _match_row(
                game_id="GAME-268-M1-BAD-QS",
                game_date="2026-12-01",
                home_org_id=GD_ORG,
                away_org_id=SD_ORG,
                home_team=None,
                away_team=None,
                home_team_name="广东东阳光",
                away_team_name="山东高速",
                home_score=100,
                away_score=95,
                quarter_scores={"home": [20, 20, 20, 20], "away": [20, 20, 20, 20], "overtime_periods": 0},
                ev_sha=ev,
            ),
        ],
    )

    game_logs: List[Dict[str, Any]] = []
    for gid, gdate in (
        ("GAME-268-M1-VALID-QS", "2026-12-05"),
        ("GAME-268-M1-MISSING-QS", "2026-12-03"),
        ("GAME-268-M1-BAD-QS", "2026-12-01"),
    ):
        for uid, name, pts, reb, ast in gd_players:
            game_logs.append(
                _game_log_row(
                    record_id=f"gl:{gid}:{uid}",
                    game_id=gid,
                    game_date=gdate,
                    person_uid=uid,
                    player_name=name,
                    team_id="29124",
                    opponent_team_id="29130",
                    team_name=None,
                    opponent_team_name=None,
                    club="广东东阳光",
                    opponent="山东高速",
                    home_away=None,
                    ev_sha=ev,
                    points=pts,
                    rebounds=reb,
                    assists=ast,
                )
            )
        for uid, name, pts, reb, ast in sd_players:
            game_logs.append(
                _game_log_row(
                    record_id=f"gl:{gid}:{uid}",
                    game_id=gid,
                    game_date=gdate,
                    person_uid=uid,
                    player_name=name,
                    team_id="29130",
                    opponent_team_id="29124",
                    team_name=None,
                    opponent_team_name=None,
                    club="山东高速",
                    opponent="广东东阳光",
                    home_away=None,
                    ev_sha=ev,
                    points=pts,
                    rebounds=reb,
                    assists=ast,
                )
            )

    _write_jsonl(batch / "game_logs" / "season_2026_2027.jsonl", game_logs)
    _write_manifest(batch)

    out = tmp_path / "out_m1"
    refresh_instance_shards(batch, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)

    matches_res = _call_jsonrpc(server, "query_stats_and_games", {"mode": "matches", "status": "FINAL"})
    by_gid = {m["game_id"]: m for m in matches_res["matches"]}

    valid_m = by_gid["GAME-268-M1-VALID-QS"]
    assert len(valid_m["key_players"]["home"]) >= 1
    assert len(valid_m["key_players"]["away"]) >= 1
    assert valid_m["key_players"]["home"][0]["player_name"] == "合成粤将甲"
    assert valid_m["key_players"]["away"][0]["player_name"] == "合成鲁将甲"
    assert valid_m.get("quarter_scores") == {"home": [28, 25, 30, 25], "away": [24, 27, 26, 24], "overtime_periods": 0}

    assert by_gid["GAME-268-M1-MISSING-QS"].get("quarter_scores") is None
    assert by_gid["GAME-268-M1-BAD-QS"].get("quarter_scores") is None

    # Also verify get_game_dossier reflects the exact same bridged top_players & quarter_scores contract
    dossier_valid = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M1-VALID-QS"})
    assert dossier_valid["found"] is True
    assert len(dossier_valid["top_players"]["home"]) == 3
    assert len(dossier_valid["top_players"]["away"]) == 3
    assert dossier_valid["quarter_scores"] == {"home": [28, 25, 30, 25], "away": [24, 27, 26, 24], "overtime_periods": 0}
    assert dossier_valid["match_header"]["roster_completeness"] == "FULL"

    dossier_missing_qs = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M1-MISSING-QS"})
    assert dossier_missing_qs["quarter_scores"] is None

    dossier_bad_qs = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M1-BAD-QS"})
    assert dossier_bad_qs["quarter_scores"] is None
    assert dossier_bad_qs["match_header"].get("quarter_scores_status") == "MISMATCH_DROPPED"


# ---------------------------------------------------------------------------
# T268-02 (ENG-268-M2): 6 deterministic angle_candidates + claims + causality
# ---------------------------------------------------------------------------


def test_t268_02_m2_six_angle_candidates_claims_index_and_causal_horizon(tmp_path: Path) -> None:
    from cba_kb import game_analytics  # noqa: F401  (expected in v2.6.8)

    seed_dir = _init_seed(tmp_path / "seed_m2")
    batch = tmp_path / "batch_m2"
    ev = _write_evidence(batch, "synthetic M2 angle_candidates causal sequence evidence")

    gd_players = [
        ("PERS-268m20000001", "合成粤星", 22),
        ("PERS-268m20000002", "合成粤二", 18),
        ("PERS-268m20000003", "合成粤三", 15),
        ("PERS-268m20000004", "合成粤四", 12),
        ("PERS-268m20000005", "合成粤五", 10),
    ]
    sd_players = [
        ("PERS-268m20000011", "合成鲁星", 20),
        ("PERS-268m20000012", "合成鲁二", 16),
        ("PERS-268m20000013", "合成鲁三", 14),
        ("PERS-268m20000014", "合成鲁四", 11),
        ("PERS-268m20000015", "合成鲁五", 9),
    ]
    persons = [
        *[_person_entry(uid, name, org_id=GD_ORG) for uid, name, _ in gd_players],
        *[_person_entry(uid, name, org_id=SD_ORG) for uid, name, _ in sd_players],
    ]
    rosters = [
        *[_roster_entry(uid, name, org_id=GD_ORG, ev_sha=ev) for uid, name, _ in gd_players],
        *[_roster_entry(uid, name, org_id=SD_ORG, ev_sha=ev) for uid, name, _ in sd_players],
    ]

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-m2", "observed_until": "2026-12-12", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-12T06:00:00Z"))
    _write_json(batch / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", rosters)

    # Standings snapshot: GD rank 1 (10-1, 0.909), SD rank 15 (2-9, 0.182) -> rank gap 14 >= 6, win% gap 0.727 >= 0.200
    _write_jsonl(
        batch / "club_season_standings.jsonl",
        [
            {"organization_id": GD_ORG, "season": SEASON_2627, "season_team_name": "广东东阳光", "wins": 10, "losses": 1, "rank": 1, "source_url": f"{SOURCE_URL_BASE}/st-gd", "regular_raw_sha256": ev},
            {"organization_id": SD_ORG, "season": SEASON_2627, "season_team_name": "山东高速", "wins": 2, "losses": 9, "rank": 15, "source_url": f"{SOURCE_URL_BASE}/st-sd", "regular_raw_sha256": ev},
        ],
    )

    # Chronological sequence:
    # Games 1..4: GD beats SD (GD builds 4-game streak; star scores 20, 22, 24, 21)
    # Game 5 (partial logs): SD has only 3 logged players -> team_totals must NOT fabricate 0 sum
    # Game 6 (big game): SD (rank 15) upsets GD (rank 1), star on SD explodes for 36 pts (season high >= 2 prior games, 30+),
    #                    GD dominates rebounds (+15) and hits 15 3PM -> triggers TEAM_TOTALS_GAP, STREAK, RECENT_5_FORM, STANDINGS_DELTA, PLAYER_MILESTONE, UPSET
    # Game 7 (future game): GD wins again -> MUST NOT leak into Game 6's or Game 3's angle_candidates
    matches: List[Dict[str, Any]] = []
    game_logs: List[Dict[str, Any]] = []

    schedule = [
        ("GAME-268-M2-01", "2026-12-01", GD_ORG, SD_ORG, 102, 92, 20, 18, 5, 5),
        ("GAME-268-M2-02", "2026-12-03", GD_ORG, SD_ORG, 105, 95, 22, 19, 5, 5),
        ("GAME-268-M2-03", "2026-12-05", GD_ORG, SD_ORG, 108, 96, 24, 20, 5, 5),
        ("GAME-268-M2-04", "2026-12-07", GD_ORG, SD_ORG, 110, 99, 21, 21, 5, 5),
        ("GAME-268-M2-05-PARTIAL", "2026-12-09", GD_ORG, SD_ORG, 99, 88, 20, 17, 5, 3),
        ("GAME-268-M2-06-UPSET", "2026-12-10", GD_ORG, SD_ORG, 101, 104, 19, 36, 5, 5),
        ("GAME-268-M2-07-FUTURE", "2026-12-12", GD_ORG, SD_ORG, 115, 90, 42, 15, 5, 5),
    ]

    for gid, gdate, h_org, a_org, h_sc, a_sc, gd_star_pts, sd_star_pts, gd_n, sd_n in schedule:
        matches.append(
            _match_row(
                game_id=gid,
                game_date=gdate,
                home_org_id=h_org,
                away_org_id=a_org,
                home_team_name="广东东阳光",
                away_team_name="山东高速",
                home_score=h_sc,
                away_score=a_sc,
                ev_sha=ev,
            )
        )
        for idx, (uid, name, base_pts) in enumerate(gd_players[:gd_n]):
            pts = gd_star_pts if idx == 0 else base_pts
            reb = 12 if (gid == "GAME-268-M2-06-UPSET" and idx == 0) else 6
            tp_m = 5 if (gid == "GAME-268-M2-06-UPSET" and idx < 3) else 2
            game_logs.append(
                _game_log_row(
                    record_id=f"gl:{gid}:{uid}",
                    game_id=gid,
                    game_date=gdate,
                    person_uid=uid,
                    player_name=name,
                    team_id=_CBA_NUMERIC_TEAM_IDS[GD_ORG],
                    opponent_team_id=_CBA_NUMERIC_TEAM_IDS[SD_ORG],
                    club="广东东阳光",
                    opponent="山东高速",
                    ev_sha=ev,
                    points=pts,
                    rebounds=reb,
                    assists=5,
                    three_point_made=tp_m,
                    three_point_attempted=max(tp_m + 2, 6),
                )
            )
        for idx, (uid, name, base_pts) in enumerate(sd_players[:sd_n]):
            pts = sd_star_pts if idx == 0 else base_pts
            reb = 3 if gid == "GAME-268-M2-06-UPSET" else 5
            game_logs.append(
                _game_log_row(
                    record_id=f"gl:{gid}:{uid}",
                    game_id=gid,
                    game_date=gdate,
                    person_uid=uid,
                    player_name=name,
                    team_id=_CBA_NUMERIC_TEAM_IDS[SD_ORG],
                    opponent_team_id=_CBA_NUMERIC_TEAM_IDS[GD_ORG],
                    club="山东高速",
                    opponent="广东东阳光",
                    ev_sha=ev,
                    points=pts,
                    rebounds=reb,
                    assists=4,
                )
            )

    _write_jsonl(batch / "match_results.jsonl", matches)
    _write_jsonl(batch / "game_logs" / "season_2026_2027.jsonl", game_logs)
    _write_manifest(batch)

    out = tmp_path / "out_m2"
    refresh_instance_shards(batch, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)

    dossier_upset = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M2-06-UPSET"})
    assert dossier_upset["found"] is True
    angles = dossier_upset["angle_candidates"]
    categories = {a["category"] for a in angles}
    expected_6 = {"TEAM_TOTALS_GAP", "STREAK", "RECENT_5_FORM", "STANDINGS_DELTA", "PLAYER_MILESTONE", "UPSET"}
    assert expected_6.issubset(categories), f"Missing angle categories: {expected_6 - categories}"

    claims_index = dossier_upset["authoritative_claims_index"]
    assert isinstance(claims_index, dict) and len(claims_index) > 0
    for angle in angles:
        assert angle.get("claims"), f"Angle {angle.get('angle_id')} must have non-empty claims"
        for claim in angle["claims"]:
            assert {"entity", "entity_id", "metric", "value"}.issubset(claim.keys())
            lookup_key = f"{claim['entity_id']}.{claim['metric']}"
            assert lookup_key in claims_index, f"Claim key {lookup_key} missing from authoritative_claims_index"
            assert claims_index[lookup_key] == claim["value"]

    # Causal horizon: Game 3 must reflect GD's 3-game streak (NOT 5-game streak from future games)
    dossier_g3 = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M2-03"})
    g3_streak_claims = [
        c
        for a in dossier_g3["angle_candidates"]
        if a["category"] == "STREAK"
        for c in a["claims"]
        if c["entity_id"] == GD_ORG and c["metric"] == "win_streak"
    ]
    assert g3_streak_claims and g3_streak_claims[0]["value"] == 3
    # Game 7's 42-point performance must NOT leak into Game 6's authoritative_claims_index
    assert dossier_upset["authoritative_claims_index"].get("PERS-268m20000001.pts") == 19

    # Partial logs (< 5 logged players on SD in Game 5) must NOT fabricate 0 team totals
    dossier_partial = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M2-05-PARTIAL"})
    assert dossier_partial["team_totals"]["status"] == "INSUFFICIENT_LOGS"


# ---------------------------------------------------------------------------
# T268-03 (ENG-268-M3): ContentEnvelope v1 & 3-tier Game Context Linker
# ---------------------------------------------------------------------------


def test_t268_03_m3_content_envelope_v1_and_deterministic_game_context_linker(tmp_path: Path) -> None:
    from cba_kb import content_envelope  # noqa: F401  (expected in v2.6.8)

    seed_dir = _init_seed(tmp_path / "seed_m3")
    batch = tmp_path / "batch_m3"
    ev = _write_evidence(batch, "synthetic M3 content envelope and deterministic linker evidence")

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-m3", "observed_until": "2026-12-08", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-08T06:00:00Z"))
    _write_json(batch / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": []})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", [])

    _write_jsonl(
        batch / "match_results.jsonl",
        [
            # Isolated game on 2026-12-01 (GD vs SD)
            _match_row(
                game_id="GAME-268-M3-G1",
                game_date="2026-12-01",
                home_org_id=GD_ORG,
                away_org_id=SD_ORG,
                home_team_name="广东东阳光",
                away_team_name="山东高速",
                home_score=108,
                away_score=101,
                ev_sha=ev,
            ),
            # Back-to-back games for SZ on 2026-12-05 and 2026-12-06 (ambiguous single-club window)
            _match_row(
                game_id="GAME-268-M3-B2B-1",
                game_date="2026-12-05",
                home_org_id=SZ_ORG,
                away_org_id=BJ_ORG,
                home_team_name="深圳马可波罗",
                away_team_name="北京北汽",
                home_score=95,
                away_score=90,
                ev_sha=ev,
            ),
            _match_row(
                game_id="GAME-268-M3-B2B-2",
                game_date="2026-12-06",
                home_org_id=SZ_ORG,
                away_org_id=SH_ORG,
                home_team_name="深圳马可波罗",
                away_team_name="上海久事",
                home_score=99,
                away_score=97,
                ev_sha=ev,
            ),
        ],
    )

    long_excerpt = "这是一段超过两百字的赛后复盘长摘录用于测试公开层强制截断边界，" * 7
    assert len(long_excerpt) > 160

    envelopes = [
        {
            "envelope_id": "ENV-268-EXPLICIT",
            "source_channel": "curated_workbench",
            "account_type": "reporter",
            "author_name": "跟队记者甲",
            "published_at": "2026-12-01T22:30:00+08:00",
            "title": "明确指定场次的赛后手记",
            "short_excerpt": long_excerpt,
            "source_url": "https://media.example.test/recap/explicit",
            "mentioned_clubs": ["广东东阳光"],
            "mentioned_persons": [],
            "explicit_game_id": "GAME-268-M3-G1",
            "sensitivity_domain": "public",
        },
        {
            "envelope_id": "ENV-268-DUAL",
            "source_channel": "media_rss",
            "account_type": "accredited_media",
            "author_name": "篮球媒体RSS",
            "published_at": "2026-12-01T23:10:00+08:00",
            "title": "广东东阳光主场力克山东高速",
            "short_excerpt": "广东东阳光在主场108比101战胜山东高速。",
            "source_url": "https://media.example.test/recap/dual",
            "mentioned_clubs": ["广东东阳光", "山东高速"],
            "mentioned_persons": [],
            "sensitivity_domain": "public",
        },
        {
            "envelope_id": "ENV-268-SINGLE-RECAP",
            "source_channel": "official_social",
            "account_type": "official_club",
            "author_name": "山东高速篮球俱乐部",
            "published_at": "2026-12-02T09:00:00+08:00",
            "title": "客场惜败，继续总结",
            "short_excerpt": "球队昨晚客场作战拼尽全力，下一场继续加油。",
            "source_url": "https://weibo.example.test/sd/recap",
            "mentioned_clubs": ["山东高速"],
            "mentioned_persons": [],
            "sensitivity_domain": "public",
        },
        {
            "envelope_id": "ENV-268-NO-TIME",
            "source_channel": "official_social",
            "account_type": "official_club",
            "author_name": "广东宏远篮球俱乐部",
            "published_at": None,
            "title": "缺少发布时间的动态",
            "short_excerpt": "广东东阳光训练备战中。",
            "source_url": "https://weibo.example.test/gd/notime",
            "mentioned_clubs": ["广东东阳光", "山东高速"],
            "mentioned_persons": [],
            "sensitivity_domain": "public",
        },
        {
            "envelope_id": "ENV-268-B2B-AMBIG",
            "source_channel": "official_social",
            "account_type": "official_club",
            "author_name": "深圳新世纪烈豹",
            "published_at": "2026-12-06T22:00:00+08:00",
            "title": "连续主场作战感谢球迷支持",
            "short_excerpt": "深圳马可波罗连续两天主场作战取得胜利。",
            "source_url": "https://weibo.example.test/sz/b2b",
            "mentioned_clubs": ["深圳马可波罗"],
            "mentioned_persons": [],
            "sensitivity_domain": "public",
        },
    ]
    _write_jsonl(batch / "content_envelopes.jsonl", envelopes)
    _write_manifest(batch)

    out = tmp_path / "out_m3"
    refresh_instance_shards(batch, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)

    g1 = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M3-G1"})
    linked_g1 = {item["envelope_id"]: item for item in g1["linked_content"]}
    assert set(linked_g1.keys()) == {"ENV-268-EXPLICIT", "ENV-268-DUAL", "ENV-268-SINGLE-RECAP"}

    assert linked_g1["ENV-268-EXPLICIT"]["link_rule"] == "EXACT_EXPLICIT"
    assert linked_g1["ENV-268-EXPLICIT"]["link_confidence"] == pytest.approx(1.0)
    assert len(linked_g1["ENV-268-EXPLICIT"]["short_excerpt"]) <= 160
    assert linked_g1["ENV-268-EXPLICIT"]["source_url"] == "https://media.example.test/recap/explicit"

    assert linked_g1["ENV-268-DUAL"]["link_rule"] == "DETERMINISTIC_DUAL_CLUB_WINDOW"
    assert linked_g1["ENV-268-DUAL"]["link_confidence"] == pytest.approx(0.95)

    assert linked_g1["ENV-268-SINGLE-RECAP"]["link_rule"] == "DETERMINISTIC_SINGLE_CLUB_RECAP_WINDOW"
    assert linked_g1["ENV-268-SINGLE-RECAP"]["link_confidence"] == pytest.approx(0.85)

    # Undated and back-to-back ambiguous envelopes must NEVER be forced into single-game linked_content
    b2b1 = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M3-B2B-1"})
    b2b2 = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M3-B2B-2"})
    assert all(item["envelope_id"] not in {"ENV-268-NO-TIME", "ENV-268-B2B-AMBIG"} for item in g1["linked_content"])
    assert all(item["envelope_id"] != "ENV-268-B2B-AMBIG" for item in b2b1["linked_content"])
    assert all(item["envelope_id"] != "ENV-268-B2B-AMBIG" for item in b2b2["linked_content"])


# ---------------------------------------------------------------------------
# T268-04 (ENG-268-M4): 11th MCP tool get_game_dossier end-to-end
# ---------------------------------------------------------------------------


def test_t268_04_m4_eleventh_mcp_tool_get_game_dossier_end_to_end(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_m4")
    batch = tmp_path / "batch_m4"
    ev = _write_evidence(batch, "synthetic M4 20-player full boxscore and get_game_dossier evidence")

    home_roster = [(f"PERS-268m4h{i:04d}", f"合成主将{i:02d}", 24 - i) for i in range(10)]
    away_roster = [(f"PERS-268m4a{i:04d}", f"合成客将{i:02d}", 23 - i) for i in range(10)]
    persons = [
        *[_person_entry(uid, name, org_id=GD_ORG) for uid, name, _ in home_roster],
        *[_person_entry(uid, name, org_id=SD_ORG) for uid, name, _ in away_roster],
    ]
    rosters = [
        *[_roster_entry(uid, name, org_id=GD_ORG, ev_sha=ev) for uid, name, _ in home_roster],
        *[_roster_entry(uid, name, org_id=SD_ORG, ev_sha=ev) for uid, name, _ in away_roster],
    ]

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-m4", "observed_until": "2026-12-06", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-06T06:00:00Z"))
    _write_json(batch / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", rosters)
    _write_jsonl(
        batch / "club_season_standings.jsonl",
        [
            {"organization_id": GD_ORG, "season": SEASON_2627, "season_team_name": "广东东阳光", "wins": 9, "losses": 2, "rank": 2, "source_url": f"{SOURCE_URL_BASE}/st-gd", "regular_raw_sha256": ev},
            {"organization_id": SD_ORG, "season": SEASON_2627, "season_team_name": "山东高速", "wins": 6, "losses": 5, "rank": 7, "source_url": f"{SOURCE_URL_BASE}/st-sd", "regular_raw_sha256": ev},
        ],
    )
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            _match_row(
                game_id="GAME-268-M4-FULL20",
                game_date="2026-12-05",
                home_org_id=GD_ORG,
                away_org_id=SD_ORG,
                home_team_name="广东东阳光",
                away_team_name="山东高速",
                home_score=115,
                away_score=105,
                ev_sha=ev,
            )
        ],
    )

    logs: List[Dict[str, Any]] = []
    for uid, name, pts in home_roster:
        logs.append(
            _game_log_row(
                record_id=f"gl:m4:{uid}",
                game_id="GAME-268-M4-FULL20",
                game_date="2026-12-05",
                person_uid=uid,
                player_name=name,
                team_id=_CBA_NUMERIC_TEAM_IDS[GD_ORG],
                opponent_team_id=_CBA_NUMERIC_TEAM_IDS[SD_ORG],
                club="广东东阳光",
                opponent="山东高速",
                ev_sha=ev,
                points=pts,
            )
        )
    for uid, name, pts in away_roster:
        logs.append(
            _game_log_row(
                record_id=f"gl:m4:{uid}",
                game_id="GAME-268-M4-FULL20",
                game_date="2026-12-05",
                person_uid=uid,
                player_name=name,
                team_id=_CBA_NUMERIC_TEAM_IDS[SD_ORG],
                opponent_team_id=_CBA_NUMERIC_TEAM_IDS[GD_ORG],
                club="山东高速",
                opponent="广东东阳光",
                ev_sha=ev,
                points=pts,
            )
        )
    _write_jsonl(batch / "game_logs" / "season_2026_2027.jsonl", logs)
    _write_manifest(batch)

    out = tmp_path / "out_m4"
    refresh_instance_shards(batch, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)

    list_resp = server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, auth_context=PUBLIC_AUTH)
    assert list_resp is not None
    tools = list_resp["result"]["tools"]
    tool_names = [t["name"] for t in tools]
    assert len(TIERED_TOOL_DEFINITIONS) == 11, f"Expected 11 registered MCP tools, got {len(TIERED_TOOL_DEFINITIONS)}"
    assert "get_game_dossier" in tool_names, f"get_game_dossier missing from tools/list: {tool_names}"

    dossier = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M4-FULL20"})
    assert dossier["found"] is True
    for key in (
        "match_header",
        "quarter_scores",
        "team_totals",
        "top_players",
        "boxscore",
        "standings_context",
        "angle_candidates",
        "linked_content",
        "authoritative_claims_index",
    ):
        assert key in dossier, f"Missing top-level dossier key: {key}"

    assert len(dossier["top_players"]["home"]) == 3
    assert len(dossier["top_players"]["away"]) == 3
    assert len(dossier["boxscore"]["home"]) == 10
    assert len(dossier["boxscore"]["away"]) == 10

    missing = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-NONEXISTENT-9999"})
    assert missing["found"] is False

    dumped = json.dumps(dossier, ensure_ascii=False)
    assert ".json" not in dumped
    assert ".jsonl" not in dumped


# ---------------------------------------------------------------------------
# T268-05 (ENG-268-M5): Portal recent-5 cross-season fallback & club form
# ---------------------------------------------------------------------------


def test_t268_05_m5_portal_recent_5_cross_season_fallback_opponent_links_and_club_form(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_m5")
    batch = tmp_path / "batch_m5"
    ev = _write_evidence(batch, "synthetic M5 portal recent-5 cross-season fallback evidence")

    uid_cross = "PERS-268m50000001"
    uid_curr = "PERS-268m50000002"
    persons = [
        _person_entry(uid_cross, "合成跨季员", org_id=GD_ORG),
        _person_entry(uid_curr, "合成当季星", org_id=GD_ORG),
    ]
    rosters = [
        _roster_entry(uid_cross, "合成跨季员", org_id=GD_ORG, ev_sha=ev),
        _roster_entry(uid_curr, "合成当季星", org_id=GD_ORG, ev_sha=ev),
    ]

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-m5", "observed_until": "2026-12-06", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-06T06:00:00Z"))
    _write_json(batch / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", rosters)
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            _match_row(
                game_id="GAME-268-M5-CURR-1",
                game_date="2026-12-05",
                home_org_id=GD_ORG,
                away_org_id=SD_ORG,
                home_team_name="广东东阳光",
                away_team_name="山东高速",
                home_score=106,
                away_score=98,
                ev_sha=ev,
            ),
            _match_row(
                game_id="GAME-268-M5-CURR-2",
                game_date="2026-12-03",
                home_org_id=GD_ORG,
                away_org_id=SZ_ORG,
                home_team_name="广东东阳光",
                away_team_name="深圳马可波罗",
                home_score=102,
                away_score=95,
                ev_sha=ev,
            ),
        ],
    )
    _write_jsonl(
        batch / "game_logs" / "season_2025_2026.jsonl",
        [
            _game_log_row(
                record_id="gl:m5:cross:1",
                game_id="GAME-2526-M5-01",
                game_date="2026-03-10",
                season=SEASON_2526,
                person_uid=uid_cross,
                player_name="合成跨季员",
                team_id=_CBA_NUMERIC_TEAM_IDS[GD_ORG],
                opponent_team_id=_CBA_NUMERIC_TEAM_IDS[SD_ORG],
                opponent_team_name=None,
                opponent="山东高速",
                club="广东东阳光",
                ev_sha=ev,
                points=17,
                rebounds=5,
                assists=4,
                extra_fields={"match_score": "104-99"},
            )
        ],
    )
    _write_jsonl(
        batch / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(
                record_id="gl:m5:curr:1",
                game_id="GAME-268-M5-CURR-1",
                game_date="2026-12-05",
                season=SEASON_2627,
                person_uid=uid_curr,
                player_name="合成当季星",
                team_id=_CBA_NUMERIC_TEAM_IDS[GD_ORG],
                opponent_team_id=_CBA_NUMERIC_TEAM_IDS[SD_ORG],
                club="广东东阳光",
                opponent="山东高速",
                ev_sha=ev,
                points=28,
                rebounds=6,
                assists=7,
            ),
            _game_log_row(
                record_id="gl:m5:curr:2",
                game_id="GAME-268-M5-CURR-2",
                game_date="2026-12-03",
                season=SEASON_2627,
                person_uid=uid_curr,
                player_name="合成当季星",
                team_id=_CBA_NUMERIC_TEAM_IDS[GD_ORG],
                opponent_team_id=_CBA_NUMERIC_TEAM_IDS[SZ_ORG],
                club="广东东阳光",
                opponent="深圳马可波罗",
                ev_sha=ev,
                points=24,
                rebounds=5,
                assists=6,
            ),
        ],
    )
    _write_manifest(batch)

    out = tmp_path / "out_m5"
    refresh_instance_shards(batch, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # Person HTML cross-season fallback + explicit season label + opponent club link + score
    cross_html = (out / "public_site" / "persons" / f"{uid_cross.lower()}.html").read_text(encoding="utf-8")
    assert '<details class="gamelog-drawer">' in cross_html
    assert SEASON_2526 in cross_html
    assert "org-cba-shandong.html" in cross_html
    assert "104-99" in cross_html

    # Semantic invariant report must match html_recent_games_persons == mcp_public_game_logs_persons and expose new M5 counters
    inv = json.loads((out / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    cm = inv.get("counter_metrics") or {}
    assert cm.get("html_recent_games_persons") == cm.get("mcp_public_game_logs_persons") == 2
    assert "final_matches_with_key_players" in cm and cm["final_matches_with_key_players"] >= 1
    assert "game_dossiers_built" in cm and cm["game_dossiers_built"] >= 1
    assert "linked_content_games_count" in cm

    # Club HTML recent-5 form summary & best-player column
    club_html = (out / "public_site" / "clubs" / "org-cba-guangdong.html").read_text(encoding="utf-8")
    assert "近 5 场" in club_html
    assert "2胜0负" in club_html
    assert "本队最佳球员" in club_html
    assert "合成当季星" in club_html

    # get_club_roster MCP tool includes recent_form
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)
    roster_res = _call_jsonrpc(server, "get_club_roster", {"club": GD_ORG, "season": SEASON_2627})
    assert "recent_form" in roster_res
    assert roster_res["recent_form"]["last_5_record"] == "2胜0负"


# ---------------------------------------------------------------------------
# T268-06 (ENG-268-M6): recipient_tier pre-filter + 100% youth equality
# ---------------------------------------------------------------------------


def test_t268_06_m6_recipient_tier_prefilter_and_youth_sports_equality(tmp_path: Path) -> None:
    from cba_kb.mcp_tools import filter_by_recipient_tier  # noqa: F401  (expected in v2.6.8)

    seed_dir = _init_seed(tmp_path / "seed_m6")
    batch = tmp_path / "batch_m6"
    ev = _write_evidence(batch, "synthetic M6 recipient_tier pre-filter and youth sports equality evidence")

    uid_youth = "PERS-268m6y000001"
    uid_rot = "PERS-268m6r000002"
    persons = [
        _person_entry(uid_youth, "合成青年十八", org_id=SZ_ORG, birth_date="2008-05-01"),
        _person_entry(uid_rot, "合成轮换小将", org_id=GD_ORG, birth_date="2005-09-12"),
    ]
    rosters = [
        _roster_entry(uid_youth, "合成青年十八", org_id=SZ_ORG, ev_sha=ev),
        _roster_entry(uid_rot, "合成轮换小将", org_id=GD_ORG, ev_sha=ev),
    ]

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-m6", "observed_until": "2026-12-06", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-06T06:00:00Z"))
    _write_json(batch / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", rosters)
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            _match_row(
                game_id="GAME-268-M6-YOUTH",
                game_date="2026-12-05",
                home_org_id=SZ_ORG,
                away_org_id=GD_ORG,
                home_team_name="深圳青年队",
                away_team_name="广东青年队",
                home_score=89,
                away_score=84,
                competition="全国青年联赛",
                match_type="青年赛",
                ev_sha=ev,
            )
        ],
    )
    _write_jsonl(
        batch / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(
                record_id="gl:m6:youth",
                game_id="GAME-268-M6-YOUTH",
                game_date="2026-12-05",
                person_uid=uid_youth,
                player_name="合成青年十八",
                team_id=_CBA_NUMERIC_TEAM_IDS[SZ_ORG],
                opponent_team_id=_CBA_NUMERIC_TEAM_IDS[GD_ORG],
                club="深圳马可波罗",
                opponent="广东东阳光",
                competition="全国青年联赛",
                match_type="青年赛",
                ev_sha=ev,
                points=25,
                rebounds=8,
                assists=6,
            ),
            _game_log_row(
                record_id="gl:m6:rot",
                game_id="GAME-268-M6-YOUTH",
                game_date="2026-12-05",
                person_uid=uid_rot,
                player_name="合成轮换小将",
                team_id=_CBA_NUMERIC_TEAM_IDS[GD_ORG],
                opponent_team_id=_CBA_NUMERIC_TEAM_IDS[SZ_ORG],
                club="广东东阳光",
                opponent="深圳马可波罗",
                competition="全国青年联赛",
                match_type="青年赛",
                ev_sha=ev,
                points=14,
                rebounds=5,
                assists=3,
            ),
        ],
    )
    _write_jsonl(
        batch / "content_envelopes.jsonl",
        [
            {
                "envelope_id": "ENV-268-M6-YOUTH-PUBLIC",
                "source_channel": "official_social",
                "account_type": "official_club",
                "author_name": "深圳新世纪烈豹",
                "published_at": "2026-12-05T21:30:00+08:00",
                "title": "全国青年联赛战报",
                "short_excerpt": "深圳青年队89比84战胜广东青年队，合成青年十八砍下25分。",
                "source_url": "https://weibo.example.test/sz/youth",
                "mentioned_clubs": ["深圳马可波罗", "广东东阳光"],
                "mentioned_persons": ["合成青年十八"],
                "explicit_game_id": "GAME-268-M6-YOUTH",
                "sensitivity_domain": "public",
            },
            {
                "envelope_id": "ENV-268-M6-MEDICAL-SECRET",
                "source_channel": "curated_workbench",
                "account_type": "other",
                "author_name": "内部医疗组",
                "published_at": "2026-12-05T22:00:00+08:00",
                "title": "未公开伤病医疗细节",
                "short_excerpt": "内部伤病恢复评估",
                "raw_full_text": "SENSITIVE_MEDICAL_DETAIL_DO_NOT_LEAK",
                "source_url": "https://internal.example.test/med",
                "mentioned_clubs": ["深圳马可波罗"],
                "mentioned_persons": [],
                "explicit_game_id": "GAME-268-M6-YOUTH",
                "sensitivity_domain": "medical_private",
            },
            {
                "envelope_id": "ENV-268-M6-CONTRACT-SECRET",
                "source_channel": "curated_workbench",
                "account_type": "other",
                "author_name": "内部法务",
                "published_at": "2026-12-05T22:05:00+08:00",
                "title": "内部合同薪资",
                "short_excerpt": "内部薪资条款",
                "raw_full_text": "SENSITIVE_CONTRACT_DETAIL_DO_NOT_LEAK",
                "source_url": "https://internal.example.test/contract",
                "mentioned_clubs": ["深圳马可波罗"],
                "mentioned_persons": [],
                "explicit_game_id": "GAME-268-M6-YOUTH",
                "sensitivity_domain": "contract_financial",
            },
        ],
    )
    _write_manifest(batch)

    out = tmp_path / "out_m6"
    refresh_instance_shards(batch, out, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # 1) Direct filter_by_recipient_tier Fail-Closed check
    mixed_payload = {
        "linked_content": [
            {"envelope_id": "PUB", "sensitivity_domain": "public", "short_excerpt": "公开战报", "raw_full_text": "RAW_SHOULD_BE_STRIPPED"},
            {"envelope_id": "MED", "sensitivity_domain": "medical_private", "short_excerpt": "医疗隐私"},
            {"envelope_id": "FIN", "sensitivity_domain": "contract_financial", "short_excerpt": "合同薪资"},
        ]
    }
    for tier_arg in ("public", "unknown_bogus_tier"):
        filtered = filter_by_recipient_tier(mixed_payload, tier_arg)
        assert [x["envelope_id"] for x in filtered["linked_content"]] == ["PUB"]
        assert "raw_full_text" not in filtered["linked_content"][0]

    # 2) End-to-end get_game_dossier & portal HTML: sensitive domains stripped, youth match & 18yo/rotation players 100% preserved
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(ds)
    dossier = _call_jsonrpc(server, "get_game_dossier", {"game_id": "GAME-268-M6-YOUTH", "recipient_tier": "public"})
    assert dossier["found"] is True
    assert dossier["recipient_tier"] == "public"

    linked_ids = [item["envelope_id"] for item in dossier["linked_content"]]
    assert linked_ids == ["ENV-268-M6-YOUTH-PUBLIC"]
    dumped = json.dumps(dossier, ensure_ascii=False)
    assert "SENSITIVE_MEDICAL_DETAIL_DO_NOT_LEAK" not in dumped
    assert "SENSITIVE_CONTRACT_DETAIL_DO_NOT_LEAK" not in dumped

    boxscore_uids = {p["person_uid"] for p in [*dossier["boxscore"]["home"], *dossier["boxscore"]["away"]]}
    assert uid_youth in boxscore_uids
    assert uid_rot in boxscore_uids

    youth_html = (out / "public_site" / "persons" / f"{uid_youth.lower()}.html").read_text(encoding="utf-8")
    assert "合成青年十八" in youth_html
    assert "25" in youth_html
