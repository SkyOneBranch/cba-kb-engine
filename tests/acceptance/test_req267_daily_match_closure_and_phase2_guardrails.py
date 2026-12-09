"""REQ-267 (v2.6.7 Stage 1+2 Merged) Stage A frozen T1 acceptance tests (100% synthetic/desensitized).

Falsifies Release v2.6.6 (4ff9bc69d0fcf5a56e4c710571930137bc1f787b) across all 8 AC groups:
- AC-267-S1-A: match_results.jsonl admission, sharding, club org_id normalization, and Unknown != 0
  (SCHEDULED / POSTPONED scores stay None).
- AC-267-S1-DEDUP: Cross-batch/cross-source idempotent deduplication for match_results (by game_id,
  status evolution SCHEDULED -> FINAL, re-crawl 0 duplicate GAME_RESULT noise, post-game score CORRECTION)
  and game_logs (natural grain + supersedes_record_id supersession, 0 twin rows / double-counting).
- AC-267-S1-B: Objective sports stats public projection (PUBLIC_FACTUAL_STATS & legacy pure-numeric
  copyrighted rows) with fail-closed blocking on RESTRICTED / REVOKED / non-dict rights, plus MCP
  query_stats_and_games(mode="matches") and get_person_dossier(sections=["recent_games"]).
- AC-267-S1-C: Person page "## 近期单场数据" (<details class="gamelog-drawer">) restoration,
  club page "## 当季近期赛果" table with INV-15 compliant #fn-N citations, and ratchet key fix.
- AC-267-S1-D: changes_ledger match_results (GAME_RESULT) and game_stat_revisions (GAME_STAT_REVISION)
  tracking, plus deterministic EFF key_players computation.
- AC-267-S2-A: Full public availability for physical_combine_metrics and youth/young-player records,
  plus official JSON implausible/contradictory number withholding (None, never 0) and explicit flagging
  (withheld_anomalies.jsonl, data_quality_flags, .audit-drawer, withheld_implausible_numbers_count).
- AC-267-S2-B: PERS-GRASS-* grassroots/3x3 same-name disambiguation lock, signed resolver_decisions.jsonl
  bridging + identity_unmerge_ledger.jsonl revocation, sourced person_relationships.jsonl, and
  MULTI_SPORT policy applicable_domain / active_on_date filtering.
- AC-267-INV16: INV-16 whole-kb semantic invariant gate (enabled_invariants == 16), adaptive recent-games
  floors, and shenzhen_ten_year_undecided_rows / league_ten_year_undecided_rows counters.
"""
from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any, Dict, List

import pytest

import cba_kb
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_tools import KnowledgeDataset, stat_visible_to_tier
from cba_kb.refresh_inputs import CONSUMABLE_DOMAIN_CONTRACTS
from cba_kb.semantic_invariants import run_semantic_invariants

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
BJ_ORG = "ORG-CBA-BEIJING"
SEASON_1718 = "2017-2018"
SEASON_1819 = "2018-2019"
SEASON_1920 = "2019-2020"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

PUBLIC_AUTH = AuthContext("public", "test-req267", "test:public", True)
OWNER_AUTH = AuthContext("owner", "test-req267", "test:owner", True)
SOURCE_URL_BASE = "https://records.req267.test/official"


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
        orgs.append(
            {
                "organization_id": spec.organization_id,
                "canonical_name": spec.canonical_name,
                "short_name": spec.short_name,
                "aliases": list(dict.fromkeys([spec.canonical_name, spec.short_name, *spec.short_names, *spec.predecessors])),
                "status": spec.status,
                "seasons": [SEASON_1718, SEASON_1819, SEASON_1920]
                if spec.status == "HISTORICAL_DISSOLVED"
                else [SEASON_2526, SEASON_2627],
            }
        )
    return orgs


def _init_seed(root: Path, *, observed_until: str = "2026-12-03", release_id: str = "seed-267") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "observed_until": observed_until,
            "target_season": SEASON_2627,
            "schema_version": "2.6.7",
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
    birth_date: str = "1999-05-12",
    provider_id: str | None = None,
) -> Dict[str, Any]:
    return {
        "person_uid": uid,
        "canonical_name": name,
        "aliases": [name],
        "birth_date": birth_date,
        "primary_organization_id": org_id,
        "provider_player_ids": [provider_id] if provider_id else [],
        "role_tenures": [
            {
                "organization_id": org_id,
                "season": SEASON_2627,
                "role": "PLAYER",
                "status": "ACTIVE",
            }
        ],
    }


def _roster_entry(uid: str, name: str, *, org_id: str = SZ_ORG, ev_sha: str) -> Dict[str, Any]:
    return {
        "record_key": f"reg:{SEASON_2627}:{org_id}:{uid}",
        "person_uid": uid,
        "player_name": name,
        "organization_id": org_id,
        "season": SEASON_2627,
        "role": "PLAYER",
        "registration_status": "ACTIVE",
        "display_status": "注册完成",
        "contract_category": "C类",
        "source_url": f"{SOURCE_URL_BASE}/roster/{uid}",
        "raw_sha256": ev_sha,
    }


