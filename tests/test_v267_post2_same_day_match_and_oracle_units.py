from __future__ import annotations

import json
from pathlib import Path

from cba_kb.evidence_search import build_changes_ledger


def _write_prev_snapshot(prev_dir: Path, observed_until: str, matches: list[dict]) -> None:
    (prev_dir / "staging").mkdir(parents=True, exist_ok=True)
    (prev_dir / "shards").mkdir(parents=True, exist_ok=True)
    (prev_dir / "shards" / "shard_manifest.json").write_text(
        json.dumps({"schema": "cba-kb.sharded-bundle.v1"}), encoding="utf-8"
    )
    (prev_dir / "staging" / "operational_checkpoint.json").write_text(
        json.dumps({"observed_until": observed_until}), encoding="utf-8"
    )
    lines = "\n".join(json.dumps(m, ensure_ascii=False) for m in matches)
    (prev_dir / "staging" / "match_results.jsonl").write_text(lines + "\n", encoding="utf-8")


def test_same_day_and_next_day_game_result_classified_as_newly_occurred(tmp_path: Path) -> None:
    prev_dir = tmp_path / "prev"
    _write_prev_snapshot(
        prev_dir,
        "2026-12-04",
        [
            {
                "game_id": "G-TODAY",
                "status": "SCHEDULED",
                "game_date": "2026-12-04",
                "home_org_id": "ORG-CBA-GUANGDONG",
                "away_org_id": "ORG-CBA-SHENZHEN",
            }
        ],
    )
    current_matches = [
        {
            "game_id": "G-TODAY",
            "status": "FINAL",
            "game_date": "2026-12-04",
            "home_org_id": "ORG-CBA-GUANGDONG",
            "away_org_id": "ORG-CBA-SHENZHEN",
            "home_score": 82,
            "away_score": 78,
            "captured_at": "2026-12-04T22:10:00Z",
        },
        {
            "game_id": "G-HIST",
            "status": "FINAL",
            "game_date": "2026-11-20",
            "home_org_id": "ORG-CBA-LIAONING",
            "away_org_id": "ORG-CBA-ZHEJIANG",
            "home_score": 95,
            "away_score": 90,
            "captured_at": "2026-12-04T22:10:00Z",
        },
    ]

    for cur_obs in ("2026-12-05", "2026-12-04"):
        ledger = build_changes_ledger(
            previous_dir=prev_dir,
            current_stories=(),
            current_master_rows=(),
            current_foreign_rows=(),
            current_official_events=(),
            current_observed_until=cur_obs,
            current_public_rights_generation=None,
            current_match_results=current_matches,
        )
        newly_gids = {row["game_id"] for row in ledger["newly_occurred_changes"]}
        bf_gids = {row["game_id"] for row in ledger["historical_backfills_and_corrections"]}
        assert "G-TODAY" in newly_gids
        assert "G-HIST" in bf_gids
        assert "G-TODAY" not in bf_gids


def test_oracle_refresh_systemd_units_aligned() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    svc = (repo_root / "deploy" / "oracle" / "cba-kb-engine-refresh.service").read_text(
        encoding="utf-8"
    )
    tmr = (repo_root / "deploy" / "oracle" / "cba-kb-engine-refresh.timer").read_text(
        encoding="utf-8"
    )
    assert "/opt/cba-kb/instance/runtime/approved" in svc
    assert "--production-floors" in svc
    assert "OnCalendar=*-*-* 23:45:00 Asia/Shanghai" in tmr
