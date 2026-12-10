"""REQ-267-3 (v2.6.7-3 / Release Tag v2.6.7.post3 · Stage 2.5) Stage A frozen T1 acceptance tests.

100% synthetic/desensitized fixtures. Zero writes to private instance, Oracle, or Google Drive.
Falsifies Release v2.6.7.post2 (2069711bc70ce9fc1b35df359399cef90e14042b) across 6 AC groups:
- AC-267-3-E1: Live read-only upstream_collector_health probe via kb_status & GET /healthz
  (including symlink-dereferenced approved/snapshots/batch-xxx, shard_dir.parent.parent/approved,
  CBA_KB_APPROVED_RUNTIME_DIR override, and path/extension redaction).
- AC-267-3-E2: Native evidence_grade (A/B/C/D), source_badge, and epistemic_status across
  list_changes, search_evidence, read_evidence, and query_official_events.
- AC-267-3-E3: Inline home_standing_brief / away_standing_brief in match_results & list_changes,
  public-tier key_players, SCHEDULED ascending sort, and query_stats_and_games(mode="standings").
- AC-267-3-E4: changes_ledger social_posts delta tracking with SELF_STATEMENT & C/D grading,
  plus tier/revocation filtering.
- AC-267-3-YOUTH: 100% zero restriction on youth matches (U19) and young players (< 18 years old).
- AC-267-3-E5: deploy/oracle/cba-kb-engine-refresh.{service,timer} OnSuccess chain & timer windows.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest

from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext, MCPACLConfig
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset

REPO_ROOT = Path(__file__).resolve().parents[2]

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
BJ_ORG = "ORG-CBA-BEIJING"
SH_ORG = "ORG-CBA-SHANGHAI"
SEASON_1718 = "2017-2018"
SEASON_1819 = "2018-2019"
SEASON_1920 = "2019-2020"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

PUBLIC_AUTH = AuthContext("public", "test-req267-3", "test:public", True)
OWNER_AUTH = AuthContext("owner", "test-req267-3", "test:owner", True)
SOURCE_URL_BASE = "https://records.req267-3.test/official"

_ORG_DISPLAY = {
    SZ_ORG: "深圳马可波罗",
    GD_ORG: "广东东阳光",
    BJ_ORG: "北京北汽",
    SH_ORG: "上海久事",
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


def _all_change_items(res: Dict[str, Any]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for key in ("newly_occurred_changes", "historical_backfills_and_corrections", "items"):
        val = res.get(key)
        if isinstance(val, list):
            items.extend(x for x in val if isinstance(x, dict))
    return items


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


def _init_seed(root: Path, *, observed_until: str = "2026-12-03", release_id: str = "seed-267-3") -> Path:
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
    points: int = 18,
    rebounds: int = 6,
    assists: int = 4,
    match_type: str = "常规赛",
    competition: str = "CBA",
    captured_at: str = "2026-12-05T15:00:00Z",
) -> Dict[str, Any]:
    tpm = 2 if points >= 6 else 0
    ftm = 2 if points >= 2 else 0
    rem = points - tpm - ftm
    if rem % 2 != 0:
        ftm += 1
        rem -= 1
    fgm = max(0, rem // 2)
    fga = max(12, fgm)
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
        "season": SEASON_2627,
        "match_type": match_type,
        "game_id": game_id,
        "game_date": game_date,
        "round_label": "第5轮",
        "home_away": "HOME" if team_id == SZ_ORG else "AWAY",
        "team_id": team_id,
        "team_name": _ORG_DISPLAY.get(team_id, team_id),
        "opponent_team_id": opponent_team_id,
        "opponent_team_name": _ORG_DISPLAY.get(opponent_team_id, opponent_team_id),
        "did_not_play": False,
        "captured_at": captured_at,
        "metrics": {
            "minutes_played": 32.0,
            "points": points,
            "rebounds": rebounds,
            "assists": assists,
            "steals": 1,
            "blocks": 1,
            "turnovers": 2,
            "field_goals_attempted": fga,
            "field_goals_made": fgm,
            "three_point_attempted": 4,
            "three_point_made": tpm,
            "free_throws_attempted": 4,
            "free_throws_made": ftm,
        },
        "provenance": {
            "source_url": f"{SOURCE_URL_BASE}/games/{game_id}",
            "raw_sha256": ev_sha,
            "captured_at": captured_at,
        },
        "rights": {"classification": "PUBLIC_FACTUAL_STATS", "public_export_allowed": True},
    }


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
    match_type: str = "常规赛",
    competition: str = "CBA",
    captured_at: str = "2026-12-05T15:00:00Z",
) -> Dict[str, Any]:
    return {
        "schema": "cba-kb.match-result.v1",
        "record_id": f"match:{game_id}:{captured_at}",
        "game_id": game_id,
        "competition": competition,
        "season": SEASON_2627,
        "match_type": match_type,
        "round_label": "第5轮",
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


# ---------------------------------------------------------------------------
# AC-267-3-E1: Live read-only upstream_collector_health probe & redaction
# ---------------------------------------------------------------------------


def test_ac_267_3_e1_upstream_collector_health_live_probe_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_dir = _init_seed(tmp_path / "seed_e1", observed_until="2026-12-04")
    runtime = tmp_path / "runtime"
    approved_dir = runtime / "approved"
    batch_dir = approved_dir / "snapshots" / "batch-e1-ok"
    ev = _write_evidence(batch_dir, "synthetic e1 baseline evidence")
    uid = "PERS-a2673e1000000001"
    _write_json(batch_dir / "operational_checkpoint.json", {"release_id": "gen-e1", "observed_until": "2026-12-05", "target_season": SEASON_2627})
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-05T06:00:00Z"))
    _write_json(batch_dir / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": [_person_entry(uid, "合成探测员", org_id=SZ_ORG)]})
    _write_jsonl(batch_dir / "club_season_roster_ledger.jsonl", [_roster_entry(uid, "合成探测员", org_id=SZ_ORG, ev_sha=ev)])
    _write_manifest(batch_dir)

    current_link = approved_dir / "current"
    current_link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(batch_dir, current_link)

    _write_jsonl(
        approved_dir / "runs.jsonl",
        [
            {
                "run_id": "run-e1-ok",
                "status": "SUCCEEDED",
                "started_at": "2026-12-05T04:20:00Z",
                "finished_at": "2026-12-05T04:29:54Z",
            }
        ],
    )
    _write_json(
        approved_dir / "source_health.json",
        {
            "last_status": "SUCCEEDED",
            "consecutive_failures": 0,
            "last_attempt_at": "2026-12-05T04:29:54Z",
            "last_success_at": "2026-12-05T04:29:54Z",
            "is_degraded": False,
        },
    )

    engine_current = runtime / "engine_current"
    # Pass symlink-dereferenced .../approved/snapshots/batch-e1-ok just like systemd ExecStart
    refresh_instance_shards(
        current_link.resolve(),
        engine_current,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
    )

    ds = KnowledgeDataset.from_sharded_dir(engine_current / "shards")
    server = TieredKnowledgeMCPServer(ds)
    acl = MCPACLConfig(anonymous_tier="public")

    # Simulate upstream collector failing twice WITHOUT re-running refresh_instance_shards
    _write_jsonl(
        approved_dir / "runs.jsonl",
        [
            {
                "run_id": "run-e1-ok",
                "status": "SUCCEEDED",
                "started_at": "2026-12-05T04:20:00Z",
                "finished_at": "2026-12-05T04:29:54Z",
            },
            {
                "run_id": "run-e1-fail-1",
                "status": "FAILED",
                "started_at": "2026-12-06T00:10:00Z",
                "finished_at": "2026-12-06T00:12:00Z",
                "failure_class": "CONTRACT_VALIDATION_FAILED",
                "error_detail": "AUTHORITATIVE_SEED_SPLIT_FOUND",
            },
            {
                "run_id": "run-e1-fail-2",
                "status": "FAILED",
                "started_at": "2026-12-06T00:35:00Z",
                "finished_at": "2026-12-06T00:37:42Z",
                "failure_class": "CONTRACT_VALIDATION_FAILED",
                "error_detail": f"{tmp_path}/approved/runs.jsonl AUTHORITATIVE_SEED_SPLIT_FOUND",
            },
        ],
    )
    _write_json(
        approved_dir / "source_health.json",
        {
            "last_status": "FAILED",
            "consecutive_failures": 2,
            "last_attempt_at": "2026-12-06T00:37:42Z",
            "last_success_at": "2026-12-05T04:29:54Z",
            "last_error_class": "CONTRACT_VALIDATION_FAILED",
            "last_error_detail": "AUTHORITATIVE_SEED_SPLIT_FOUND",
            "is_degraded": True,
        },
    )

    for auth in (PUBLIC_AUTH, OWNER_AUTH):
        status_res = ds.call_tool("kb_status", {}, auth_context=auth)
        assert "upstream_collector_health" in status_res
        uch = status_res["upstream_collector_health"]
        assert uch["last_status"] == "FAILED"
        assert uch["consecutive_failures"] == 2
        assert uch["is_degraded"] is True
        assert uch["last_error_class"] == "CONTRACT_VALIDATION_FAILED"
        assert uch["last_error_detail"] == "AUTHORITATIVE_SEED_SPLIT_FOUND"
        assert uch["last_attempt_at"]
        assert uch["last_success_at"]
        dumped = json.dumps(status_res, ensure_ascii=False)
        assert str(tmp_path) not in dumped
        assert "runs.jsonl" not in dumped
        assert ".json" not in dumped

    http_code, _, http_body = handle_mcp_http_request(
        "GET", "/healthz", {}, b"", server=server, acl=acl
    )
    assert http_code == 200
    health_json = json.loads(http_body.decode("utf-8"))
    assert "upstream_collector_health" in health_json
    assert health_json["upstream_collector_health"]["last_status"] == "FAILED"
    assert health_json["upstream_collector_health"]["consecutive_failures"] == 2
    assert health_json["upstream_collector_health"]["is_degraded"] is True
    assert health_json["upstream_collector_health"]["last_error_detail"] == "AUTHORITATIVE_SEED_SPLIT_FOUND"

    # Verify CBA_KB_APPROVED_RUNTIME_DIR override takes precedence
    override_approved = tmp_path / "override_approved"
    _write_jsonl(
        override_approved / "runs.jsonl",
        [
            {
                "run_id": "run-override-ok",
                "status": "SUCCEEDED",
                "started_at": "2026-12-06T01:00:00Z",
                "finished_at": "2026-12-06T01:05:00Z",
            }
        ],
    )
    _write_json(
        override_approved / "source_health.json",
        {
            "last_status": "SUCCEEDED",
            "consecutive_failures": 0,
            "last_attempt_at": "2026-12-06T01:05:00Z",
            "last_success_at": "2026-12-06T01:05:00Z",
            "is_degraded": False,
        },
    )
    monkeypatch.setenv("CBA_KB_APPROVED_RUNTIME_DIR", str(override_approved))
    override_status = ds.call_tool("kb_status", {}, auth_context=PUBLIC_AUTH)
    assert override_status["upstream_collector_health"]["last_status"] == "SUCCEEDED"
    assert override_status["upstream_collector_health"]["consecutive_failures"] == 0
    assert override_status["upstream_collector_health"]["is_degraded"] is False


# ---------------------------------------------------------------------------
# AC-267-3-E2: A/B/C/D evidence_grade, source_badge, and epistemic_status
# ---------------------------------------------------------------------------


def test_ac_267_3_e2_evidence_grade_badge_and_epistemic_status(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_e2", observed_until="2026-12-03")
    uid_adult = "PERS-a2673e2000000001"

    # Gen 1 baseline
    batch1 = tmp_path / "batch_e2_1"
    ev1 = _write_evidence(batch1, "gen1 baseline evidence")
    _write_json(batch1 / "operational_checkpoint.json", {"release_id": "gen-e2-1", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(batch1 / "domain_coverage.json", _domain_coverage_payload("2026-12-04T06:00:00Z"))
    _write_json(batch1 / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": [_person_entry(uid_adult, "合成信源员", org_id=SZ_ORG)]})
    _write_jsonl(batch1 / "club_season_roster_ledger.jsonl", [_roster_entry(uid_adult, "合成信源员", org_id=SZ_ORG, ev_sha=ev1)])
    _write_manifest(batch1)
    out1 = tmp_path / "out_e2_1"
    refresh_instance_shards(batch1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # Gen 2 adding A, B, C, D graded records
    batch2 = tmp_path / "batch_e2_2"
    ev_a = _write_evidence(batch2, "CBA官方赛果与注册公示原文：深圳马可波罗108比102胜广东东阳光。")
    ev_b = _write_evidence(batch2, "新华社体育快讯：深圳马可波罗本轮主场展现强劲防守体系。")
    ev_c = _write_evidence(batch2, "体坛周报深度解析：深圳队轮换阵容深度持续提升。")
    _write_json(batch2 / "operational_checkpoint.json", {"release_id": "gen-e2-2", "observed_until": "2026-12-05", "target_season": SEASON_2627})
    _write_json(batch2 / "domain_coverage.json", _domain_coverage_payload("2026-12-05T06:00:00Z"))
    _write_json(batch2 / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": [_person_entry(uid_adult, "合成信源员", org_id=SZ_ORG)]})
    _write_jsonl(batch2 / "club_season_roster_ledger.jsonl", [_roster_entry(uid_adult, "合成信源员", org_id=SZ_ORG, ev_sha=ev_a)])
    _write_jsonl(
        batch2 / "match_results.jsonl",
        [
            _match_row(
                game_id="G-267-3-E2-01",
                game_date="2026-12-05",
                home_team="深圳马可波罗",
                away_team="广东东阳光",
                status="FINAL",
                home_score=108,
                away_score=102,
                ev_sha=ev_a,
            )
        ],
    )
    _write_jsonl(
        batch2 / "official_events.jsonl",
        [
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "EVT-267-3-E2-01",
                "revision_id": "1",
                "event_domain": "REGISTRATION_NOTICE",
                "season": SEASON_2627,
                "person_uids": [uid_adult],
                "organization_ids": [SZ_ORG],
                "occurred_date": "2026-12-05",
                "known_time": "2026-12-05T10:00:00Z",
                "published_at": "2026-12-05T10:00:00Z",
                "captured_at": "2026-12-05T10:05:00Z",
                "title": "CBA官方注册变更公示",
                "summary": "合成信源员完成本赛季注册。",
                "source_url": "https://www.cbaleague.com/official/notice-e2",
                "raw_sha256": ev_a,
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            }
        ],
    )
    _write_json(
        batch2 / "story_records.json",
        {
            "records": [
                {
                    "schema": "cba-kb.story-record.v1",
                    "story_id": "story_2673000000000000000000b1",
                    "title": "新华社：深圳主场防守体系获肯定",
                    "occurred_season": SEASON_2627,
                    "occurred_date": "2026-12-05",
                    "published_at": "2026-12-05T18:00:00Z",
                    "ingested_at": "2026-12-05T18:10:00Z",
                    "canonical_source": {
                        "source_id": "src-e2-grade-b",
                        "title": "新华社体育快讯",
                        "publisher": "新华社",
                        "source_kind": "authoritative_media",
                        "url": "https://news.req267-3.test/xinhua-e2",
                        "raw_sha256": ev_b,
                    },
                    "deduped_reprints": [],
                    "participants": [
                        {
                            "person_uid": uid_adult,
                            "display_name": "合成信源员",
                            "role": "SUBJECT_INTERVIEWEE",
                            "internal_verbatim_or_note": None,
                            "public_perspective_summary": "新华社体育快讯",
                        }
                    ],
                    "organization_ids": [SZ_ORG],
                    "visibility": "public_safe",
                    "visibility_policy": {"public_export_allowed": True},
                },
                {
                    "schema": "cba-kb.story-record.v1",
                    "story_id": "story_2673000000000000000000c1",
                    "title": "体坛周报：深圳轮换深度解析",
                    "occurred_season": SEASON_2627,
                    "occurred_date": "2026-12-05",
                    "published_at": "2026-12-05T19:00:00Z",
                    "ingested_at": "2026-12-05T19:10:00Z",
                    "canonical_source": {
                        "source_id": "src-e2-grade-c",
                        "title": "体坛周报深度解析",
                        "publisher": "体坛周报",
                        "source_kind": "professional_media",
                        "url": "https://sports.req267-3.test/titan-e2",
                        "raw_sha256": ev_c,
                    },
                    "deduped_reprints": [],
                    "participants": [
                        {
                            "person_uid": uid_adult,
                            "display_name": "合成信源员",
                            "role": "SUBJECT_INTERVIEWEE",
                            "internal_verbatim_or_note": None,
                            "public_perspective_summary": "体坛周报深度解析",
                        }
                    ],
                    "organization_ids": [SZ_ORG],
                    "visibility": "public_safe",
                    "visibility_policy": {"public_export_allowed": True},
                },
            ]
        },
    )
    _write_jsonl(
        batch2 / "social_posts.jsonl",
        [
            {
                "post_id": "POST-267-3-E2-D1",
                "account_id": "SOC-E2-ADULT",
                "person_uid": uid_adult,
                "platform": "weibo",
                "content": "感谢主场球迷支持，继续全力以赴！",
                "published_at": "2026-12-05T21:00:00Z",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            }
        ],
    )
    _write_manifest(batch2)
    out2 = tmp_path / "out_e2_2"
    refresh_instance_shards(
        batch2, out2, history_dirs=[seed_dir], previous_output_dir=out1, reject_synthetic_stubs=False
    )

    ds1 = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    gen_1 = ds1.call_tool("kb_status", {}, auth_context=PUBLIC_AUTH).get("generation_id")
    ds = KnowledgeDataset.from_sharded_dir(out2 / "shards")

    # 1. list_changes
    changes = ds.call_tool("list_changes", {"since_generation_id": gen_1, "limit": 50}, auth_context=PUBLIC_AUTH)
    items = _all_change_items(changes)
    assert items
    for it in items:
        assert it.get("evidence_grade") in {"A", "B", "C", "D"}
        assert isinstance(it.get("source_badge"), str) and it["source_badge"].startswith(f"[{it['evidence_grade']}·")
        assert it.get("epistemic_status")

    match_items = [x for x in items if x.get("domain") == "match_results"]
    assert match_items and match_items[0]["evidence_grade"] == "A"
    assert match_items[0]["source_badge"] == "[A·CBA官方数据]"

    social_items = [x for x in items if x.get("domain") == "social_posts"]
    assert social_items and social_items[0]["evidence_grade"] == "D"
    assert social_items[0]["source_badge"] == "[D·当事人自述]"
    assert social_items[0]["epistemic_status"] == "SELF_STATEMENT"

    # 2. search_evidence & read_evidence
    search_b = ds.call_tool("search_evidence", {"query": "新华社", "limit": 5}, auth_context=PUBLIC_AUTH)
    hits_b = search_b.get("hits") or search_b.get("results") or []
    assert hits_b
    assert hits_b[0].get("evidence_grade") == "B"
    assert hits_b[0].get("source_badge") == "[B·权威央媒]"
    assert hits_b[0].get("epistemic_status")

    read_b = ds.call_tool("read_evidence", {"source_id": "src-e2-grade-b"}, auth_context=PUBLIC_AUTH)
    assert read_b.get("evidence_grade") == "B"
    assert read_b.get("source_badge") == "[B·权威央媒]"
    assert read_b.get("epistemic_status")

    search_c = ds.call_tool("search_evidence", {"query": "体坛周报", "limit": 5}, auth_context=PUBLIC_AUTH)
    hits_c = search_c.get("hits") or search_c.get("results") or []
    assert hits_c
    assert hits_c[0].get("evidence_grade") == "C"
    assert hits_c[0].get("source_badge") == "[C·专业媒体]"

    # 3. query_official_events
    ev_res = ds.call_tool("query_official_events", {"organization_id": SZ_ORG}, auth_context=PUBLIC_AUTH)
    ev_rows = ev_res.get("events") or ev_res.get("records") or []
    assert ev_rows
    assert ev_rows[0].get("evidence_grade") == "A"
    assert str(ev_rows[0].get("source_badge") or "").startswith("[A·")
    assert ev_rows[0].get("epistemic_status") == "CANONICAL_FACT"


# ---------------------------------------------------------------------------
# AC-267-3-E3: Inline standings brief, public key_players, SCHEDULED asc & mode="standings"
# ---------------------------------------------------------------------------


def test_ac_267_3_e3_match_standings_brief_public_key_players_scheduled_asc_and_standings_mode(
    tmp_path: Path,
) -> None:
    seed_dir = _init_seed(tmp_path / "seed_e3", observed_until="2026-12-03")
    uid_sz = "PERS-a2673e3000000001"
    uid_gd = "PERS-a2673e3000000002"

    batch1 = tmp_path / "batch_e3_1"
    ev1 = _write_evidence(batch1, "e3 gen1 baseline")
    _write_json(batch1 / "operational_checkpoint.json", {"release_id": "gen-e3-1", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(batch1 / "domain_coverage.json", _domain_coverage_payload("2026-12-04T06:00:00Z"))
    _write_json(
        batch1 / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                _person_entry(uid_sz, "合成深圳锋", org_id=SZ_ORG),
                _person_entry(uid_gd, "合成广东卫", org_id=GD_ORG),
            ],
        },
    )
    _write_jsonl(
        batch1 / "club_season_roster_ledger.jsonl",
        [
            _roster_entry(uid_sz, "合成深圳锋", org_id=SZ_ORG, ev_sha=ev1),
            _roster_entry(uid_gd, "合成广东卫", org_id=GD_ORG, ev_sha=ev1),
        ],
    )
    _write_manifest(batch1)
    out1 = tmp_path / "out_e3_1"
    refresh_instance_shards(batch1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    batch2 = tmp_path / "batch_e3_2"
    ev2 = _write_evidence(batch2, "e3 gen2 matches and standings evidence")
    _write_json(batch2 / "operational_checkpoint.json", {"release_id": "gen-e3-2", "observed_until": "2026-12-06", "target_season": SEASON_2627})
    _write_json(batch2 / "domain_coverage.json", _domain_coverage_payload("2026-12-06T06:00:00Z"))
    _write_json(
        batch2 / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                _person_entry(uid_sz, "合成深圳锋", org_id=SZ_ORG),
                _person_entry(uid_gd, "合成广东卫", org_id=GD_ORG),
            ],
        },
    )
    _write_jsonl(
        batch2 / "club_season_roster_ledger.jsonl",
        [
            _roster_entry(uid_sz, "合成深圳锋", org_id=SZ_ORG, ev_sha=ev2),
            _roster_entry(uid_gd, "合成广东卫", org_id=GD_ORG, ev_sha=ev2),
        ],
    )
    _write_jsonl(
        batch2 / "club_season_standings.jsonl",
        [
            {
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "season_team_name": "深圳马可波罗",
                "wins": 12,
                "losses": 4,
                "rank": 3,
                "source_url": f"{SOURCE_URL_BASE}/standings-sz",
                "regular_raw_sha256": ev2,
            },
            {
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "season_team_name": "广东东阳光",
                "wins": 14,
                "losses": 2,
                "rank": 1,
                "source_url": f"{SOURCE_URL_BASE}/standings-gd",
                "regular_raw_sha256": ev2,
            },
            {
                "organization_id": BJ_ORG,
                "season": SEASON_2627,
                "season_team_name": "北京北汽",
                "wins": 10,
                "losses": 6,
                "rank": None,
                "source_url": f"{SOURCE_URL_BASE}/standings-bj",
                "regular_raw_sha256": ev2,
            },
        ],
    )
    _write_jsonl(
        batch2 / "match_results.jsonl",
        [
            _match_row(
                game_id="G-267-3-E3-FINAL-1",
                game_date="2026-12-05",
                home_team="深圳马可波罗",
                away_team="广东东阳光",
                status="FINAL",
                home_score=108,
                away_score=102,
                ev_sha=ev2,
            ),
            _match_row(
                game_id="G-267-3-E3-FINAL-2",
                game_date="2026-12-05",
                home_team="上海久事",
                away_team="北京北汽",
                status="FINAL",
                home_score=95,
                away_score=99,
                ev_sha=ev2,
            ),
            _match_row(
                game_id="G-267-3-E3-SCHED-3",
                game_date="2026-12-15",
                home_team="深圳马可波罗",
                away_team="北京北汽",
                status="SCHEDULED",
                home_score=None,
                away_score=None,
                ev_sha=ev2,
            ),
            _match_row(
                game_id="G-267-3-E3-SCHED-1",
                game_date="2026-12-08",
                home_team="深圳马可波罗",
                away_team="广东东阳光",
                status="SCHEDULED",
                home_score=None,
                away_score=None,
                ev_sha=ev2,
            ),
            _match_row(
                game_id="G-267-3-E3-SCHED-2",
                game_date="2026-12-10",
                home_team="广东东阳光",
                away_team="北京北汽",
                status="SCHEDULED",
                home_score=None,
                away_score=None,
                ev_sha=ev2,
            ),
        ],
    )
    _write_jsonl(
        batch2 / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(
                record_id="e3-gl-sz",
                game_id="G-267-3-E3-FINAL-1",
                game_date="2026-12-05",
                person_uid=uid_sz,
                player_name="合成深圳锋",
                team_id=SZ_ORG,
                opponent_team_id=GD_ORG,
                ev_sha=ev2,
                points=28,
                rebounds=8,
                assists=5,
            ),
            _game_log_row(
                record_id="e3-gl-gd",
                game_id="G-267-3-E3-FINAL-1",
                game_date="2026-12-05",
                person_uid=uid_gd,
                player_name="合成广东卫",
                team_id=GD_ORG,
                opponent_team_id=SZ_ORG,
                ev_sha=ev2,
                points=22,
                rebounds=4,
                assists=7,
            ),
        ],
    )
    _write_manifest(batch2)
    out2 = tmp_path / "out_e3_2"
    refresh_instance_shards(
        batch2, out2, history_dirs=[seed_dir], previous_output_dir=out1, reject_synthetic_stubs=False
    )

    ds1 = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    gen_1 = ds1.call_tool("kb_status", {}, auth_context=PUBLIC_AUTH).get("generation_id")
    ds = KnowledgeDataset.from_sharded_dir(out2 / "shards")

    # 1. list_changes(domain="match_results") inline standings + key_players
    chg_matches = ds.call_tool("list_changes", {"since_generation_id": gen_1, "domain": "match_results"}, auth_context=PUBLIC_AUTH)
    chg_items = _all_change_items(chg_matches)
    assert chg_items
    by_gid_chg = {it.get("game_id"): it for it in chg_items if it.get("game_id")}
    assert "G-267-3-E3-FINAL-1" in by_gid_chg
    m1_chg = by_gid_chg["G-267-3-E3-FINAL-1"]
    assert m1_chg.get("home_standing_brief") == "12胜4负（第3名）"
    assert m1_chg.get("away_standing_brief") == "14胜2负（第1名）"
    assert m1_chg.get("key_players")

    m2_chg = by_gid_chg["G-267-3-E3-FINAL-2"]
    assert m2_chg.get("home_standing_brief") is None
    assert m2_chg.get("away_standing_brief") == "10胜6负"

    # 2. query_stats_and_games(mode="matches", status="FINAL") public key_players & standing_brief
    final_res = ds.call_tool("query_stats_and_games", {"mode": "matches", "status": "FINAL"}, auth_context=PUBLIC_AUTH)
    by_gid_mcp = {r["game_id"]: r for r in (final_res.get("matches") or [])}
    m1_mcp = by_gid_mcp["G-267-3-E3-FINAL-1"]
    assert m1_mcp.get("home_standing_brief") == "12胜4负（第3名）"
    assert m1_mcp.get("away_standing_brief") == "14胜2负（第1名）"
    assert m1_mcp.get("key_players")

    # 3. SCHEDULED ascending sort
    sched_res = ds.call_tool(
        {
            "mode": "matches",
            "status": "SCHEDULED",
            "date_from": "2026-12-07",
            "date_to": "2026-12-20",
            "limit": 2,
        }
        if False
        else "query_stats_and_games",
        {
            "mode": "matches",
            "status": "SCHEDULED",
            "date_from": "2026-12-07",
            "date_to": "2026-12-20",
            "limit": 2,
        },
        auth_context=PUBLIC_AUTH,
    )
    sched_rows = sched_res.get("matches") or []
    assert [r["game_id"] for r in sched_rows] == ["G-267-3-E3-SCHED-1", "G-267-3-E3-SCHED-2"]
    assert sched_rows[0]["home_score"] is None and sched_rows[0]["away_score"] is None
    assert sched_rows[0].get("home_standing_brief") == "12胜4负（第3名）"

    # 4. mode="standings"
    standings_res = ds.call_tool(
        "query_stats_and_games",
        {"mode": "standings", "season": SEASON_2627},
        auth_context=PUBLIC_AUTH,
    )
    assert standings_res.get("status") == "FOUND"
    assert standings_res.get("mode") == "standings"
    s_rows = standings_res.get("standings") or []
    assert [r["organization_id"] for r in s_rows] == [GD_ORG, SZ_ORG, BJ_ORG]
    assert s_rows[0]["standing_brief"] == "14胜2负（第1名）"
    assert s_rows[0]["win_rate"] == "87.5%"
    assert s_rows[2]["standing_brief"] == "10胜6负"


# ---------------------------------------------------------------------------
# AC-267-3-E4: changes_ledger social_posts delta & tier/revocation filtering
# ---------------------------------------------------------------------------


def test_ac_267_3_e4_changes_ledger_social_posts_delta_and_tier_filtering(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_e4", observed_until="2026-12-03")
    uid_adult = "PERS-a2673e4000000001"

    batch1 = tmp_path / "batch_e4_1"
    ev1 = _write_evidence(batch1, "e4 gen1 baseline")
    _write_json(batch1 / "operational_checkpoint.json", {"release_id": "gen-e4-1", "observed_until": "2026-12-04", "target_season": SEASON_2627})
    _write_json(batch1 / "domain_coverage.json", _domain_coverage_payload("2026-12-04T06:00:00Z"))
    _write_json(batch1 / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": [_person_entry(uid_adult, "合成社媒员", org_id=SZ_ORG)]})
    _write_jsonl(batch1 / "club_season_roster_ledger.jsonl", [_roster_entry(uid_adult, "合成社媒员", org_id=SZ_ORG, ev_sha=ev1)])
    _write_jsonl(
        batch1 / "social_posts.jsonl",
        [
            {
                "post_id": "POST-E4-BASE",
                "account_id": "SOC-CLUB-SZ",
                "account_type": "CLUB_OFFICIAL",
                "organization_id": SZ_ORG,
                "platform": "weibo",
                "content": "基线历史官微动态",
                "published_at": "2026-12-04T09:00:00Z",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            }
        ],
    )
    _write_manifest(batch1)
    out1 = tmp_path / "out_e4_1"
    refresh_instance_shards(batch1, out1, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    batch2 = tmp_path / "batch_e4_2"
    ev2 = _write_evidence(batch2, "e4 gen2 social posts")
    _write_json(batch2 / "operational_checkpoint.json", {"release_id": "gen-e4-2", "observed_until": "2026-12-05", "target_season": SEASON_2627})
    _write_json(batch2 / "domain_coverage.json", _domain_coverage_payload("2026-12-05T06:00:00Z"))
    _write_json(batch2 / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": [_person_entry(uid_adult, "合成社媒员", org_id=SZ_ORG)]})
    _write_jsonl(batch2 / "club_season_roster_ledger.jsonl", [_roster_entry(uid_adult, "合成社媒员", org_id=SZ_ORG, ev_sha=ev2)])
    _write_jsonl(
        batch2 / "social_posts.jsonl",
        [
            {
                "post_id": "POST-E4-BASE",
                "account_id": "SOC-CLUB-SZ",
                "account_type": "CLUB_OFFICIAL",
                "organization_id": SZ_ORG,
                "platform": "weibo",
                "content": "基线历史官微动态",
                "published_at": "2026-12-04T09:00:00Z",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "post_id": "POST-E4-NEW-CLUB",
                "account_id": "SOC-CLUB-SZ",
                "account_type": "CLUB_OFFICIAL",
                "organization_id": SZ_ORG,
                "platform": "weibo",
                "content": "深圳队今日完成赛前踩场合练。",
                "published_at": "2026-12-05T10:00:00Z",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "post_id": "POST-E4-NEW-PLAYER",
                "account_id": "SOC-E4-PLAYER",
                "person_uid": uid_adult,
                "platform": "weibo",
                "content": "状态恢复不错，明天主场见！",
                "published_at": "2026-12-05T11:00:00Z",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "post_id": "POST-E4-PRIVATE",
                "account_id": "SOC-E4-PRIV",
                "person_uid": uid_adult,
                "platform": "weibo",
                "content": "SYNTHETIC_INTERNAL_ONLY_POST",
                "published_at": "2026-12-05T12:00:00Z",
                "visibility": "internal_full",
                "rights": {"public_export_allowed": False},
            },
            {
                "post_id": "POST-E4-REVOKED",
                "account_id": "SOC-E4-REV",
                "person_uid": uid_adult,
                "platform": "weibo",
                "content": "SYNTHETIC_REVOKED_POST",
                "published_at": "2026-12-05T13:00:00Z",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
        ],
    )
    _write_jsonl(
        batch2 / "public_rights_revocations.jsonl",
        [
            {
                "schema": "cba-kb.public-rights-revocation.v1",
                "operation_id": "revoke-267-3-e4-01",
                "domain": "social_post",
                "record_id": "POST-E4-REVOKED",
                "organization_id": SZ_ORG,
                "channels": ["mcp_public", "public_site"],
                "operated_at": "2026-12-05T14:00:00Z",
                "source_url": f"{SOURCE_URL_BASE}/revocations/e4",
                "raw_sha256": ev2,
            }
        ],
    )
    _write_manifest(batch2)
    out2 = tmp_path / "out_e4_2"
    refresh_instance_shards(
        batch2, out2, history_dirs=[seed_dir], previous_output_dir=out1, reject_synthetic_stubs=False
    )

    ds1 = KnowledgeDataset.from_sharded_dir(out1 / "shards")
    gen_1 = ds1.call_tool("kb_status", {}, auth_context=PUBLIC_AUTH).get("generation_id")
    ds = KnowledgeDataset.from_sharded_dir(out2 / "shards")
    res = ds.call_tool("list_changes", {"since_generation_id": gen_1, "domain": "social_posts"}, auth_context=PUBLIC_AUTH)
    items = _all_change_items(res)
    post_ids = {str(it.get("post_id") or it.get("record_id") or "") for it in items}
    assert post_ids == {"POST-E4-NEW-CLUB", "POST-E4-NEW-PLAYER"}

    by_id = {str(it.get("post_id") or it.get("record_id") or ""): it for it in items}
    assert by_id["POST-E4-NEW-CLUB"]["epistemic_status"] == "SELF_STATEMENT"
    assert by_id["POST-E4-NEW-CLUB"]["evidence_grade"] == "C"
    assert by_id["POST-E4-NEW-CLUB"]["source_badge"] == "[C·俱乐部官方]"
    assert by_id["POST-E4-NEW-PLAYER"]["epistemic_status"] == "SELF_STATEMENT"
    assert by_id["POST-E4-NEW-PLAYER"]["evidence_grade"] == "D"
    assert by_id["POST-E4-NEW-PLAYER"]["source_badge"] == "[D·当事人自述]"


# ---------------------------------------------------------------------------
# AC-267-3-YOUTH: Youth matches (U19) & young players (<18) 100% zero restriction
# ---------------------------------------------------------------------------


def test_ac_267_3_youth_matches_and_young_players_zero_restriction(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_youth", observed_until="2026-12-03")
    uid_youth = "PERS-a2673y0000000001"

    batch = tmp_path / "batch_youth"
    ev = _write_evidence(batch, "U19 youth league official match & combine evidence")
    _write_json(batch / "operational_checkpoint.json", {"release_id": "gen-youth", "observed_until": "2026-12-05", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-05T06:00:00Z"))
    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [_person_entry(uid_youth, "合成新星十七", org_id=SZ_ORG, birth_date="2009-05-10")],
        },
    )
    _write_json(
        batch / "person_bio_profiles.json",
        {
            "profiles": [
                {"person_uid": uid_youth, "height_cm": 196, "weight_kg": 86, "birth_date": "2009-05-10"}
            ]
        },
    )
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", [_roster_entry(uid_youth, "合成新星十七", org_id=SZ_ORG, ev_sha=ev)])
    _write_jsonl(
        batch / "physical_combine_metrics.jsonl",
        [
            {
                "record_id": "comb-youth-267-3",
                "person_uid": uid_youth,
                "player_name": "合成新星十七",
                "season": SEASON_2627,
                "height_cm": 196,
                "wingspan_cm": 205,
                "standing_reach_cm": 261,
                "body_fat_pct": 8.1,
                "source_url": f"{SOURCE_URL_BASE}/combine/youth",
                "raw_sha256": ev,
            }
        ],
    )
    _write_jsonl(
        batch / "youth_national_tenures.jsonl",
        [
            {
                "schema": "cba-kb.youth-national-tenure.v1",
                "person_uid": uid_youth,
                "competition_or_program": "全国U19青年联赛",
                "season_or_year": "2026",
                "participation_stage": "FINAL_TOURNAMENT_ROSTER",
                "team_or_unit": "深圳青年队",
                "stats_summary": "场均24分7篮板",
                "evidence_refs": [
                    {
                        "source_title": "全国U19青年联赛官方名单",
                        "source_url": f"{SOURCE_URL_BASE}/u19-roster",
                        "raw_sha256": ev,
                        "captured_at": "2026-12-05T10:00:00Z",
                    }
                ],
            }
        ],
    )
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            _match_row(
                game_id="G-267-3-U19-01",
                game_date="2026-12-05",
                home_team="深圳青年队",
                away_team="广东青年队",
                status="FINAL",
                home_score=88,
                away_score=81,
                ev_sha=ev,
                match_type="全国U19青年联赛",
                competition="全国U19青年联赛",
            )
        ],
    )
    _write_jsonl(
        batch / "game_logs" / "season_2026_2027.jsonl",
        [
            _game_log_row(
                record_id="gl-youth-267-3",
                game_id="G-267-3-U19-01",
                game_date="2026-12-05",
                person_uid=uid_youth,
                player_name="合成新星十七",
                team_id=SZ_ORG,
                opponent_team_id=GD_ORG,
                ev_sha=ev,
                points=24,
                rebounds=7,
                assists=5,
                match_type="全国U19青年联赛",
                competition="全国U19青年联赛",
            )
        ],
    )
    _write_manifest(batch)

    out = tmp_path / "out_youth"
    refresh_instance_shards(
        batch, out, history_dirs=[seed_dir], reference_year=2026, reject_synthetic_stubs=False
    )

    person_html = (out / "public_site" / "persons" / f"{uid_youth.lower()}.html").read_text(encoding="utf-8")
    assert "合成新星十七" in person_html
    assert "205" not in person_html
    assert "24" in person_html

    ppv = json.loads((out / "published_projection_view.json").read_text(encoding="utf-8"))
    ppv_persons = ppv.get("persons") or []
    if isinstance(ppv_persons, dict):
        assert uid_youth in ppv_persons
    else:
        assert any(isinstance(p, dict) and p.get("person_uid") == uid_youth for p in ppv_persons)

    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    resolved = ds.call_tool("resolve_entity", {"query": "合成新星十七"}, auth_context=PUBLIC_AUTH)
    assert any(
        (m.get("entity_id") == uid_youth or m.get("person_uid") == uid_youth)
        for m in (resolved.get("matches") or [])
    )

    dossier = ds.call_tool("get_person_dossier", {"person_uid": uid_youth}, auth_context=PUBLIC_AUTH)
    assert dossier.get("person_uid") == uid_youth
    assert dossier.get("youth_national")

    gl_res = ds.call_tool("query_stats_and_games", {"mode": "game_logs", "person_uid": uid_youth}, auth_context=PUBLIC_AUTH)
    assert gl_res.get("count", 0) >= 1

    u19_matches = ds.call_tool(
        "query_stats_and_games",
        {"mode": "matches", "match_type": "全国U19青年联赛"},
        auth_context=PUBLIC_AUTH,
    )
    rows = u19_matches.get("matches") or []
    assert len(rows) == 1
    assert rows[0]["evidence_grade"] == "A"
    assert rows[0]["source_badge"]
    assert rows[0].get("key_players")
    assert uid_youth in json.dumps(rows[0]["key_players"], ensure_ascii=False)
    assert rows[0]["home_standing_brief"] is None
    assert rows[0]["away_standing_brief"] is None

    chg = ds.call_tool("list_changes", {"domain": "match_results"}, auth_context=PUBLIC_AUTH)
    u19_chg = [it for it in _all_change_items(chg) if it.get("game_id") == "G-267-3-U19-01"]
    assert len(u19_chg) == 1
    assert u19_chg[0]["evidence_grade"] == "A"


# ---------------------------------------------------------------------------
# AC-267-3-E5: deploy/oracle/ OnSuccess chain & anti-collision timer templates
# ---------------------------------------------------------------------------


def test_ac_267_3_e5_oracle_deploy_onsuccess_chain_and_timer_templates() -> None:
    oracle_dir = REPO_ROOT / "deploy" / "oracle"
    service_text = (oracle_dir / "cba-kb-engine-refresh.service").read_text(encoding="utf-8")
    assert "OnSuccess=cba-kb-research-agent.service" in service_text
    assert "approved/current" in service_text
    assert "seed_v260_history" in service_text
    assert "--production-floors" in service_text
    assert "/opt/cba-kb/instance/runtime/engine_current" in service_text

    timer_text = (oracle_dir / "cba-kb-engine-refresh.timer").read_text(encoding="utf-8")
    assert "00:10:00" in timer_text
    assert "03:35:00" in timer_text
    assert "09:05:00" in timer_text
    assert "Asia/Shanghai" in timer_text