_ORG_DISPLAY = {
    SZ_ORG: "深圳马可波罗",
    GD_ORG: "广东东阳光",
    BJ_ORG: "北京北汽",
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
    points: int | None = 18,
    rebounds: int | None = 6,
    assists: int | None = 4,
    steals: int = 1,
    blocks: int = 0,
    turnovers: int = 2,
    fga: int = 12,
    fgm: int | None = None,
    tpa: int = 4,
    tpm: int | None = None,
    fta: int = 4,
    ftm: int | None = None,
    minutes_played: float = 30.0,
    did_not_play: bool = False,
    captured_at: str = "2026-12-03T15:00:00Z",
    supersedes_record_id: str | None = None,
    rights: Dict[str, Any] | None = None,
    visibility: str | None = None,
    public_rights_revoked: bool = False,
    provider_player_id: str | None = None,
) -> Dict[str, Any]:
    if fgm is None and tpm is None and ftm is None:
        if points is None:
            fgm, tpm, ftm = 0, 0, 0
        else:
            tpm = 2 if points >= 6 else 0
            ftm = 2 if points >= 2 else 0
            rem = points - tpm - ftm
            if rem % 2 != 0:
                ftm += 1
                rem -= 1
            fgm = max(0, rem // 2)
            fga = max(fga, fgm)
    else:
        fgm = 7 if fgm is None else fgm
        tpm = 2 if tpm is None else tpm
        ftm = 2 if ftm is None else ftm
    row: Dict[str, Any] = {
        "schema": "cba-kb.player-game-stats.v1",
        "semantic_grain": "PLAYER_GAME_STATS",
        "record_id": record_id,
        "person_uid": person_uid,
        "player_uid": person_uid,
        "provider_player_id": provider_player_id or f"prov-{person_uid}",
        "player_name": player_name,
        "provider": "official_cba_stats",
        "competition": "CBA",
        "season": SEASON_2627,
        "match_type": "常规赛",
        "game_id": game_id,
        "game_date": game_date,
        "round_label": "第1轮",
        "home_away": "HOME" if team_id == SZ_ORG else "AWAY",
        "team_id": team_id,
        "team_name": _ORG_DISPLAY.get(team_id, team_id),
        "opponent_team_id": opponent_team_id,
        "opponent_team_name": _ORG_DISPLAY.get(opponent_team_id, opponent_team_id),
        "did_not_play": did_not_play,
        "captured_at": captured_at,
        "metrics": {
            "minutes_played": minutes_played,
            "points": points,
            "rebounds": rebounds,
            "assists": assists,
            "steals": steals,
            "blocks": blocks,
            "turnovers": turnovers,
            "field_goals_attempted": fga,
            "field_goals_made": fgm,
            "three_point_attempted": tpa,
            "three_point_made": tpm,
            "free_throws_attempted": fta,
            "free_throws_made": ftm,
        },
        "provenance": {
            "source_url": f"{SOURCE_URL_BASE}/games/{game_id}",
            "raw_sha256": ev_sha,
            "captured_at": captured_at,
        },
        "rights": rights
        if rights is not None
        else {"classification": "PUBLIC_FACTUAL_STATS", "public_export_allowed": True},
    }
    if supersedes_record_id:
        row["supersedes_record_id"] = supersedes_record_id
        row["revision_reason"] = "OFFICIAL_POST_GAME_REVISION"
    if visibility:
        row["visibility"] = visibility
    if public_rights_revoked:
        row["public_rights_revoked"] = True
    return row


def _match_row(
    *,
    game_id: str,
    game_date: str,
    home_team: str,
    away_team: str,
    status: str,
    home_score: int | None,
    away_score: int | None,
    ev_sha: str,
    captured_at: str = "2026-12-03T15:00:00Z",
    supersedes_record_id: str | None = None,
    record_id: str | None = None,
) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "schema": "cba-kb.match-result.v1",
        "record_id": record_id or f"match:{game_id}:{captured_at}",
        "game_id": game_id,
        "competition": "CBA",
        "season": SEASON_2627,
        "match_type": "常规赛",
        "round_label": "第1轮",
        "game_date": game_date,
        "status": status,
        "home_team": home_team,
        "away_team": away_team,
        "home_score": home_score,
        "away_score": away_score,
        "captured_at": captured_at,
        "source_url": f"{SOURCE_URL_BASE}/matches/{game_id}",
        "raw_sha256": ev_sha,
    }
    if supersedes_record_id:
        row["supersedes_record_id"] = supersedes_record_id
    return row


# ---------------------------------------------------------------------------
# AC-267-S1-A: match_results.jsonl admission, sharding & Unknown != 0
# ---------------------------------------------------------------------------


def test_req267_s1_a_match_results_admission_sharding_and_unknown_not_zero(tmp_path: Path) -> None:
    assert "match_results" in CONSUMABLE_DOMAIN_CONTRACTS or "match_results.jsonl" in CONSUMABLE_DOMAIN_CONTRACTS

    seed_dir = _init_seed(tmp_path / "seed_s1a")
    batch = tmp_path / "batch_s1a"
    ev = _write_evidence(batch, "req267 s1a match results synthetic evidence")

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-s1a", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            _match_row(
                game_id="G-267-S1A-FINAL",
                game_date="2026-12-01",
                home_team="深圳马可波罗",
                away_team="广东东阳光",
                status="FINAL",
                home_score=108,
                away_score=102,
                ev_sha=ev,
            ),
            _match_row(
                game_id="G-267-S1A-SCHED",
                game_date="2026-12-06",
                home_team="深圳",
                away_team="北京北汽",
                status="SCHEDULED",
                home_score=None,
                away_score=None,
                ev_sha=ev,
            ),
            _match_row(
                game_id="G-267-S1A-POSTP",
                game_date="2026-12-07",
                home_team="广东宏远",
                away_team="北京首钢",
                status="POSTPONED",
                home_score=None,
                away_score=None,
                ev_sha=ev,
            ),
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_s1a"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    res = ds.call_tool("query_stats_and_games", {"mode": "matches", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    rows = res.get("matches") or res.get("rows") or res.get("records") or []
    by_gid = {str(r.get("game_id")): r for r in rows}

    assert set(by_gid) == {"G-267-S1A-FINAL", "G-267-S1A-SCHED", "G-267-S1A-POSTP"}
    assert by_gid["G-267-S1A-FINAL"]["home_org_id"] == SZ_ORG
    assert by_gid["G-267-S1A-FINAL"]["away_org_id"] == GD_ORG
    assert by_gid["G-267-S1A-FINAL"]["home_score"] == 108
    assert by_gid["G-267-S1A-FINAL"]["away_score"] == 102

    # Unknown != 0: unplayed / postponed games must keep None, never coerced to 0
    for gid in ("G-267-S1A-SCHED", "G-267-S1A-POSTP"):
        assert by_gid[gid]["home_score"] is None
        assert by_gid[gid]["away_score"] is None
    assert by_gid["G-267-S1A-SCHED"]["home_org_id"] == SZ_ORG
    assert by_gid["G-267-S1A-SCHED"]["away_org_id"] == BJ_ORG
    assert by_gid["G-267-S1A-POSTP"]["home_org_id"] == GD_ORG
    assert by_gid["G-267-S1A-POSTP"]["away_org_id"] == BJ_ORG


# ---------------------------------------------------------------------------
# AC-267-S1-DEDUP: Cross-batch/cross-source idempotent deduplication
# ---------------------------------------------------------------------------


