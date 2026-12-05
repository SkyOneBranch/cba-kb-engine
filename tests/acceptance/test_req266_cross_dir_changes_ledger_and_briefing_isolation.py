"""REQ-266 (v2.6.6 Pre-Phase-2 Iteration 3) Stage A frozen T1 acceptance tests (100% synthetic/desensitized).

Falsifies v2.6.5-1 (63c79db5ccf50c1272e22ae6deee94bcdaf96c83) across all 4 AC groups:
- AC-266-A1: Explicit previous_output_dir preserves cross-directory changes_ledger.json continuity
  (prior_generation_id != None, newly_occurred_changes + historical_backfills_and_corrections via list_changes,
  and zero REGISTRATION_CONFLICT).
- AC-266-A2: Sibling v2*_refresh_out auto-fallback discovers prior generation without mutating prior output dir
  and without triggering REGISTRATION_CONFLICT.
- AC-266-B1: Anti-self-ingestion guardrails: _should_skip_source_rel skips briefing / briefing_state / research_agent,
  and build_evidence_corpus_records + refresh_instance_shards exclude generated briefing markers.
- AC-266-C1: Package version bumped to 2.6.6 (cba_kb.__version__ and pyproject.toml).
"""
from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any, Dict, List

import cba_kb
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.evidence_search import build_evidence_corpus_records
from cba_kb.instance_refresh import _should_skip_source_rel, refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_tools import KnowledgeDataset

SZ_ORG = "ORG-CBA-SHENZHEN"
SEASON_1718 = "2017-2018"
SEASON_1819 = "2018-2019"
SEASON_1920 = "2019-2020"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

PUBLIC_AUTH = AuthContext("public", "test-req266", "test:public", True)
OWNER_AUTH = AuthContext("owner", "test-req266", "test:owner", True)
SOURCE_URL_BASE = "https://records.req266.test/official"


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


def _init_seed(root: Path, *, observed_until: str = "2026-12-02", release_id: str = "seed-266") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "observed_until": observed_until,
            "target_season": SEASON_2627,
            "schema_version": "2.6.6",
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


def _build_batch_a(batch: Path) -> str:
    ev_a = _write_evidence(batch, "req266 gen a baseline evidence")
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-a-266", "observed_until": "2026-12-02", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-02T08:00:00Z"))
    _write_jsonl(
        batch / "story_records.jsonl",
        [
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_2660000000000000000000a1",
                "title": "REQ-266 基线赛季故事",
                "occurred_season": SEASON_2627,
                "occurred_at": "2026-12-01",
                "occurred_date": "2026-12-01",
                "published_at": "2026-12-01",
                "ingested_at": "2026-12-02T08:00:00Z",
                "canonical_source": {
                    "source_id": "src-req266-a",
                    "title": "基线稿件",
                    "url": f"{SOURCE_URL_BASE}/gen-a",
                    "raw_sha256": ev_a,
                },
                "deduped_reprints": [],
                "participants": [
                    {
                        "person_uid": "PERS-SYN-266-A1",
                        "display_name": "合成球员甲",
                        "role": "SUBJECT_INTERVIEWEE",
                        "internal_verbatim_or_note": None,
                        "public_perspective_summary": "REQ-266 基线赛季故事",
                    }
                ],
                "organization_ids": [SZ_ORG],
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
            }
        ],
    )
    _write_manifest(batch)
    return ev_a


