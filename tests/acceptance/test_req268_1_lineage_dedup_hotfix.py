"""REQ-268.post1 (v2.6.8.post1) Stage A frozen acceptance test.

100% synthetic/desensitized fixtures. Falsifies v2.6.8 (3ed73e403de836c097f7507e807bc582e045275c)
when story_candidates.jsonl and negative_receipts.jsonl share candidate_id / receipt_id
across [*history, source] or contain duplicate rows within a snapshot.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List

from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.instance_refresh import refresh_instance_shards

SEASON_2627 = "2026-2027"


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _write_manifest(batch: Path) -> None:
    files_sha = {
        p.relative_to(batch).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(batch.rglob("*"))
        if p.is_file() and p.name != "manifest.json"
    }
    _write_json(batch / "manifest.json", {"contract_version": "0.2.0", "batch_id": batch.name, "files_sha256": files_sha})


def _domain_coverage(ts: str) -> Dict[str, Any]:
    return {
        "schema": "cba-kb.domain-coverage.v1",
        "freshness": {
            "last_attempt_at": ts,
            "last_success_at": ts,
            "stale": False,
            "sources": {
                k: {"status": "SUCCEEDED", "stale": False, "last_attempt_at": ts, "last_success_at": ts}
                for k in ("domestic", "coaches", "notices", "national_games", "fiba_reports")
            },
        },
    }


def _orgs() -> List[Dict[str, Any]]:
    return [
        {
            "organization_id": spec.organization_id,
            "canonical_name": spec.canonical_name,
            "short_name": spec.short_name,
            "aliases": [spec.canonical_name, spec.short_name],
            "status": spec.status,
            "seasons": [SEASON_2627],
        }
        for spec in _CLUB_SPECS
    ]


def test_req268_1_story_candidates_and_negative_receipts_lineage_dedup(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    batch = tmp_path / "batch"
    out = tmp_path / "out"

    _write_json(seed / "operational_checkpoint.json", {"release_id": "seed-268-1", "observed_until": "2026-12-05", "target_season": SEASON_2627})
    _write_json(seed / "organization_profiles.json", {"organizations": _orgs()})
    _write_json(seed / "person_registry.json", {"persons": []})
    _write_json(seed / "person_bio_profiles.json", {"profiles": []})
    _write_json(seed / "club_season_roster_ledger.json", {"records": []})
    _write_json(seed / "registration_time_slices.json", {"records": []})
    _write_json(seed / "staff_snapshots.json", {"records": []})
    _write_json(seed / "story_records.json", {"records": []})
    _write_json(seed / "social_profiles.json", {"profiles": []})
    _write_json(seed / "social_posts.json", {"records": []})
    _write_json(seed / "career_stats.json", {"season_stats": [], "game_logs": []})
    _write_json(seed / "overseas_tenures.json", {"records": []})
    _write_json(seed / "domain_coverage.json", _domain_coverage("2026-12-05T06:00:00Z"))
    _write_jsonl(seed / "story_candidates.jsonl", [{"candidate_id": "CAND-DUP-01", "headline": "合成候选"}])
    _write_jsonl(seed / "negative_receipts.jsonl", [{"receipt_id": "NEG-DUP-01", "expires_at": "2026-12-01"}])

    _write_json(batch / "operational_checkpoint.json", {"release_id": "batch-268-1", "observed_until": "2026-12-07", "target_season": SEASON_2627})
    _write_json(batch / "domain_coverage.json", _domain_coverage("2026-12-07T06:00:00Z"))
    _write_json(batch / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": []})
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", [])
    _write_jsonl(batch / "story_candidates.jsonl", [{"candidate_id": "CAND-DUP-01", "headline": "合成候选更新"}])
    _write_jsonl(
        batch / "negative_receipts.jsonl",
        [
            {"receipt_id": "NEG-DUP-01", "expires_at": "2026-12-10"},
            {"expires_at": "2026-12-10"},
        ],
    )
    _write_manifest(batch)

    refresh_instance_shards(batch, out, history_dirs=[seed], reject_synthetic_stubs=False)

    ledger = json.loads((out / "lineage_accounting_ledger.json").read_text(encoding="utf-8"))
    assert ledger["summary"]["unaccounted_inputs"] == 0
    assert ledger["summary"]["orphan_outputs"] == 0
    cand_entries = [x for x in ledger["input_entries"] if x["domain"] == "story_candidates"]
    neg_entries = [x for x in ledger["input_entries"] if x["domain"] == "negative_receipts"]
    assert [x["input_id"] for x in cand_entries] == ["CAND-DUP-01"]
    assert len([x for x in neg_entries if x["input_id"] == "NEG-DUP-01"]) == 1
    assert len(neg_entries) == 2
