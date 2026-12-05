"""REQ-267.post2 (v2.6.7-2) regression tests for same-day & SCHEDULED->FINAL match temporal classification."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from cba_kb.evidence_search import _classify_change_temporal, build_changes_ledger


def _write_prev_dir(
    prev_dir: Path,
    *,
    observed_until: str,
    match_results: List[Dict[str, Any]],
) -> None:
    (prev_dir / "staging").mkdir(parents=True, exist_ok=True)
    (prev_dir / "shards").mkdir(parents=True, exist_ok=True)
    (prev_dir / "shards" / "shard_manifest.json").write_text(
        json.dumps(
            {
                "observed_until": observed_until,
                "public_rights_generation": "prg-1",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (prev_dir / "staging" / "operational_checkpoint.json").write_text(
        json.dumps(
            {
                "observed_until": observed_until,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (prev_dir / "staging" / "match_results.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in match_results),
        encoding="utf-8",
    )


def _match(
    gid: str,
    *,
    game_date: str,
    status: str,
    home_score: int | None = None,
    away_score: int | None = None,
) -> Dict[str, Any]:
    return {
        "game_id": gid,
        "season": "2026-2027",
        "game_date": game_date,
        "status": status,
        "home_org_id": "ORG-CBA-SHENZHEN",
        "away_org_id": "ORG-CBA-GUANGDONG",
        "home_score": home_score,
        "away_score": away_score,
    }


def test_scenario_a_same_day_morning_to_evening_finals_are_newly_occurred(tmp_path: Path) -> None:
    prev_dir = tmp_path / "prev_a"
    _write_prev_dir(
        prev_dir,
        observed_until="2026-12-05T00:30:00Z",
        match_results=[
            _match("G-01", game_date="2026-12-05", status="SCHEDULED"),
        ],
    )
    ledger = build_changes_ledger(
        previous_dir=prev_dir,
        current_stories=(),
        current_master_rows=(),
        current_foreign_rows=(),
        current_official_events=(),
        current_observed_until="2026-12-05T15:35:00Z",
        current_public_rights_generation="prg-1",
        current_match_results=[
            _match("G-01", game_date="2026-12-05", status="FINAL", home_score=104, away_score=98),
            _match("G-02", game_date="2026-12-05", status="FINAL", home_score=99, away_score=91),
        ],
    )
    new_gids = {c.get("game_id") for c in ledger["newly_occurred_changes"]}
    bf_gids = {c.get("game_id") for c in ledger["historical_backfills_and_corrections"]}
    assert {"G-01", "G-02"}.issubset(new_gids)
    assert not ({"G-01", "G-02"} & bf_gids)
    for item in ledger["newly_occurred_changes"]:
        if item.get("game_id") in {"G-01", "G-02"}:
            assert item["change_type"] == "GAME_RESULT"
            assert item["change_kind"] == "NEWLY_OCCURRED"


def test_scenario_b_cross_utc_cst_midnight_scheduled_to_final_is_newly_occurred(
    tmp_path: Path,
) -> None:
    prev_dir = tmp_path / "prev_b"
    _write_prev_dir(
        prev_dir,
        observed_until="2026-12-05T19:15:00Z",  # 2026-12-06 03:15 CST
        match_results=[
            _match("G-03", game_date="2026-12-05", status="SCHEDULED"),
        ],
    )
    ledger = build_changes_ledger(
        previous_dir=prev_dir,
        current_stories=(),
        current_master_rows=(),
        current_foreign_rows=(),
        current_official_events=(),
        current_observed_until="2026-12-06T00:10:00Z",  # 2026-12-06 08:10 CST
        current_public_rights_generation="prg-1",
        current_match_results=[
            _match("G-03", game_date="2026-12-05", status="FINAL", home_score=110, away_score=102),
        ],
    )
    new_gids = {c.get("game_id") for c in ledger["newly_occurred_changes"]}
    bf_gids = {c.get("game_id") for c in ledger["historical_backfills_and_corrections"]}
    assert "G-03" in new_gids
    assert "G-03" not in bf_gids


def test_scenario_c_true_historical_backfill_stays_historical_backfill(tmp_path: Path) -> None:
    prev_dir = tmp_path / "prev_c"
    _write_prev_dir(
        prev_dir,
        observed_until="2026-12-05T00:30:00Z",
        match_results=[],
    )
    ledger = build_changes_ledger(
        previous_dir=prev_dir,
        current_stories=(),
        current_master_rows=(),
        current_foreign_rows=(),
        current_official_events=(),
        current_observed_until="2026-12-05T15:35:00Z",
        current_public_rights_generation="prg-1",
        current_match_results=[
            _match("G-OLD-OCT", game_date="2026-10-20", status="FINAL", home_score=88, away_score=80),
            _match("G-OLD-2024", game_date="2024-03-15", status="FINAL", home_score=95, away_score=90),
        ],
    )
    new_gids = {c.get("game_id") for c in ledger["newly_occurred_changes"]}
    bf_gids = {c.get("game_id") for c in ledger["historical_backfills_and_corrections"]}
    assert not ({"G-OLD-OCT", "G-OLD-2024"} & new_gids)
    assert {"G-OLD-OCT", "G-OLD-2024"}.issubset(bf_gids)


def test_scenario_d_correction_and_other_domain_temporal_preserved(tmp_path: Path) -> None:
    prev_dir = tmp_path / "prev_d"
    _write_prev_dir(
        prev_dir,
        observed_until="2026-12-05T00:30:00Z",
        match_results=[
            _match("G-CORR", game_date="2026-12-05", status="FINAL", home_score=100, away_score=90),
        ],
    )
    ledger = build_changes_ledger(
        previous_dir=prev_dir,
        current_stories=(),
        current_master_rows=(),
        current_foreign_rows=(),
        current_official_events=(),
        current_observed_until="2026-12-05T15:35:00Z",
        current_public_rights_generation="prg-1",
        current_match_results=[
            _match("G-CORR", game_date="2026-12-05", status="FINAL", home_score=101, away_score=90),
        ],
    )
    bf = ledger["historical_backfills_and_corrections"]
    assert len(bf) == 1
    assert bf[0]["game_id"] == "G-CORR"
    assert bf[0]["change_type"] == "CORRECTION"
    assert bf[0]["change_kind"] == "HISTORICAL_BACKFILL"
    assert ledger["newly_occurred_changes"] == []

    # Other domains still use _classify_change_temporal unchanged
    assert (
        _classify_change_temporal(
            occurred_raw="2026-12-05",
            ingested_raw="2026-12-05T15:35:00Z",
            prev_observed_until="2026-12-05T00:30:00Z",
            cur_observed_until="2026-12-05T15:35:00Z",
        )
        == "HISTORICAL_BACKFILL"
    )