def _build_batch_b(batch: Path, ev_a: str) -> None:
    _write_evidence(batch, "req266 gen a baseline evidence")
    ev_new = _write_evidence(batch, "req266 newly occurred 2026-12-03 registration event")
    ev_old = _write_evidence(batch, "req266 historical 2018-05-10 interview backfill")
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-b-266", "observed_until": "2026-12-04", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_jsonl(
        batch / "story_records.jsonl",
        [
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_2660000000000000000000a1",
                "title": "REQ-266 基线赛季故事",
                "occurred_season": SEASON_2627,
                "occurred_at": "2026-12-01",
                "occurred_date": "2026-12-01",
                "published_at": "2026-12-01",
                "ingested_at": "2026-12-02T08:00:00Z",
                "canonical_source": {
                    "source_id": "src-req266-a",
                    "title": "基线稿件",
                    "url": f"{SOURCE_URL_BASE}/gen-a",
                    "raw_sha256": ev_a,
                },
                "deduped_reprints": [],
                "participants": [
                    {
                        "person_uid": "PERS-SYN-266-A1",
                        "display_name": "合成球员甲",
                        "role": "SUBJECT_INTERVIEWEE",
                        "internal_verbatim_or_note": None,
                        "public_perspective_summary": "REQ-266 基线赛季故事",
                    }
                ],
                "organization_ids": [SZ_ORG],
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_2660000000000000000000b1",
                "title": "2026-12-03 新发生注册公告",
                "occurred_season": SEASON_2627,
                "occurred_at": "2026-12-03",
                "occurred_date": "2026-12-03",
                "published_at": "2026-12-03",
                "ingested_at": "2026-12-04T08:00:00Z",
                "canonical_source": {
                    "source_id": "src-req266-b-new",
                    "title": "近期新注册公告",
                    "url": f"{SOURCE_URL_BASE}/gen-b-new",
                    "raw_sha256": ev_new,
                },
                "deduped_reprints": [],
                "participants": [
                    {
                        "person_uid": "PERS-SYN-266-A1",
                        "display_name": "合成球员甲",
                        "role": "SUBJECT_INTERVIEWEE",
                        "internal_verbatim_or_note": None,
                        "public_perspective_summary": "近期注册公告",
                    }
                ],
                "organization_ids": [SZ_ORG],
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
            },
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_2660000000000000000000b2",
                "title": "2018-05-10 历史专访补档",
                "occurred_season": SEASON_1718,
                "occurred_at": "2018-05-10",
                "occurred_date": "2018-05-10",
                "published_at": "2018-05-10",
                "ingested_at": "2026-12-04T08:00:00Z",
                "canonical_source": {
                    "source_id": "src-req266-b-old",
                    "title": "2018历史旧专访",
                    "url": f"{SOURCE_URL_BASE}/gen-b-old",
                    "raw_sha256": ev_old,
                },
                "deduped_reprints": [],
                "participants": [
                    {
                        "person_uid": "PERS-SYN-266-A1",
                        "display_name": "合成球员甲",
                        "role": "SUBJECT_INTERVIEWEE",
                        "internal_verbatim_or_note": None,
                        "public_perspective_summary": "2018历史专访",
                    }
                ],
                "organization_ids": [SZ_ORG],
                "visibility": "public_safe",
                "visibility_policy": {"public_export_allowed": True},
            },
        ],
    )
    _write_manifest(batch)


# ---------------------------------------------------------------------------
# AC-266-A1: Explicit previous_output_dir preserves changes_ledger continuity
# ---------------------------------------------------------------------------


