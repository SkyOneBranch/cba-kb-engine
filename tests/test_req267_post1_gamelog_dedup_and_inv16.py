"""Regression tests for v2.6.7.post1 hotfix: cross-gen game_logs dedup & INV-16 season/floor."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from cba_kb.refresh_inputs import deduplicate_stats
from cba_kb.semantic_invariants import run_semantic_invariants


def test_deduplicate_stats_merges_cross_gen_season_and_prefers_complete_row() -> None:
    prior_sparse = {
        "record_id": "gl-old-sparse",
        "person_uid": "PERS-5f5bd8c5b2eeada1",
        "competition": "CBA",
        "season": "2026",
        "game_id": "100111006",
        "team_id": "ORG-CBA-SHANGHAI",
        "semantic_grain": "player_game",
        "metrics": {"points": 12, "minutes_played": None},
    }
    incoming_complete = {
        "record_id": "gl-new-complete",
        "person_uid": "PERS-5f5bd8c5b2eeada1",
        "competition": "CBA",
        "season": "2026-2027",
        "game_id": "100111006",
        "team_id": "22120",
        "semantic_grain": "player_game",
        "metrics": {
            "points": 24,
            "rebounds": 5,
            "assists": 4,
            "minutes_played": 33,
        },
    }

    merged_forward = deduplicate_stats([prior_sparse, incoming_complete], games=True)
    assert len(merged_forward) == 1
    assert merged_forward[0]["record_id"] == "gl-new-complete"
    assert merged_forward[0]["metrics"]["minutes_played"] == 33

    # Even if the complete row appears first at equal captured_at, completeness still wins.
    merged_reverse = deduplicate_stats([incoming_complete, prior_sparse], games=True)
    assert len(merged_reverse) == 1
    assert merged_reverse[0]["record_id"] == "gl-new-complete"

    # A strictly newer captured_at always wins.
    newer_sparse = {**prior_sparse, "provenance": {"captured_at": "2026-12-05T10:00:00Z"}}
    older_complete = {**incoming_complete, "provenance": {"captured_at": "2026-12-04T10:00:00Z"}}
    merged_ts = deduplicate_stats([older_complete, newer_sparse], games=True)
    assert len(merged_ts) == 1
    assert merged_ts[0]["record_id"] == "gl-old-sparse"


def _make_stub_dataset(num_gl_players: int, *, target_season: str = "") -> SimpleNamespace:
    matches: List[Dict[str, Any]] = [
        {
            "game_id": f"G-{i:03d}",
            "season": "2026-2027",
            "status": "FINAL",
            "home_org_id": "ORG-CBA-SHANGHAI",
            "away_org_id": "ORG-CBA-GUANGDONG",
            "home_score": 100,
            "away_score": 95,
        }
        for i in range(20)
    ]
    game_logs: List[Dict[str, Any]] = [
        {
            "record_id": f"gl-{i:03d}",
            "person_uid": f"PERS-SYN-{i:04d}",
            "game_id": "G-000",
            "game_date": "2026-12-01",
            "season": "2026-2027",
            "metrics": {"points": 10},
        }
        for i in range(num_gl_players)
    ]
    return SimpleNamespace(
        operational_checkpoint={"target_season": target_season},
        persons=[],
        organizations=[],
        match_results=matches,
        game_logs=game_logs,
        season_stats=[],
        _raw_season_stats=[],
        career_stats=[],
        master_rows=[],
        foreign_rows=[],
        roster_ledger=[],
        official_events=[],
        physical_combine_metrics=[],
        person_relationships=[],
        withheld_anomalies=[],
        bio_profiles={},
        club_honors={},
        coach_discrepancies=[],
        overseas_tenures=[],
        evidence_records=[],
        social_accounts=[],
        social_posts=[],
    )


def test_inv16_resolves_active_season_fallback_and_enforces_120_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "shards").mkdir()
    (tmp_path / "published_projection_view.json").write_text(
        json.dumps({"persons": []}), encoding="utf-8"
    )
    (tmp_path / "public_site").mkdir()

    # 10 players < 120 with 20 FINAL matches -> INV-16 must fail even when target_season is empty
    ds_low = _make_stub_dataset(10, target_season="")
    monkeypatch.setattr("cba_kb.mcp_tools.KnowledgeDataset.from_sharded_dir", lambda *a, **kw: ds_low)
    rep_low = run_semantic_invariants(tmp_path, fail_closed=False)
    cm_low = rep_low["counter_metrics"]
    assert cm_low["match_results_final_count"] == 20
    assert cm_low["active_season_players_with_game_logs"] == 10
    assert rep_low["invariants"]["INV-16"]["violations"] >= 1
    assert any("adaptive_game_logs_floor_failed" in s for s in rep_low["invariants"]["INV-16"]["samples"])

    # 120 players >= 120 with 20 FINAL matches -> INV-16 floor passes,
    # and a prior-season (2024-2025) game_log does NOT trigger missing_html_gamelog_drawer.
    ds_ok = _make_stub_dataset(120, target_season="")
    ds_ok.game_logs.append(
        {
            "record_id": "gl-prior-season",
            "person_uid": "PERS-PRIOR-0001",
            "game_id": "G-OLD-001",
            "game_date": "2025-01-22",
            "season": "2024-2025",
            "metrics": {"points": 8},
        }
    )
    (tmp_path / "public_site" / "persons").mkdir(parents=True, exist_ok=True)
    (tmp_path / "public_site" / "persons" / "pers-prior-0001.html").write_text(
        '<html><script type="application/ld+json">{"identifier":"PERS-PRIOR-0001"}</script></html>',
        encoding="utf-8",
    )
    monkeypatch.setattr("cba_kb.mcp_tools.KnowledgeDataset.from_sharded_dir", lambda *a, **kw: ds_ok)
    rep_ok = run_semantic_invariants(tmp_path, fail_closed=False)
    cm_ok = rep_ok["counter_metrics"]
    assert cm_ok["active_season_players_with_game_logs"] == 120
    assert rep_ok["invariants"]["INV-16"]["violations"] == 0
