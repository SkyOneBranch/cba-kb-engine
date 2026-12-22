"""Stage A-R3 acceptance regression tests for Q1+Q2 Audit R3 findings F1 and F4 (REQ-292 / v2.9.2)."""
from __future__ import annotations

import json
from pathlib import Path

from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.refresh_stages.materialized_views import (
    MATERIALIZED_VIEWS_FILENAME,
    MATERIALIZED_VIEWS_IMPL_VERSION,
    MATERIALIZED_VIEWS_SCHEMA,
    classify_refresh_kind,
)
from tests.acceptance.test_req264_decoupled_refresh_and_mapping_fixes import (
    _write_c_batch,
)


def test_r3_f1_noop_short_circuit_writes_materialized_views_reused_to_checkpoint(tmp_path: Path) -> None:
    """F1: Same-version no-op short-circuit must persist materialized_views_reused=True
    at the top level of return dict, refresh_receipt.json, and staging/operational_checkpoint.json,
    with identical stage_timings_ms across all three surfaces."""
    out = tmp_path / "out"
    timestamps = [
        "2026-12-03T06:00:00Z",
        "2026-12-04T06:00:00Z",
        "2026-12-05T06:00:00Z",
    ]
    for idx, ts in enumerate(timestamps, start=1):
        batch = tmp_path / f"batch_{idx}"
        _write_c_batch(batch, ts=ts, ev_reg_text="r3-f1-reg", ev_stat_text="r3-f1-stat")
        ret = refresh_instance_shards(batch, out, build_single_bundle=False)
        disk_receipt = json.loads((out / "refresh_receipt.json").read_text(encoding="utf-8"))
        disk_cp = json.loads((out / "staging" / "operational_checkpoint.json").read_text(encoding="utf-8"))

        if idx >= 2:
            assert ret.get("noop_business_short_circuit") is True
            assert ret.get("materialized_views_reused") is True
            assert disk_receipt.get("materialized_views_reused") is True
            assert disk_cp.get("materialized_views_reused") is True, (
                f"batch {idx}: operational_checkpoint.json missing top-level materialized_views_reused=True"
            )
            assert ret.get("stage_timings_ms") == disk_receipt.get("stage_timings_ms") == disk_cp.get("stage_timings_ms")
            total_ms = int(disk_receipt["stage_timings_ms"]["total_ms"])
            assert disk_receipt.get("refresh_kind") == "incremental_same_version"
            assert disk_receipt.get("incremental_slo_met") is (total_ms <= 240_000)


def test_r3_f4_classify_refresh_kind_rejects_whitespace_padded_versions(tmp_path: Path) -> None:
    """F4: classify_refresh_kind must enforce exact non-empty string equality with zero
    leading/trailing whitespace tolerance on engine_version, materialized_views_impl_version,
    and materialized_analytics.json schema/impl_version, while preserving 240s boundary."""
    prev = tmp_path / "prev"
    staging = prev / "staging"
    staging.mkdir(parents=True)

    def _write_prev(
        *,
        rec_ev: object = "2.9.2",
        rec_mv: object = MATERIALIZED_VIEWS_IMPL_VERSION,
        mv_schema: object = MATERIALIZED_VIEWS_SCHEMA,
        mv_impl: object = MATERIALIZED_VIEWS_IMPL_VERSION,
    ) -> None:
        (staging / MATERIALIZED_VIEWS_FILENAME).write_text(
            json.dumps({"schema": mv_schema, "impl_version": mv_impl}),
            encoding="utf-8",
        )
        (prev / "refresh_receipt.json").write_text(
            json.dumps({"engine_version": rec_ev, "materialized_views_impl_version": rec_mv}),
            encoding="utf-8",
        )

    # Whitespace-padded engine_version -> fail closed to cold_or_cross_version / None
    _write_prev(rec_ev=" 2.9.2 ")
    res_ev = classify_refresh_kind(prev, current_engine_version="2.9.2", total_ms=5000)
    assert res_ev["refresh_kind"] == "cold_or_cross_version"
    assert res_ev["incremental_slo_met"] is None

    # Whitespace-padded materialized_views_impl_version -> fail closed
    _write_prev(rec_mv=f"{MATERIALIZED_VIEWS_IMPL_VERSION} ")
    res_mv = classify_refresh_kind(prev, current_engine_version="2.9.2", total_ms=5000)
    assert res_mv["refresh_kind"] == "cold_or_cross_version"
    assert res_mv["incremental_slo_met"] is None

    # Whitespace-padded MV artifact schema / impl_version -> fail closed
    _write_prev(mv_schema=f" {MATERIALIZED_VIEWS_SCHEMA}")
    res_ms = classify_refresh_kind(prev, current_engine_version="2.9.2", total_ms=5000)
    assert res_ms["refresh_kind"] == "cold_or_cross_version"
    assert res_ms["incremental_slo_met"] is None

    _write_prev(mv_impl=f"{MATERIALIZED_VIEWS_IMPL_VERSION}\n")
    res_mi = classify_refresh_kind(prev, current_engine_version="2.9.2", total_ms=5000)
    assert res_mi["refresh_kind"] == "cold_or_cross_version"
    assert res_mi["incremental_slo_met"] is None

    # Exact-match positive control & 240s SLO boundary
    _write_prev()
    for ms, expected_met in ((239_999, True), (240_000, True), (240_001, False)):
        ok = classify_refresh_kind(prev, current_engine_version="2.9.2", total_ms=ms)
        assert ok["refresh_kind"] == "incremental_same_version"
        assert ok["incremental_slo_met"] is expected_met