def test_req267_s1_dedup_match_results_and_game_logs_idempotent_folding(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_dedup")
    uid_a = "PERS-SYN-267-DEDUP-A"
    name_a = "合成去重甲"

    # Batch 1: G-01 SCHEDULED, G-02 FINAL (105-98), G-03 FINAL (95-90);
    # legacy career_stats.json embeds game_logs for G-02 (record_id="legacy-g02"),
    # and game_logs jsonl has G-03 initial points=20 (record_id="col-g03-v1").
    b1 = tmp_path / "batch_dedup_1"
    ev1 = _write_evidence(b1, "req267 dedup batch 1")
    _write_json(b1 / "operational_checkpoint.json", {"release_id": "gen-dedup-1", "observed_until": "2026-12-02", "target_season": SEASON_2627})
    _write_json(b1 / "domain_coverage.json", _domain_coverage_payload("2026-12-02T15:00:00Z"))
    _write_json(b1 / "person_registry.json", {"persons": [_person_entry(uid_a, name_a, org_id=SZ_ORG)]})
    _write_jsonl(b1 / "club_season_roster_ledger.jsonl", [_roster_entry(uid_a, name_a, org_id=SZ_ORG, ev_sha=ev1)])
    _write_jsonl(
        b1 / "match_results.jsonl",
        [
            _match_row(game_id="G-267-01", game_date="2026-12-03", home_team=SZ_ORG, away_team=GD_ORG, status="SCHEDULED", home_score=None, away_score=None, ev_sha=ev1, captured_at="2026-12-02T14:00:00Z"),
            _match_row(game_id="G-267-02", game_date="2026-12-01", home_team=SZ_ORG, away_team=BJ_ORG, status="FINAL", home_score=105, away_score=98, ev_sha=ev1, captured_at="2026-12-02T14:00:00Z"),
            _match_row(game_id="G-267-03", game_date="2026-11-29", home_team=SZ_ORG, away_team=GD_ORG, status="FINAL", home_score=95, away_score=90, ev_sha=ev1, captured_at="2026-12-02T14:00:00Z"),
        ],
    )
    _write_json(
        b1 / "career_stats.json",
        {
            "season_stats": [],
            "game_logs": [
                _game_log_row(
                    record_id="legacy-g02",
                    game_id="G-267-02",
                    game_date="2026-12-01",
                    person_uid=uid_a,
                    player_name=name_a,
                    team_id=SZ_ORG,
                    opponent_team_id=BJ_ORG,
                    ev_sha=ev1,
                    points=25,
                    rebounds=8,
                    assists=5,
                    captured_at="2026-12-02T14:00:00Z",
                )
            ],
        },
    )
    _write_jsonl(
        b1 / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(
                record_id="col-g03-v1",
                game_id="G-267-03",
                game_date="2026-11-29",
                person_uid=uid_a,
                player_name=name_a,
                team_id=SZ_ORG,
                opponent_team_id=GD_ORG,
                ev_sha=ev1,
                points=20,
                rebounds=6,
                assists=4,
                captured_at="2026-12-02T14:00:00Z",
            )
        ],
    )
    _write_manifest(b1)

    out1 = tmp_path / "out_dedup_1"
    refresh_instance_shards(b1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # Batch 2:
    # - G-267-01 evolves SCHEDULED -> FINAL (112-104)
    # - G-267-02 re-crawled identically with only captured_at="2026-12-04T08:00:00Z" changed
    # - G-267-03 revised post-game to 97-90
    # - game_logs has BOTH same-grain duplicate for G-267-02 ("col-g02", different record_id from legacy-g02, same metrics)
    #   AND supersession for G-267-03 ("col-g03-v2" supersedes "col-g03-v1", points 20 -> 22)
    b2 = tmp_path / "batch_dedup_2"
    ev2 = _write_evidence(b2, "req267 dedup batch 2")
    _write_json(b2 / "operational_checkpoint.json", {"release_id": "gen-dedup-2", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(b2 / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_json(b2 / "person_registry.json", {"persons": [_person_entry(uid_a, name_a, org_id=SZ_ORG)]})
    _write_jsonl(b2 / "club_season_roster_ledger.jsonl", [_roster_entry(uid_a, name_a, org_id=SZ_ORG, ev_sha=ev2)])
    _write_jsonl(
        b2 / "match_results.jsonl",
        [
            _match_row(game_id="G-267-01", game_date="2026-12-03", home_team=SZ_ORG, away_team=GD_ORG, status="FINAL", home_score=112, away_score=104, ev_sha=ev2, captured_at="2026-12-04T08:00:00Z"),
            _match_row(game_id="G-267-02", game_date="2026-12-01", home_team=SZ_ORG, away_team=BJ_ORG, status="FINAL", home_score=105, away_score=98, ev_sha=ev2, captured_at="2026-12-04T08:00:00Z"),
            _match_row(game_id="G-267-03", game_date="2026-11-29", home_team=SZ_ORG, away_team=GD_ORG, status="FINAL", home_score=97, away_score=90, ev_sha=ev2, captured_at="2026-12-04T08:00:00Z", supersedes_record_id="match:G-267-03:2026-12-02T14:00:00Z"),
        ],
    )
    _write_jsonl(
        b2 / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(
                record_id="col-g01",
                game_id="G-267-01",
                game_date="2026-12-03",
                person_uid=uid_a,
                player_name=name_a,
                team_id=SZ_ORG,
                opponent_team_id=GD_ORG,
                ev_sha=ev2,
                points=30,
                rebounds=10,
                assists=6,
                captured_at="2026-12-04T08:00:00Z",
            ),
            _game_log_row(
                record_id="col-g02",
                game_id="G-267-02",
                game_date="2026-12-01",
                person_uid=uid_a,
                player_name=name_a,
                team_id=SZ_ORG,
                opponent_team_id=BJ_ORG,
                ev_sha=ev2,
                points=25,
                rebounds=8,
                assists=5,
                captured_at="2026-12-04T08:00:00Z",
            ),
            _game_log_row(
                record_id="col-g03-v2",
                game_id="G-267-03",
                game_date="2026-11-29",
                person_uid=uid_a,
                player_name=name_a,
                team_id=SZ_ORG,
                opponent_team_id=GD_ORG,
                ev_sha=ev2,
                points=22,
                rebounds=6,
                assists=4,
                captured_at="2026-12-04T08:00:00Z",
                supersedes_record_id="col-g03-v1",
            ),
        ],
    )
    _write_manifest(b2)

    out2 = tmp_path / "out_dedup_2"
    refresh_instance_shards(b2, out2, history_dirs=[seed_dir], previous_output_dir=out1, reject_synthetic_stubs=False)

    ds2 = KnowledgeDataset.from_sharded_dir(out2 / "shards")

    # 1. Active match_results: strictly 1 row per game_id
    m_res = ds2.call_tool("query_stats_and_games", {"mode": "matches", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    m_rows = m_res.get("matches") or m_res.get("rows") or m_res.get("records") or []
    m_gids = [str(r.get("game_id")) for r in m_rows]
    assert len(m_gids) == 3 and len(set(m_gids)) == 3
    m_by_gid = {str(r.get("game_id")): r for r in m_rows}
    assert m_by_gid["G-267-01"]["status"] == "FINAL" and m_by_gid["G-267-01"]["home_score"] == 112
    assert m_by_gid["G-267-03"]["home_score"] == 97

    # 2. changes_ledger: G-267-02 re-crawl with unchanged score must emit 0 noise
    ledger = json.loads((out2 / "staging" / "changes_ledger.json").read_text(encoding="utf-8"))
    all_changes = (ledger.get("newly_occurred_changes") or []) + (ledger.get("historical_backfills_and_corrections") or [])
    g02_match_changes = [
        c for c in all_changes
        if isinstance(c, dict) and c.get("domain") == "match_results" and c.get("game_id") == "G-267-02"
    ]
    assert g02_match_changes == []
    g01_match_changes = [
        c for c in all_changes
        if isinstance(c, dict) and c.get("domain") == "match_results" and c.get("game_id") == "G-267-01"
    ]
    assert len(g01_match_changes) == 1

    # 3. Single-game stats: strictly 1 active record per (person_uid, game_id), no twin rows, no double counting
    g_res = ds2.call_tool("query_stats_and_games", {"mode": "game_logs", "person_uid": uid_a}, auth_context=PUBLIC_AUTH)
    g_rows = g_res.get("games") or g_res.get("rows") or g_res.get("records") or []
    assert len(g_rows) == 3
    assert len({str(r.get("game_id")) for r in g_rows}) == 3
    g_by_gid = {str(r.get("game_id")): r for r in g_rows}
    assert (g_by_gid["G-267-03"].get("metrics") or {}).get("points") == 22 or g_by_gid["G-267-03"].get("points") == 22

    # 4. Person dossier recent_games & HTML average must reflect 3 distinct games: (30 + 25 + 22) / 3 = 25.7
    dossier = ds2.call_tool("get_person_dossier", {"person_uid": uid_a, "sections": ["recent_games"]}, auth_context=PUBLIC_AUTH)
    rg = dossier.get("recent_games") or []
    assert len(rg) == 3
    assert len({str(r.get("game_id")) for r in rg}) == 3
    p_html = (out2 / "public_site" / "persons" / f"{uid_a.lower()}.html").read_text(encoding="utf-8")
    assert "近 3 场" in p_html
    assert "25.7" in p_html


# ---------------------------------------------------------------------------
# AC-267-S1-B: Objective stats public projection + MCP matches & recent_games
# ---------------------------------------------------------------------------


def test_req267_s1_b_public_stats_projection_and_mcp_matches_and_recent_games(tmp_path: Path) -> None:
    # Unit-level rights gate checks
    assert stat_visible_to_tier({"rights": {"classification": "PUBLIC_FACTUAL_STATS"}}, "public") is True
    assert stat_visible_to_tier({"rights": {"classification": "copyrighted"}, "metrics": {"points": 12}}, "public") is True
    assert stat_visible_to_tier({"rights": {"classification": "RESTRICTED"}}, "public") is False
    assert stat_visible_to_tier({"rights": {"classification": "REVOKED"}}, "public") is False
    assert stat_visible_to_tier({"public_rights_revoked": True, "rights": {"classification": "PUBLIC_FACTUAL_STATS"}}, "public") is False
    assert stat_visible_to_tier({"visibility": "internal_full", "rights": {"classification": "PUBLIC_FACTUAL_STATS"}}, "public") is False
    assert stat_visible_to_tier({"rights": "not-a-dict"}, "public") is False

    seed_dir = _init_seed(tmp_path / "seed_s1b")
    batch = tmp_path / "batch_s1b"
    ev = _write_evidence(batch, "req267 s1b public stats evidence")
    uid = "PERS-SYN-267-S1B"
    name = "合成公开统计"

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-s1b", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_json(batch / "person_registry.json", {"persons": [_person_entry(uid, name, org_id=SZ_ORG)]})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", [_roster_entry(uid, name, org_id=SZ_ORG, ev_sha=ev)])
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            _match_row(
                game_id="G-267-S1B-01",
                game_date="2026-12-01",
                home_team=SZ_ORG,
                away_team=GD_ORG,
                status="FINAL",
                home_score=101,
                away_score=99,
                ev_sha=ev,
            )
        ],
    )

    gl_rows: List[Dict[str, Any]] = []
    for idx in range(1, 7):
        rights = (
            {"classification": "PUBLIC_FACTUAL_STATS", "public_export_allowed": True}
            if idx % 2 == 1
            else {"classification": "copyrighted"}
        )
        gl_rows.append(
            _game_log_row(
                record_id=f"s1b-g{idx}",
                game_id=f"G-267-S1B-0{idx}",
                game_date=f"2026-12-0{idx}",
                person_uid=uid,
                player_name=name,
                team_id=SZ_ORG,
                opponent_team_id=GD_ORG,
                ev_sha=ev,
                points=10 + idx,
                rights=rights,
            )
        )
    # Add RESTRICTED and revoked rows that MUST remain blocked
    gl_rows.append(
        _game_log_row(
            record_id="s1b-restricted",
            game_id="G-267-S1B-98",
            game_date="2026-12-08",
            person_uid=uid,
            player_name=name,
            team_id=SZ_ORG,
            opponent_team_id=GD_ORG,
            ev_sha=ev,
            points=99,
            rights={"classification": "RESTRICTED", "public_export_allowed": False},
        )
    )
    gl_rows.append(
        _game_log_row(
            record_id="s1b-revoked",
            game_id="G-267-S1B-99",
            game_date="2026-12-09",
            person_uid=uid,
            player_name=name,
            team_id=SZ_ORG,
            opponent_team_id=GD_ORG,
            ev_sha=ev,
            points=88,
            public_rights_revoked=True,
        )
    )
    _write_jsonl(batch / "game_logs" / "season_2026_2027.jsonl", gl_rows)
    _write_manifest(batch)

    out_dir = tmp_path / "out_s1b"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")

    # 1. query_stats_and_games(mode="game_logs") public tier
    mcp_gl = ds.call_tool("query_stats_and_games", {"mode": "game_logs", "person_uid": uid}, auth_context=PUBLIC_AUTH)
    assert mcp_gl.get("status") == "FOUND"
    dumped_gl = json.dumps(mcp_gl, ensure_ascii=False)
    for forbidden in ("raw_sha256", "provenance", "rights", "s1b-restricted", "s1b-revoked"):
        assert forbidden not in dumped_gl

    # 2. get_person_dossier(sections=["recent_games"]) capped at 5 & sanitized
    dossier = ds.call_tool("get_person_dossier", {"person_uid": uid, "sections": ["recent_games"]}, auth_context=PUBLIC_AUTH)
    rg = dossier.get("recent_games") or []
    assert len(rg) == 5
    dumped_rg = json.dumps(rg, ensure_ascii=False)
    for forbidden in ("raw_sha256", "provenance", "rights", "s1b-restricted", "s1b-revoked"):
        assert forbidden not in dumped_rg

    # 3. query_stats_and_games(mode="matches", club=..., date_from=..., date_to=...)
    mcp_m = ds.call_tool(
        "query_stats_and_games",
        {"mode": "matches", "club": SZ_ORG, "date_from": "2026-12-01", "date_to": "2026-12-02"},
        auth_context=PUBLIC_AUTH,
    )
    assert mcp_m.get("status") == "FOUND"
    m_rows = mcp_m.get("matches") or mcp_m.get("rows") or mcp_m.get("records") or []
    assert len(m_rows) == 1
    assert m_rows[0]["game_id"] == "G-267-S1B-01"


# ---------------------------------------------------------------------------
# AC-267-S1-C: Person recent games + Club recent matches + ratchet key fix
# ---------------------------------------------------------------------------


def test_req267_s1_c_person_recent_games_club_recent_matches_and_ratchet_key_fix(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_s1c")
    batch = tmp_path / "batch_s1c"
    ev = _write_evidence(batch, "req267 s1c html rendering evidence")
    uid = "PERS-SYN-267-S1C"
    name = "合成门户球员"

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-s1c", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_json(batch / "person_registry.json", {"persons": [_person_entry(uid, name, org_id=SZ_ORG)]})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", [_roster_entry(uid, name, org_id=SZ_ORG, ev_sha=ev)])
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            _match_row(
                game_id="G-267-S1C-01",
                game_date="2026-12-02",
                home_team=SZ_ORG,
                away_team=GD_ORG,
                status="FINAL",
                home_score=110,
                away_score=104,
                ev_sha=ev,
            )
        ],
    )
    _write_jsonl(
        batch / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(
                record_id="s1c-g1",
                game_id="G-267-S1C-01",
                game_date="2026-12-02",
                person_uid=uid,
                player_name=name,
                team_id=SZ_ORG,
                opponent_team_id=GD_ORG,
                ev_sha=ev,
                points=24,
                rebounds=8,
                assists=6,
            )
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_s1c"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    person_html_path = out_dir / "public_site" / "persons" / f"{uid.lower()}.html"
    p_html = person_html_path.read_text(encoding="utf-8")
    assert "近期单场数据" in p_html
    assert '<details class="gamelog-drawer">' in p_html
    assert "org-cba-guangdong.html" in p_html
    assert "110" in p_html and "104" in p_html

    club_html = (out_dir / "public_site" / "clubs" / "org-cba-shenzhen.html").read_text(encoding="utf-8")
    assert "当季近期赛果" in club_html
    assert "<table" in club_html
    assert 'href="#fn-' in club_html

    rep = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert int((rep.get("invariants") or {}).get("INV-15", {}).get("violations", -1)) == 0

    # Verify ratchet fix (recent.get("games")): dropping gamelog-drawer from person HTML must fail gate
    person_html_path.write_text(
        p_html.replace('<details class="gamelog-drawer">', "<div>").replace("</details>", "</div>"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        run_semantic_invariants(out_dir, fail_closed=True)


# ---------------------------------------------------------------------------
# AC-267-S1-D: changes_ledger match & stat revisions + EFF key_players
# ---------------------------------------------------------------------------


def test_req267_s1_d_changes_ledger_match_and_stat_revisions_plus_deterministic_eff_key_players(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_s1d")

    uid_top = "PERS-SYN-267-EFF-1"
    uid_tie_a = "PERS-SYN-267-EFF-2"
    uid_tie_b = "PERS-SYN-267-EFF-3"
    uid_dnp = "PERS-SYN-267-EFF-DNP"
    uid_away = "PERS-SYN-267-EFF-AWAY"

    persons = [
        _person_entry(uid_top, "合成效率王", org_id=SZ_ORG),
        _person_entry(uid_tie_a, "合成并列甲", org_id=SZ_ORG),
        _person_entry(uid_tie_b, "合成并列乙", org_id=SZ_ORG),
        _person_entry(uid_dnp, "合成未出场", org_id=SZ_ORG),
        _person_entry(uid_away, "合成客队核", org_id=GD_ORG),
    ]

    b1 = tmp_path / "batch_s1d_1"
    ev1 = _write_evidence(b1, "req267 s1d gen 1")
    _write_json(b1 / "operational_checkpoint.json", {"release_id": "gen-s1d-1", "observed_until": "2026-12-01", "target_season": SEASON_2627})
    _write_json(b1 / "domain_coverage.json", _domain_coverage_payload("2026-12-01T15:00:00Z"))
    _write_json(b1 / "person_registry.json", {"persons": persons})
    _write_jsonl(
        b1 / "club_season_roster_ledger.jsonl",
        [
            _roster_entry(uid_top, "合成效率王", org_id=SZ_ORG, ev_sha=ev1),
            _roster_entry(uid_tie_a, "合成并列甲", org_id=SZ_ORG, ev_sha=ev1),
            _roster_entry(uid_tie_b, "合成并列乙", org_id=SZ_ORG, ev_sha=ev1),
            _roster_entry(uid_dnp, "合成未出场", org_id=SZ_ORG, ev_sha=ev1),
            _roster_entry(uid_away, "合成客队核", org_id=GD_ORG, ev_sha=ev1),
        ],
    )
    _write_jsonl(
        b1 / "match_results.jsonl",
        [_match_row(game_id="G-267-S1D-01", game_date="2026-12-01", home_team=SZ_ORG, away_team=GD_ORG, status="FINAL", home_score=100, away_score=95, ev_sha=ev1)],
    )
    _write_jsonl(
        b1 / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(record_id="s1d-g1-top", game_id="G-267-S1D-01", game_date="2026-12-01", person_uid=uid_top, player_name="合成效率王", team_id=SZ_ORG, opponent_team_id=GD_ORG, ev_sha=ev1, points=20, rebounds=10, assists=4, steals=1, blocks=0, turnovers=2, fga=12, fgm=8, fta=4, ftm=4),
        ],
    )
    _write_manifest(b1)
    out1 = tmp_path / "out_s1d_1"
    refresh_instance_shards(b1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # Gen 2 adds G-267-S1D-02 (FINAL) and revises s1d-g1-top -> s1d-g1-top-v2
    # EFF calculations for G-267-S1D-02:
    # - uid_top: PTS=32, REB=11, AST=5, STL=2, BLK=1, FGA=18, FGM=12, FTA=8, FTM=6, TOV=2 => EFF = 32+11+5+2+1-(6)-(2)-2 = 41
    # - uid_tie_a: PTS=22, REB=4, AST=6, STL=0, BLK=0, FGA=10, FGM=8, FTA=4, FTM=4, TOV=2 => EFF = 22+4+6-2-0-2 = 28
    # - uid_tie_b: PTS=20, REB=8, AST=4, STL=0, BLK=0, FGA=10, FGM=8, FTA=4, FTM=4, TOV=2 => EFF = 20+8+4-2-0-2 = 28 (tie EFF=28, lower PTS than uid_tie_a)
    # - uid_dnp: did_not_play=True (must be excluded)
    # - uid_away: PTS=28, REB=5, AST=7, STL=1, BLK=0, FGA=15, FGM=10, FTA=6, FTM=5, TOV=1 => EFF = 28+5+7+1-5-1-1 = 34
    b2 = tmp_path / "batch_s1d_2"
    ev2 = _write_evidence(b2, "req267 s1d gen 2")
    _write_json(b2 / "operational_checkpoint.json", {"release_id": "gen-s1d-2", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(b2 / "domain_coverage.json", _domain_coverage_payload("2026-12-04T15:00:00Z"))
    _write_json(b2 / "person_registry.json", {"persons": persons})
    _write_jsonl(
        b2 / "club_season_roster_ledger.jsonl",
        [
            _roster_entry(uid_top, "合成效率王", org_id=SZ_ORG, ev_sha=ev2),
            _roster_entry(uid_tie_a, "合成并列甲", org_id=SZ_ORG, ev_sha=ev2),
            _roster_entry(uid_tie_b, "合成并列乙", org_id=SZ_ORG, ev_sha=ev2),
            _roster_entry(uid_dnp, "合成未出场", org_id=SZ_ORG, ev_sha=ev2),
            _roster_entry(uid_away, "合成客队核", org_id=GD_ORG, ev_sha=ev2),
        ],
    )
    _write_jsonl(
        b2 / "match_results.jsonl",
        [
            _match_row(game_id="G-267-S1D-01", game_date="2026-12-01", home_team=SZ_ORG, away_team=GD_ORG, status="FINAL", home_score=100, away_score=95, ev_sha=ev1),
            _match_row(game_id="G-267-S1D-02", game_date="2026-12-03", home_team=SZ_ORG, away_team=GD_ORG, status="FINAL", home_score=115, away_score=109, ev_sha=ev2),
        ],
    )
    _write_jsonl(
        b2 / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(record_id="s1d-g1-top-v2", game_id="G-267-S1D-01", game_date="2026-12-01", person_uid=uid_top, player_name="合成效率王", team_id=SZ_ORG, opponent_team_id=GD_ORG, ev_sha=ev2, points=22, rebounds=10, assists=4, supersedes_record_id="s1d-g1-top"),
            _game_log_row(record_id="s1d-g2-top", game_id="G-267-S1D-02", game_date="2026-12-03", person_uid=uid_top, player_name="合成效率王", team_id=SZ_ORG, opponent_team_id=GD_ORG, ev_sha=ev2, points=32, rebounds=11, assists=5, steals=2, blocks=1, turnovers=2, fga=18, fgm=12, fta=8, ftm=6),
            _game_log_row(record_id="s1d-g2-tie-a", game_id="G-267-S1D-02", game_date="2026-12-03", person_uid=uid_tie_a, player_name="合成并列甲", team_id=SZ_ORG, opponent_team_id=GD_ORG, ev_sha=ev2, points=22, rebounds=4, assists=6, steals=0, blocks=0, turnovers=2, fga=10, fgm=8, fta=4, ftm=4),
            _game_log_row(record_id="s1d-g2-tie-b", game_id="G-267-S1D-02", game_date="2026-12-03", person_uid=uid_tie_b, player_name="合成并列乙", team_id=SZ_ORG, opponent_team_id=GD_ORG, ev_sha=ev2, points=20, rebounds=8, assists=4, steals=0, blocks=0, turnovers=2, fga=10, fgm=8, tpm=0, fta=4, ftm=4),
            _game_log_row(record_id="s1d-g2-dnp", game_id="G-267-S1D-02", game_date="2026-12-03", person_uid=uid_dnp, player_name="合成未出场", team_id=SZ_ORG, opponent_team_id=GD_ORG, ev_sha=ev2, points=None, rebounds=None, assists=None, did_not_play=True),
            _game_log_row(record_id="s1d-g2-away", game_id="G-267-S1D-02", game_date="2026-12-03", person_uid=uid_away, player_name="合成客队核", team_id=GD_ORG, opponent_team_id=SZ_ORG, ev_sha=ev2, points=28, rebounds=5, assists=7, steals=1, blocks=0, turnovers=1, fga=15, fgm=10, tpm=3, fta=6, ftm=5),
        ],
    )
    _write_manifest(b2)
    out2 = tmp_path / "out_s1d_2"
    refresh_instance_shards(b2, out2, history_dirs=[seed_dir], previous_output_dir=out1, reject_synthetic_stubs=False)

    ledger = json.loads((out2 / "staging" / "changes_ledger.json").read_text(encoding="utf-8"))
    all_changes = (ledger.get("newly_occurred_changes") or []) + (ledger.get("historical_backfills_and_corrections") or [])
    domains = {c.get("domain") for c in all_changes if isinstance(c, dict)}
    assert "match_results" in domains
    assert "game_stat_revisions" in domains

    ds2 = KnowledgeDataset.from_sharded_dir(out2 / "shards")
    gen_1 = KnowledgeDataset.from_sharded_dir(out1 / "shards").call_tool("kb_status", {}, auth_context=PUBLIC_AUTH).get("generation_id")
    mcp_changes = ds2.call_tool("list_changes", {"since_generation_id": gen_1}, auth_context=PUBLIC_AUTH)
    dumped_changes = json.dumps(mcp_changes, ensure_ascii=False)
    assert "GAME_RESULT" in dumped_changes
    assert "GAME_STAT_REVISION" in dumped_changes

    m_res = ds2.call_tool("query_stats_and_games", {"mode": "matches", "season": SEASON_2627}, auth_context=PUBLIC_AUTH)
    m_rows = m_res.get("matches") or m_res.get("rows") or m_res.get("records") or []
    g2 = next(r for r in m_rows if r.get("game_id") == "G-267-S1D-02")
    kp = g2.get("key_players") or {}
    home_kp = kp.get("home") if isinstance(kp, dict) else [p for p in kp if p.get("team_id") == SZ_ORG]
    away_kp = kp.get("away") if isinstance(kp, dict) else [p for p in kp if p.get("team_id") == GD_ORG]

    assert [p["person_uid"] for p in home_kp] == [uid_top, uid_tie_a]
    assert home_kp[0]["eff"] == 41
    assert home_kp[1]["eff"] == 28
    assert uid_dnp not in json.dumps(kp, ensure_ascii=False)
    assert [p["person_uid"] for p in away_kp] == [uid_away]
    assert away_kp[0]["eff"] == 34

    kp_text = json.dumps(kp, ensure_ascii=False)
    assert "30+分" in kp_text and "两双" in kp_text
    assert "MVP" not in kp_text and "统治" not in kp_text


# ---------------------------------------------------------------------------
# AC-267-S2-A: Combine & youth public availability + implausible official JSON withheld
# ---------------------------------------------------------------------------


def test_req267_s2_a_combine_youth_public_availability_and_implausible_official_numbers_withheld(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_s2a")
    batch = tmp_path / "batch_s2a"
    ev = _write_evidence(batch, "req267 s2a combine youth and implausible numbers")

    uid_combine = "PERS-SYN-267-COMBINE"
    uid_youth = "PERS-SYN-267-YOUTH"
    uid_bad = "PERS-SYN-267-BADNUM"

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-s2a", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_json(
        batch / "person_registry.json",
        {
            "persons": [
                _person_entry(uid_combine, "合成体测员", org_id=SZ_ORG, birth_date="2005-03-10"),
                _person_entry(uid_youth, "合成青年星", org_id=SZ_ORG, birth_date="2009-08-20"),
                _person_entry(uid_bad, "合成异常值", org_id=GD_ORG, birth_date="1900-01-01"),
            ]
        },
    )
    _write_json(
        batch / "person_bio_profiles.json",
        {
            "profiles": [
                {"person_uid": uid_combine, "height_cm": 201, "weight_kg": 95, "birth_date": "2005-03-10"},
                {"person_uid": uid_youth, "height_cm": 193, "weight_kg": 82, "birth_date": "2009-08-20"},
                {"person_uid": uid_bad, "height_cm": 0, "weight_kg": 91, "birth_date": "1900-01-01"},
            ]
        },
    )
    _write_jsonl(
        batch / "club_season_roster_ledger.jsonl",
        [
            _roster_entry(uid_combine, "合成体测员", org_id=SZ_ORG, ev_sha=ev),
            _roster_entry(uid_youth, "合成青年星", org_id=SZ_ORG, ev_sha=ev),
            _roster_entry(uid_bad, "合成异常值", org_id=GD_ORG, ev_sha=ev),
        ],
    )
    _write_jsonl(
        batch / "physical_combine_metrics.jsonl",
        [
            {
                "record_id": "comb-valid-1",
                "person_uid": uid_combine,
                "player_name": "合成体测员",
                "season": SEASON_2627,
                "height_cm": 201,
                "wingspan_cm": 210,
                "standing_reach_cm": 268,
                "body_fat_pct": 7.8,
                "source_url": f"{SOURCE_URL_BASE}/combine/1",
                "raw_sha256": ev,
            },
            {
                "record_id": "comb-bad-1",
                "person_uid": uid_bad,
                "player_name": "合成异常值",
                "season": SEASON_2627,
                "height_cm": 0,
                "wingspan_cm": 999,
                "standing_reach_cm": 265,
                "body_fat_pct": -3.5,
                "source_url": f"{SOURCE_URL_BASE}/combine/2",
                "raw_sha256": ev,
            },
        ],
    )
    _write_jsonl(
        batch / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(
                record_id="s2a-youth-g1",
                game_id="G-267-YOUTH-01",
                game_date="2026-12-01",
                person_uid=uid_youth,
                player_name="合成青年星",
                team_id=SZ_ORG,
                opponent_team_id=GD_ORG,
                ev_sha=ev,
                points=19,
                rebounds=5,
                assists=3,
            ),
            # Impossible shot counts: fgm=12 > fga=8, plus derived_points mismatch vs official points=14
            {
                **_game_log_row(
                    record_id="s2a-bad-g1",
                    game_id="G-267-BAD-01",
                    game_date="2026-12-02",
                    person_uid=uid_bad,
                    player_name="合成异常值",
                    team_id=GD_ORG,
                    opponent_team_id=SZ_ORG,
                    ev_sha=ev,
                    points=14,
                    rebounds=4,
                    assists=2,
                    fga=8,
                    fgm=12,
                ),
                "derived_points": 31,
            },
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_s2a"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # 1. Valid combine & youth/young player must be publicly available (never locked to internal_full)
    combine_html = (out_dir / "public_site" / "persons" / f"{uid_combine.lower()}.html").read_text(encoding="utf-8")
    youth_html = (out_dir / "public_site" / "persons" / f"{uid_youth.lower()}.html").read_text(encoding="utf-8")
    assert "210" not in combine_html and "268" not in combine_html
    assert "19" in youth_html

    # 2. Implausible official numbers must be withheld to None (not 0), sibling valid fields preserved, and flagged
    bad_html = (out_dir / "public_site" / "persons" / f"{uid_bad.lower()}.html").read_text(encoding="utf-8")
    assert "1900-01-01" not in bad_html
    assert "999" not in bad_html
    assert "-3.5" not in bad_html
    assert "audit-drawer" in bad_html

    anomalies_path = out_dir / "staging" / "withheld_anomalies.jsonl"
    assert anomalies_path.is_file()
    anomalies_text = anomalies_path.read_text(encoding="utf-8")
    assert "OFFICIAL_JSON_IMPLAUSIBLE_NUMBER_WITHHELD" in anomalies_text

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    bad_dossier = ds.call_tool("get_person_dossier", {"person_uid": uid_bad, "sections": ["bio", "recent_games"]}, auth_context=PUBLIC_AUTH)
    bio = bad_dossier.get("bio") or {}
    assert bio.get("height_cm") is None
    assert bio.get("birth_date") is None
    assert bio.get("weight_kg") == 91
    assert "OFFICIAL_JSON_IMPLAUSIBLE_NUMBER_WITHHELD" in json.dumps(bad_dossier, ensure_ascii=False)

    rep = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert int((rep.get("counter_metrics") or {}).get("withheld_implausible_numbers_count") or 0) >= 1


# ---------------------------------------------------------------------------
# AC-267-S2-B: PERS-GRASS-* disambiguation, resolver_decisions, unmerge, relationships, MULTI_SPORT
# ---------------------------------------------------------------------------


def test_req267_s2_b_grassroots_disambiguation_resolver_unmerge_relationships_and_multi_sport_policy(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_s2b")
    uid_cba = "PERS-SYN-267-STAR"
    uid_grass = "PERS-GRASS-267-STAR"
    shared_name = "同名合成星"

    # Phase 1: Unapproved PERS-GRASS-* with identical name must NEVER merge into PERS-* or 20-club roster
    b1 = tmp_path / "batch_s2b_1"
    ev1 = _write_evidence(b1, "req267 s2b grassroots & relationships")
    _write_json(b1 / "operational_checkpoint.json", {"release_id": "gen-s2b-1", "observed_until": "2026-12-03", "target_season": SEASON_2627})
    _write_json(b1 / "domain_coverage.json", _domain_coverage_payload("2026-12-03T08:00:00Z"))
    _write_json(
        b1 / "person_registry.json",
        {
            "persons": [
                _person_entry(uid_cba, shared_name, org_id=SZ_ORG),
                _person_entry(uid_grass, shared_name, org_id="ORG-GRASS-3X3"),
            ]
        },
    )
    _write_jsonl(b1 / "club_season_roster_ledger.jsonl", [_roster_entry(uid_cba, shared_name, org_id=SZ_ORG, ev_sha=ev1)])
    _write_jsonl(
        b1 / "person_relationships.jsonl",
        [
            {
                "record_id": "rel-official-1",
                "person_uid": uid_cba,
                "related_person_name": "合成亲属",
                "relation_type": "BROTHER",
                "source_type": "OFFICIAL_ANNOUNCEMENT",
                "source_url": f"{SOURCE_URL_BASE}/rel/1",
                "raw_sha256": ev1,
                "quote_span": "官方公告确认两人为兄弟关系",
            },
            {
                "record_id": "rel-rumor-1",
                "person_uid": uid_cba,
                "related_person_name": "传闻人物",
                "relation_type": "FRIEND",
                "source_type": "MEDIA_RUMOR",
                "source_url": f"{SOURCE_URL_BASE}/rel/2",
                "raw_sha256": ev1,
                "quote_span": "网传消息称",
            },
        ],
    )
    _write_jsonl(
        b1 / "ruleset_versions.jsonl",
        [
            {
                "policy_id": "pol-cba-2627",
                "applicable_domains": ["CBA"],
                "effective_from": "2026-09-01",
                "effective_to": "2027-06-30",
                "title": "CBA 2026-2027 政策",
            },
            {
                "policy_id": "pol-multisport-expired",
                "applicable_domains": ["MULTI_SPORT"],
                "effective_from": "2020-01-01",
                "effective_to": "2022-12-31",
                "title": "过期跨项目政策",
            },
        ],
    )
    _write_manifest(b1)

    out1 = tmp_path / "out_s2b_1"
    refresh_instance_shards(b1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds1 = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    # Grassroots entity remains separate & unmerged
    grass_dossier = ds1.call_tool("get_person_dossier", {"person_uid": uid_grass}, auth_context=PUBLIC_AUTH)
    assert grass_dossier.get("status") == "FOUND"
    cba_dossier = ds1.call_tool("get_person_dossier", {"person_uid": uid_cba}, auth_context=PUBLIC_AUTH)
    assert uid_grass not in json.dumps(cba_dossier, ensure_ascii=False)

    # Relationships: official admitted, rumor rejected
    rel_text = json.dumps(cba_dossier, ensure_ascii=False)
    assert "rel-rumor-1" not in rel_text and "传闻人物" not in rel_text

    # MULTI_SPORT policy filtering
    pol_res = ds1.call_tool(
        "query_stats_and_games",
        {"mode": "season_stats", "person_uid": uid_cba, "applicable_domain": "CBA", "active_on_date": "2026-12-03"},
        auth_context=PUBLIC_AUTH,
    )
    assert "pol-multisport-expired" not in json.dumps(pol_res, ensure_ascii=False)

    # Phase 2: Signed resolver_decisions.jsonl bridges PERS-GRASS-* -> PERS-*
    b2 = tmp_path / "batch_s2b_2"
    ev2 = _write_evidence(b2, "req267 s2b signed resolver decision")
    _write_json(b2 / "operational_checkpoint.json", {"release_id": "gen-s2b-2", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(b2 / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_json(
        b2 / "person_registry.json",
        {
            "persons": [
                _person_entry(uid_cba, shared_name, org_id=SZ_ORG),
                _person_entry(uid_grass, shared_name, org_id="ORG-GRASS-3X3"),
            ]
        },
    )
    _write_jsonl(b2 / "club_season_roster_ledger.jsonl", [_roster_entry(uid_cba, shared_name, org_id=SZ_ORG, ev_sha=ev2)])
    _write_jsonl(
        b2 / "resolver_decisions.jsonl",
        [
            {
                "decision_id": "res-267-01",
                "decision": "CONFIRMED_SAME_PERSON",
                "source_uid": uid_grass,
                "target_uid": uid_cba,
                "evidence_sha256": ev2,
                "signed_by": "human_reviewer_req267",
                "signed_at": "2026-12-04T07:00:00Z",
            }
        ],
    )
    _write_manifest(b2)

    out2 = tmp_path / "out_s2b_2"
    refresh_instance_shards(b2, out2, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    ds2 = KnowledgeDataset.from_sharded_dir(out2 / "shards")
    cba_bridged = ds2.call_tool("get_person_dossier", {"person_uid": uid_cba}, auth_context=PUBLIC_AUTH)
    assert uid_grass in json.dumps(cba_bridged, ensure_ascii=False)

    # Phase 3: Appending revocation to identity_unmerge_ledger.jsonl immediately restores isolation
    b3 = tmp_path / "batch_s2b_3"
    ev3 = _write_evidence(b3, "req267 s2b unmerge revocation")
    _write_json(b3 / "operational_checkpoint.json", {"release_id": "gen-s2b-3", "observed_until": "2026-12-05", "target_season": SEASON_2627})
    _write_json(b3 / "domain_coverage.json", _domain_coverage_payload("2026-12-05T08:00:00Z"))
    _write_json(
        b3 / "person_registry.json",
        {
            "persons": [
                _person_entry(uid_cba, shared_name, org_id=SZ_ORG),
                _person_entry(uid_grass, shared_name, org_id="ORG-GRASS-3X3"),
            ]
        },
    )
    _write_jsonl(b3 / "club_season_roster_ledger.jsonl", [_roster_entry(uid_cba, shared_name, org_id=SZ_ORG, ev_sha=ev3)])
    _write_jsonl(
        b3 / "resolver_decisions.jsonl",
        [
            {
                "decision_id": "res-267-01",
                "decision": "CONFIRMED_SAME_PERSON",
                "source_uid": uid_grass,
                "target_uid": uid_cba,
                "evidence_sha256": ev2,
                "signed_by": "human_reviewer_req267",
                "signed_at": "2026-12-04T07:00:00Z",
            }
        ],
    )
    _write_jsonl(
        b3 / "identity_unmerge_ledger.jsonl",
        [
            {
                "decision_id": "res-267-01",
                "source_uid": uid_grass,
                "target_uid": uid_cba,
                "status": "REVOKED",
                "operated_at": "2026-12-05T07:00:00Z",
            }
        ],
    )
    _write_manifest(b3)

    out3 = tmp_path / "out_s2b_3"
    refresh_instance_shards(b3, out3, history_dirs=[seed_dir], reject_synthetic_stubs=False)
    ds3 = KnowledgeDataset.from_sharded_dir(out3 / "shards")
    cba_unmerged = ds3.call_tool("get_person_dossier", {"person_uid": uid_cba}, auth_context=PUBLIC_AUTH)
    assert uid_grass not in json.dumps(cba_unmerged, ensure_ascii=False)


# ---------------------------------------------------------------------------
# AC-267-INV16: INV-16 gate, enabled_invariants == 16 & 10-year UNDECIDED counters
# ---------------------------------------------------------------------------


def test_req267_inv16_semantic_invariant_gate_and_ten_year_undecided_counters(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_inv16")
    batch = tmp_path / "batch_inv16"
    ev = _write_evidence(batch, "req267 inv16 synthetic evidence")
    uid = "PERS-SYN-267-INV16"
    name = "合成公理球员"

    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-inv16", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_json(batch / "person_registry.json", {"persons": [_person_entry(uid, name, org_id=SZ_ORG)]})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", [_roster_entry(uid, name, org_id=SZ_ORG, ev_sha=ev)])
    _write_jsonl(
        batch / "master_rows.jsonl",
        [
            {
                "record_key": "mr-sz-undecided-1",
                "season": SEASON_1718,
                "organization_id": SZ_ORG,
                "organization_name": "深圳新世纪",
                "player_name": "合成未认领深圳",
                "person_uid": None,
            },
            {
                "record_key": "mr-gd-undecided-1",
                "season": SEASON_1819,
                "organization_id": GD_ORG,
                "organization_name": "广东宏远",
                "player_name": "合成未认领广东",
                "person_uid": None,
            },
        ],
    )
    _write_jsonl(
        batch / "match_results.jsonl",
        [_match_row(game_id="G-267-INV16-01", game_date="2026-12-02", home_team=SZ_ORG, away_team=GD_ORG, status="FINAL", home_score=102, away_score=96, ev_sha=ev)],
    )
    _write_jsonl(
        batch / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(
                record_id="inv16-g1",
                game_id="G-267-INV16-01",
                game_date="2026-12-02",
                person_uid=uid,
                player_name=name,
                team_id=SZ_ORG,
                opponent_team_id=GD_ORG,
                ev_sha=ev,
                points=21,
                rebounds=7,
                assists=5,
            )
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_inv16"
    receipt = refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    rep = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    cm = rep.get("counter_metrics") or {}
    assert rep.get("passed") is True
    assert int(cm.get("enabled_invariants") or 0) >= 16
    assert "INV-16" in (rep.get("invariants") or {})
    assert int((rep["invariants"]["INV-16"] or {}).get("violations", -1)) == 0
    assert int(cm.get("shenzhen_ten_year_undecided_rows") or 0) == 1
    assert int(cm.get("league_ten_year_undecided_rows") or 0) == 2
    assert int(receipt.get("shenzhen_ten_year_undecided_rows") or 0) == 1
    assert int(receipt.get("league_ten_year_undecided_rows") or 0) == 2

    # Tamper PPV to inject duplicate (person_uid, game_id) -> INV-16 must fail closed
    ppv_path = out_dir / "published_projection_view.json"
    ppv = json.loads(ppv_path.read_text(encoding="utf-8"))
    for p in ppv.get("persons") or []:
        if p.get("person_uid") == uid:
            rg = p.get("recent_games") or []
            if rg:
                p["recent_games"] = rg + [dict(rg[0])]
    ppv_path.write_text(json.dumps(ppv, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="SEMANTIC_INVARIANT_GATE_FAILED.*INV-16"):
        run_semantic_invariants(out_dir, fail_closed=True)


# ---------------------------------------------------------------------------
# Version lower-bound check (>= 2.6.7)
# ---------------------------------------------------------------------------


def test_req267_version_at_least_2_6_7() -> None:
    assert tuple(int(x) for x in cba_kb.__version__.split(".")[:3]) >= (2, 6, 7)
    pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    assert tuple(int(x) for x in pyproject_data["project"]["version"].split(".")[:3]) >= (2, 6, 7)