def test_req266_explicit_previous_output_dir_preserves_changes_ledger_continuity(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_a1", observed_until="2026-12-02")
    batch_a = tmp_path / "batch_a1_a"
    ev_a = _build_batch_a(batch_a)

    out_v264 = tmp_path / "v264_refresh_out"
    refresh_instance_shards(batch_a, out_v264, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds_v264 = KnowledgeDataset.from_sharded_dir(out_v264 / "shards")
    gen_1 = ds_v264.call_tool("kb_status", {}, auth_context=PUBLIC_AUTH).get("generation_id")
    expected_gen_1 = f"gen-{hashlib.sha256((out_v264 / 'shards' / 'shard_manifest.json').read_bytes()).hexdigest()[:12]}"
    assert gen_1 == expected_gen_1

    batch_b = tmp_path / "batch_a1_b"
    _build_batch_b(batch_b, ev_a)

    out_v265 = tmp_path / "v265_refresh_out"
    receipt = refresh_instance_shards(
        batch_b,
        out_v265,
        history_dirs=[seed_dir],
        previous_output_dir=out_v264,
        reject_synthetic_stubs=False,
    )

    ledger = json.loads((out_v265 / "staging" / "changes_ledger.json").read_text(encoding="utf-8"))
    assert ledger.get("prior_generation_id") is not None
    assert ledger.get("prior_generation_id") == gen_1

    newly = ledger.get("newly_occurred_changes") or []
    backfills = ledger.get("historical_backfills_and_corrections") or []
    assert len(newly) > 0
    assert "story_2660000000000000000000b1" in json.dumps(newly, ensure_ascii=False)
    assert "story_2660000000000000000000b2" not in json.dumps(newly, ensure_ascii=False)
    assert "story_2660000000000000000000b2" in json.dumps(backfills, ensure_ascii=False)

    ds_v265 = KnowledgeDataset.from_sharded_dir(out_v265 / "shards")
    changes = ds_v265.call_tool("list_changes", {"since_generation_id": gen_1}, auth_context=PUBLIC_AUTH)
    mcp_newly = changes.get("newly_occurred_changes") or []
    assert len(mcp_newly) > 0
    assert "story_2660000000000000000000b1" in json.dumps(mcp_newly, ensure_ascii=False)
    assert changes.get("prior_generation_id") == gen_1 or changes.get("since_generation_id") == gen_1

    assert receipt.get("changes_ledger_prior_generation_id") == gen_1
    quarantined = receipt.get("input_rows_quarantined") or {}
    assert int(quarantined.get("REGISTRATION_CONFLICT") or 0) == 0


# ---------------------------------------------------------------------------
# AC-266-A2: Sibling v2*_refresh_out auto-fallback without mutating prior dir
# ---------------------------------------------------------------------------


def test_req266_sibling_auto_fallback_discovers_prior_refresh_out_without_mutating_it(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_a2", observed_until="2026-12-02")
    runtime_dir = tmp_path / "runtime"
    batch_a = tmp_path / "batch_a2_a"
    ev_a = _build_batch_a(batch_a)

    out_v265 = runtime_dir / "v265_refresh_out"
    refresh_instance_shards(batch_a, out_v265, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds_v265 = KnowledgeDataset.from_sharded_dir(out_v265 / "shards")
    gen_2 = ds_v265.call_tool("kb_status", {}, auth_context=PUBLIC_AUTH).get("generation_id")
    assert gen_2

    pre_snapshot = {
        p.relative_to(out_v265).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(out_v265.rglob("*"))
        if p.is_file()
    }
    assert pre_snapshot

    batch_b = tmp_path / "batch_a2_b"
    _build_batch_b(batch_b, ev_a)

    out_v266 = runtime_dir / "v266_refresh_out"
    receipt = refresh_instance_shards(
        batch_b,
        out_v266,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
    )

    ledger = json.loads((out_v266 / "staging" / "changes_ledger.json").read_text(encoding="utf-8"))
    assert ledger.get("prior_generation_id") == gen_2
    assert len(ledger.get("newly_occurred_changes") or []) > 0

    post_snapshot = {
        p.relative_to(out_v265).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(out_v265.rglob("*"))
        if p.is_file()
    }
    assert post_snapshot == pre_snapshot

    quarantined = receipt.get("input_rows_quarantined") or {}
    assert int(quarantined.get("REGISTRATION_CONFLICT") or 0) == 0


# ---------------------------------------------------------------------------
# AC-266-B1: Anti-self-ingestion guardrails
# ---------------------------------------------------------------------------


def test_req266_anti_self_ingestion_skips_briefing_dirs_and_generated_briefing_records(tmp_path: Path) -> None:
    assert _should_skip_source_rel("briefing/2026-12-04/daily.md") is True
    assert _should_skip_source_rel("briefing_state/state.json") is True
    assert _should_skip_source_rel("research_agent/out.json") is True
    assert _should_skip_source_rel("clubs/ORG-CBA-SHENZHEN/club_pack.json") is False

    ev_normal = hashlib.sha256(b"normal verified news evidence").hexdigest()
    ev_flag = hashlib.sha256(b"BRIEFING_SELF_INGEST_FLAG_MARKER").hexdigest()
    ev_kind = hashlib.sha256(b"BRIEFING_SOURCE_KIND_MARKER").hexdigest()

    stories = [
        {
            "schema": "cba-kb.story-record.v1",
            "story_id": "story_2660000000000000000000c1",
            "title": "正常外部新闻稿件",
            "occurred_season": SEASON_2627,
            "occurred_at": "2026-12-03",
            "occurred_date": "2026-12-03",
            "published_at": "2026-12-03",
            "ingested_at": "2026-12-04T08:00:00Z",
            "canonical_source": {
                "source_id": "src-normal",
                "title": "正常外部新闻稿件",
                "url": f"{SOURCE_URL_BASE}/normal",
                "raw_sha256": ev_normal,
            },
            "deduped_reprints": [],
            "participants": [
                {
                    "person_uid": "PERS-SYN-266-A1",
                    "display_name": "合成球员甲",
                    "role": "SUBJECT_INTERVIEWEE",
                    "internal_verbatim_or_note": None,
                    "public_perspective_summary": "合成新闻摘要",
                }
            ],
            "organization_ids": [SZ_ORG],
            "visibility": "public_safe",
            "visibility_policy": {"public_export_allowed": True},
        },
        {
            "schema": "cba-kb.story-record.v1",
            "story_id": "story_2660000000000000000000f1",
            "title": "BRIEFING_SELF_INGEST_FLAG_MARKER",
            "cba_kb_generated_briefing": True,
            "occurred_season": SEASON_2627,
            "occurred_at": "2026-12-03",
            "occurred_date": "2026-12-03",
            "published_at": "2026-12-03",
            "ingested_at": "2026-12-04T08:00:00Z",
            "canonical_source": {
                "source_id": "src-flag-briefing",
                "title": "BRIEFING_SELF_INGEST_FLAG_MARKER",
                "url": f"{SOURCE_URL_BASE}/flag-briefing",
                "raw_sha256": ev_flag,
            },
            "deduped_reprints": [],
            "participants": [
                {
                    "person_uid": "PERS-SYN-266-A1",
                    "display_name": "合成球员甲",
                    "role": "SUBJECT_INTERVIEWEE",
                    "internal_verbatim_or_note": None,
                    "public_perspective_summary": "合成新闻摘要",
                }
            ],
            "organization_ids": [SZ_ORG],
            "visibility": "public_safe",
            "visibility_policy": {"public_export_allowed": True},
        },
        {
            "schema": "cba-kb.story-record.v1",
            "story_id": "story_2660000000000000000000e1",
            "title": "BRIEFING_SOURCE_KIND_MARKER",
            "source_kind": "generated_briefing",
            "occurred_season": SEASON_2627,
            "occurred_at": "2026-12-03",
            "occurred_date": "2026-12-03",
            "published_at": "2026-12-03",
            "ingested_at": "2026-12-04T08:00:00Z",
            "canonical_source": {
                "source_id": "src-kind-briefing",
                "source_kind": "generated_briefing",
                "title": "BRIEFING_SOURCE_KIND_MARKER",
                "url": f"{SOURCE_URL_BASE}/kind-briefing",
                "raw_sha256": ev_kind,
            },
            "deduped_reprints": [],
            "participants": [
                {
                    "person_uid": "PERS-SYN-266-A1",
                    "display_name": "合成球员甲",
                    "role": "SUBJECT_INTERVIEWEE",
                    "internal_verbatim_or_note": None,
                    "public_perspective_summary": "合成新闻摘要",
                }
            ],
            "organization_ids": [SZ_ORG],
            "visibility": "public_safe",
            "visibility_policy": {"public_export_allowed": True},
        },
    ]

    corpus = build_evidence_corpus_records(
        stories=stories,
        verified_shas=[ev_normal, ev_flag, ev_kind],
    )
    corpus_blob = json.dumps(corpus, ensure_ascii=False)
    assert "story_2660000000000000000000c1" in corpus_blob
    assert "BRIEFING_SELF_INGEST_FLAG_MARKER" not in corpus_blob
    assert "BRIEFING_SOURCE_KIND_MARKER" not in corpus_blob

    # End-to-end refresh check: briefing/ dir + flagged story records must not enter staging or shards
    seed_dir = _init_seed(tmp_path / "seed_b1", observed_until="2026-12-02")
    batch = tmp_path / "batch_b1"
    ev_n_written = _write_evidence(batch, "normal verified news evidence")
    ev_f_written = _write_evidence(batch, "BRIEFING_SELF_INGEST_FLAG_MARKER")
    ev_k_written = _write_evidence(batch, "BRIEFING_SOURCE_KIND_MARKER")
    assert ev_n_written == ev_normal
    assert ev_f_written == ev_flag
    assert ev_k_written == ev_kind

    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-b1-266", "observed_until": "2026-12-04", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-04T08:00:00Z"))
    _write_jsonl(batch / "story_records.jsonl", stories)
    _write_json(
        batch / "briefing" / "fake_news.json",
        {"title": "BRIEFING_DIR_LEAK_MARKER", "cba_kb_generated_briefing": True},
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_b1"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    staging_corpus_text = (out_dir / "staging" / "evidence_corpus.jsonl").read_text(encoding="utf-8")
    assert "story_2660000000000000000000c1" in staging_corpus_text
    for marker in ("BRIEFING_SELF_INGEST_FLAG_MARKER", "BRIEFING_SOURCE_KIND_MARKER", "BRIEFING_DIR_LEAK_MARKER"):
        assert marker not in staging_corpus_text

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    for marker in ("BRIEFING_SELF_INGEST_FLAG_MARKER", "BRIEFING_SOURCE_KIND_MARKER", "BRIEFING_DIR_LEAK_MARKER"):
        res = ds.call_tool("search_evidence", {"query": marker}, auth_context=OWNER_AUTH)
        assert int(res.get("total_matches") or 0) == 0
        assert marker not in json.dumps(res.get("results") or [], ensure_ascii=False)


# ---------------------------------------------------------------------------
# AC-266-C1: Version bumped to 2.6.6
# ---------------------------------------------------------------------------


def test_req266_version_is_2_6_6() -> None:
    assert tuple(int(x) for x in cba_kb.__version__.split(".")[:3]) >= (2, 6, 6)
    pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    assert tuple(int(x) for x in pyproject_data["project"]["version"].split(".")[:3]) >= (2, 6, 6)
