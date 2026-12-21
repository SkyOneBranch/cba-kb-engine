"""Stage A-R1 independent regression tests for REQ-292 Round-1 Q1+Q2 Audit remediation.

Covers every Blocker, Major, and Minor finding from [Q1+Q2 Audit R1] on PR #394:
- B-01: Runtime materialized cache rejects stale impl_version / incomplete daily_slate entries.
- B-02: Cross-version freshness-only heartbeat cannot short-circuit noop reuse.
- M-01: Rotation baseline enforces strict causal cutoff before target game (no future logs).
- M-02: KEY_INJURY_MATCHUP deduplicates per person_uid (Top 3 distinct players) and
        supersedes stale injury events when player appeared after event_date.
- M-03: Strict classify_refresh_kind (requires verified engine_version + valid MV file) and
        deterministic prior-season REGULAR-only rotation baseline & ranking.
- M-04: Explicit (org_id, season) canonical team display name with stable per-season fallback.
- m-01 / m-02: SLO boundary timing (239999/240000/240001ms), AFU game_id binding, and
               consistent points unit on three_point_points_diff.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

from cba_kb import __version__ as PKG_VERSION
from cba_kb.mcp_domains.causal_views import can_reuse_public_materialized_for_tier
from cba_kb.mcp_domains.postgame_recap_and_injury_quality import (
    _compute_rotation_baseline,
    build_key_injury_matchup_signal,
    build_key_stat_diffs_and_afus,
    resolve_canonical_season_team_display,
)
from cba_kb.mcp_domains.thick_query_views import compute_daily_slate
from cba_kb.refresh_stages.freshness_and_noop import _can_short_circuit_noop
from cba_kb.refresh_stages.materialized_views import (
    MATERIALIZED_VIEWS_FILENAME,
    MATERIALIZED_VIEWS_IMPL_VERSION,
    MATERIALIZED_VIEWS_SCHEMA,
    build_materialized_analytics,
    classify_refresh_kind,
)
from tests.acceptance.test_req292_stage6_slate_recap_injury_rotation_and_refresh_slo import (
    BK_ORG,
    GS_ORG,
    _build_stage6_dataset,
)


def _mk_log(gid: str, gdate: str, uid: str, pname: str, oid: str, *, pts: int, minutes: float) -> Dict[str, Any]:
    return {
        "game_id": gid, "game_date": gdate, "season": "2026-2027",
        "person_uid": uid, "player_name": pname, "organization_id": oid,
        "points": pts, "minutes_played": minutes,
    }


# ---------------------------------------------------------------------------
# B-01: Runtime materialized cache rejects stale impl_version & incomplete entries
# ---------------------------------------------------------------------------
def test_r1_b01_runtime_rejects_stale_impl_version_and_incomplete_slate_cache(tmp_path: Path) -> None:
    ds = _build_stage6_dataset()

    # 1) Inject stale v2.9.1-r1 materialized cache -> must be rejected at runtime
    stale_mat = {
        "schema": MATERIALIZED_VIEWS_SCHEMA,
        "impl_version": "v2.9.1-r1",
        "target_season": "2026-2027",
        "daily_slate": {
            "2026-12-20": {
                "date": "2026-12-20",
                "season": "2026-2027",
                "games": [{"game_id": "LEGACY-OLD", "season": "2026-2027"}],
            }
        },
    }
    ds.materialized_analytics = stale_mat
    assert can_reuse_public_materialized_for_tier(ds, "public") is False

    res_fallback = compute_daily_slate(
        ds, active_on_date="2026-12-20", club=None, season=None, tier="public"
    )
    assert res_fallback["games"]
    assert res_fallback["games"][0]["game_id"] != "LEGACY-OLD"
    assert "schedule_time" in res_fallback["games"][0]
    assert "quarter_scores" in res_fallback["games"][0]

    # 2) Current impl_version but cached game entry missing Stage 6 keys -> must fall back
    incomplete_mat = copy.deepcopy(stale_mat)
    incomplete_mat["impl_version"] = MATERIALIZED_VIEWS_IMPL_VERSION
    ds.materialized_analytics = incomplete_mat
    res_inc = compute_daily_slate(
        ds, active_on_date="2026-12-20", club=None, season=None, tier="public"
    )
    assert res_inc["games"][0]["game_id"] != "LEGACY-OLD"

    # 3) Real materialized build hits fast path (proven via sentinel) and bypass skips it
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    for fname, rows in (
        ("organizations.jsonl", ds.organizations),
        ("persons.jsonl", ds.persons),
        ("match_results.jsonl", ds.match_results),
        ("game_logs.jsonl", ds.game_logs),
        ("season_stats.jsonl", ds.season_stats),
        ("club_season_standings.jsonl", ds.club_season_standings),
        ("injury_availability_events.jsonl", ds.injury_availability_events),
    ):
        (staging_dir / fname).write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
            encoding="utf-8",
        )
    build_materialized_analytics(staging_dir)
    mat_doc = json.loads((staging_dir / MATERIALIZED_VIEWS_FILENAME).read_text(encoding="utf-8"))
    mat_doc["daily_slate"]["2026-12-20"]["games"][0]["captured_at"] = "SENTINEL-CACHE-HIT"
    ds.materialized_analytics = mat_doc

    assert can_reuse_public_materialized_for_tier(ds, "public") is True
    res_hit = compute_daily_slate(
        ds, active_on_date="2026-12-20", club=None, season=None, tier="public"
    )
    assert res_hit["games"][0]["captured_at"] == "SENTINEL-CACHE-HIT"

    res_live = compute_daily_slate(
        ds, active_on_date="2026-12-20", club=None, season=None, tier="public", bypass_materialized=True
    )
    assert res_live["games"][0]["captured_at"] != "SENTINEL-CACHE-HIT"


# ---------------------------------------------------------------------------
# B-02: Cross-version freshness-only heartbeat cannot short-circuit
# ---------------------------------------------------------------------------
def test_r1_b02_cross_version_freshness_heartbeat_cannot_short_circuit(tmp_path: Path) -> None:
    prev = tmp_path / "prev_v291"
    (prev / "shards").mkdir(parents=True, exist_ok=True)
    (prev / "public_site").mkdir(parents=True, exist_ok=True)
    (prev / "staging").mkdir(parents=True, exist_ok=True)

    for rel in (
        "published_projection_view.json",
        "shards/shard_manifest.json",
        "staging/operational_checkpoint.json",
        "semantic_invariant_report.json",
        "refresh_content_index.json",
        "content_diff.json",
    ):
        (prev / rel).write_text("{}", encoding="utf-8")

    (prev / "staging" / MATERIALIZED_VIEWS_FILENAME).write_text(
        json.dumps({"schema": MATERIALIZED_VIEWS_SCHEMA, "impl_version": "v2.9.1-r1"}),
        encoding="utf-8",
    )
    prior_rec = {
        "engine_version": "2.9.1",
        "materialized_views_impl_version": "v2.9.1-r1",
        "replacement": {"stage": "CONFIRMED"},
        "operational_freshness_digest": "old-fresh",
        "business_content_digest": "biz-same",
        "control_operations_digest": "ctrl-same",
        "contract_admission_digest": "adm-same",
        "reference_year": 2026,
        "local_archive_viewer": True,
    }
    (prev / "refresh_receipt.json").write_text(json.dumps(prior_rec), encoding="utf-8")
    src = SimpleNamespace(files={})

    # Cross-version v2.9.1 -> current must NOT short-circuit
    assert _can_short_circuit_noop(
        prev, src, [], "biz-same", "ctrl-same", "adm-same",
        True, "new-fresh", 2026, True, None, False, False,
    ) is False

    # Same-version current -> current with matching MV file CAN short-circuit
    (prev / "staging" / MATERIALIZED_VIEWS_FILENAME).write_text(
        json.dumps({"schema": MATERIALIZED_VIEWS_SCHEMA, "impl_version": MATERIALIZED_VIEWS_IMPL_VERSION}),
        encoding="utf-8",
    )
    prior_rec["engine_version"] = PKG_VERSION
    prior_rec["materialized_views_impl_version"] = MATERIALIZED_VIEWS_IMPL_VERSION
    (prev / "refresh_receipt.json").write_text(json.dumps(prior_rec), encoding="utf-8")
    assert _can_short_circuit_noop(
        prev, src, [], "biz-same", "ctrl-same", "adm-same",
        True, "new-fresh", 2026, True, None, False, False,
    ) is True


# ---------------------------------------------------------------------------
# M-01 & M-02: Causal cutoff for rotation + per-player dedup & appearance supersession
# ---------------------------------------------------------------------------
def test_r1_m01_m02_causal_cutoff_dedup_and_appearance_supersession() -> None:
    p_future = "PERS-FUTURE-ONLY"
    p_multi = "PERS-MULTI-INJ"
    p_other = "PERS-OTHER-INJ"
    p_returned = "PERS-RETURNED"

    # Build minimal stub dataset
    class _StubDS:
        by_person_uid = {
            p_future: {"person_uid": p_future, "canonical_name": "未来爆发"},
            p_multi: {"person_uid": p_multi, "canonical_name": "多事件球员", "status": "ACTIVE", "current_org_id": GS_ORG},
            p_other: {"person_uid": p_other, "canonical_name": "另一重点", "status": "ACTIVE", "current_org_id": GS_ORG},
            p_returned: {"person_uid": p_returned, "canonical_name": "已复出球员"},
        }
        injury_availability_events = [
            # 3 active events for p_multi
            {"event_id": "E1", "person_uid": p_multi, "organization_id": GS_ORG, "season": "2026-2027", "event_date": "2026-12-10", "availability_code": "OUT_WEEKS", "resolution_status": "ACTIVE", "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE", "authority_tier": "A", "visibility": "public_safe", "public_export_allowed": True, "summary_zh": "脚踝扭伤"},
            {"event_id": "E2", "person_uid": p_multi, "organization_id": GS_ORG, "season": "2026-2027", "event_date": "2026-12-15", "availability_code": "OUT_WEEKS", "resolution_status": "ACTIVE", "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE", "authority_tier": "A", "visibility": "public_safe", "public_export_allowed": True, "summary_zh": "脚踝恢复中"},
            {"event_id": "E3", "person_uid": p_multi, "organization_id": GS_ORG, "season": "2026-2027", "event_date": "2026-12-19", "availability_code": "OUT_WEEKS", "resolution_status": "ACTIVE", "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE", "authority_tier": "A", "visibility": "public_safe", "public_export_allowed": True, "summary_zh": "最新复查缺阵"},
            # 1 active event for p_other
            {"event_id": "E4", "person_uid": p_other, "organization_id": GS_ORG, "season": "2026-2027", "event_date": "2026-12-18", "availability_code": "OUT_WEEKS", "resolution_status": "ACTIVE", "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE", "authority_tier": "A", "visibility": "public_safe", "public_export_allowed": True, "summary_zh": "膝伤缺阵"},
            # 1 stale event for p_returned who played on 2026-12-14 (after 2026-12-05 event, before 2026-12-21 target)
            {"event_id": "E5", "person_uid": p_returned, "organization_id": GS_ORG, "season": "2026-2027", "event_date": "2026-12-05", "availability_code": "OUT_WEEKS", "resolution_status": "ACTIVE", "epistemic_basis": "OFFICIAL_MEDICAL_NOTICE", "authority_tier": "A", "visibility": "public_safe", "public_export_allowed": True, "summary_zh": "旧伤未更新"},
        ]

        def _person_display_name(self, uid: str) -> str:
            return self.by_person_uid.get(uid, {}).get("canonical_name", uid)

        def _club_roster_uids(self, oid: str, season: Any = None) -> List[str]:
            return [p_future, p_multi, p_other, p_returned] if oid == GS_ORG else []

        def _compute_person_form_and_injuries(self, uid: str, **kwargs: Any) -> Any:
            if uid == p_future:
                return {"availability_status": {"consecutive_team_games_missed": 4}}, []
            return {"availability_status": {"consecutive_team_games_missed": 0}}, []

    stub_ds = _StubDS()
    # p_future has only 4.0 min BEFORE 2026-12-21, and 40.0 min AFTER 2026-12-21 (future game!)
    # p_returned played on 2026-12-14 (after injury event 2026-12-05)
    idx: Dict[str, Any] = {
        "logs_by_uid_season": {
            (p_future, "2026-2027"): [
                ("2026-12-01", "G-PAST", _mk_log("G-PAST", "2026-12-01", p_future, "未来爆发", GS_ORG, pts=2, minutes=4.0)),
                ("2026-12-25", "G-FUTURE", _mk_log("G-FUTURE", "2026-12-25", p_future, "未来爆发", GS_ORG, pts=30, minutes=40.0)),
            ],
            (p_multi, "2026-2027"): [
                ("2026-12-01", "G-M1", _mk_log("G-M1", "2026-12-01", p_multi, "多事件球员", GS_ORG, pts=18, minutes=32.0)),
            ],
            (p_other, "2026-2027"): [
                ("2026-12-01", "G-O1", _mk_log("G-O1", "2026-12-01", p_other, "另一重点", GS_ORG, pts=12, minutes=24.0)),
            ],
            (p_returned, "2026-2027"): [
                ("2026-12-14", "G-RET", _mk_log("G-RET", "2026-12-14", p_returned, "已复出球员", GS_ORG, pts=14, minutes=28.0)),
            ],
        },
        "sstats_by_uid": {},
        "h2h_by_pair": {},
    }

    sig = build_key_injury_matchup_signal(
        stub_ds, idx,
        h_oid=GS_ORG, a_oid=BK_ORG, h_disp="浙江广厦", a_disp="北京控股",
        m_season="2026-2027", t_date="2026-12-21", all_matches=[], tier="public", max_per_team=3,
    )
    assert sig is not None
    items = sig["details"]["injuries_and_absences"]
    uids = [it["person_uid"] for it in items]

    # M-02: p_multi must appear ONLY ONCE (latest event E3), and p_other must NOT be crowded out
    assert uids.count(p_multi) == 1
    assert p_other in uids
    multi_rec = next(it for it in items if it["person_uid"] == p_multi)
    assert multi_rec["summary_zh"] == "最新复查缺阵"

    # M-02: p_returned appeared after 2026-12-05 -> stale injury event superseded
    assert p_returned not in uids

    # M-01: p_future only had 4 min before 2026-12-21 -> future 40-min log excluded -> disqualified
    assert p_future not in uids


# ---------------------------------------------------------------------------
# M-03 & m-01: Strict classify_refresh_kind + deterministic prior REGULAR ranking
# ---------------------------------------------------------------------------
def test_r1_m03_strict_refresh_kind_and_deterministic_prior_regular_ranking(tmp_path: Path) -> None:
    # (a1) Missing engine_version in receipt -> MUST classify cold_or_cross_version
    d_no_eng = tmp_path / "no_eng"
    (d_no_eng / "staging").mkdir(parents=True, exist_ok=True)
    (d_no_eng / "staging" / MATERIALIZED_VIEWS_FILENAME).write_text(
        json.dumps({"schema": MATERIALIZED_VIEWS_SCHEMA, "impl_version": MATERIALIZED_VIEWS_IMPL_VERSION}),
        encoding="utf-8",
    )
    (d_no_eng / "refresh_receipt.json").write_text(json.dumps({"release_id": "custom-tag"}), encoding="utf-8")
    r_no_eng = classify_refresh_kind(d_no_eng, current_engine_version=PKG_VERSION, total_ms=5000)
    assert r_no_eng["refresh_kind"] == "cold_or_cross_version"
    assert r_no_eng["incremental_slo_met"] is None

    # (a2) Receipt-only without materialized file -> MUST classify cold_or_cross_version
    d_rec_only = tmp_path / "rec_only"
    d_rec_only.mkdir(parents=True, exist_ok=True)
    (d_rec_only / "refresh_receipt.json").write_text(
        json.dumps({"engine_version": PKG_VERSION, "materialized_views_impl_version": MATERIALIZED_VIEWS_IMPL_VERSION}),
        encoding="utf-8",
    )
    r_rec_only = classify_refresh_kind(d_rec_only, current_engine_version=PKG_VERSION, total_ms=5000)
    assert r_rec_only["refresh_kind"] == "cold_or_cross_version"
    assert r_rec_only["incremental_slo_met"] is None

    # (a3) Valid same-version SLO boundary: 239999 / 240000 True, 240001 False
    d_ok = tmp_path / "valid_same"
    (d_ok / "staging").mkdir(parents=True, exist_ok=True)
    (d_ok / "staging" / MATERIALIZED_VIEWS_FILENAME).write_text(
        json.dumps({"schema": MATERIALIZED_VIEWS_SCHEMA, "impl_version": MATERIALIZED_VIEWS_IMPL_VERSION}),
        encoding="utf-8",
    )
    (d_ok / "refresh_receipt.json").write_text(
        json.dumps({"engine_version": PKG_VERSION, "materialized_views_impl_version": MATERIALIZED_VIEWS_IMPL_VERSION}),
        encoding="utf-8",
    )
    assert classify_refresh_kind(d_ok, current_engine_version=PKG_VERSION, total_ms=239999)["incremental_slo_met"] is True
    assert classify_refresh_kind(d_ok, current_engine_version=PKG_VERSION, total_ms=240000)["incremental_slo_met"] is True
    assert classify_refresh_kind(d_ok, current_engine_version=PKG_VERSION, total_ms=240001)["incremental_slo_met"] is False

    # (b1) Prior season phase must be strictly REGULAR (ALL / PLAYOFFS ignored)
    idx_non_reg = {
        "sstats_by_uid": {
            "P1": [
                {"season": "2025-2026", "competition_phase": "ALL", "games_played": 30, "minutes_per_game": 25.0, "points_per_game": 15.0},
                {"season": "2025-2026", "competition_phase": "PLAYOFFS", "games_played": 18, "minutes_per_game": 28.0, "points_per_game": 18.0},
            ]
        }
    }
    q_nr, _, _ = _compute_rotation_baseline(idx_non_reg, "P1", "2026-2027", [])
    assert q_nr is False

    # (b2) Deterministic prior REGULAR selection regardless of input row order
    row_lo = {"season": "2025-2026", "competition_phase": "REGULAR", "games_played": 15, "minutes_per_game": 12.0, "points_per_game": 7.0}
    row_hi = {"season": "2025-2026", "competition_phase": "REGULAR", "games_played": 20, "minutes_per_game": 30.0, "points_per_game": 20.0}
    res_ab = _compute_rotation_baseline({"sstats_by_uid": {"P2": [row_lo, row_hi]}}, "P2", "2026-2027", [])
    res_ba = _compute_rotation_baseline({"sstats_by_uid": {"P2": [row_hi, row_lo]}}, "P2", "2026-2027", [])
    assert res_ab == res_ba == (True, 30.0, 20.0)

    # (b3) Current season <10 mpg still preserves actual current mpg for Tier-1 ranking
    cur_low_log = [_mk_log("G1", "2026-12-01", "P3", "低分钟", GS_ORG, pts=5, minutes=8.5)]
    q_low, s_mpg, s_ppg = _compute_rotation_baseline({"sstats_by_uid": {}}, "P3", "2026-2027", cur_low_log)
    assert q_low is False
    assert s_mpg == 8.5 and s_ppg == 5.0


# ---------------------------------------------------------------------------
# M-04 & m-02: Canonical (org_id, season) display & AFU game_id + unit clarity
# ---------------------------------------------------------------------------
def test_r1_m04_m02_canonical_season_team_display_and_afu_game_id_unit() -> None:
    unknown_oid = "ORG-CBA-CUSTOM-99"
    # 1) team_names_side canonical short_tag MUST beat raw match aliases Alias A / Alias B
    d1 = resolve_canonical_season_team_display(
        None, unknown_oid, {"short_tag": "规范队名"}, season="2026-2027", fallback_primary="Alias A"
    )
    d2 = resolve_canonical_season_team_display(
        None, unknown_oid, {"short_tag": "规范队名"}, season="2026-2027", fallback_primary="Alias B"
    )
    assert d1 == d2 == "规范队名"

    # 2) Without team_names_side, same (org_id, season) across matches must pick one stable name
    stub_ds = SimpleNamespace(
        by_org_id={},
        club_registry=None,
        match_results=[
            {"season": "2026-2027", "home_org_id": unknown_oid, "home_team": "别名甲"},
            {"season": "2026-2027", "away_org_id": unknown_oid, "away_team": "别名乙"},
        ],
    )
    s1 = resolve_canonical_season_team_display(stub_ds, unknown_oid, None, season="2026-2027", fallback_primary="别名甲")
    s2 = resolve_canonical_season_team_display(stub_ds, unknown_oid, None, season="2026-2027", fallback_primary="别名乙")
    assert s1 == s2 and s1 in ("别名甲", "别名乙")

    # 3) AFU game_id binding & three_point_points_diff unit consistency (home_val - away_val == diff)
    diffs, afus = build_key_stat_diffs_and_afus(
        h_oid=GS_ORG, a_oid=BK_ORG, h_name="浙江广厦", a_name="北京控股",
        team_totals={"home": {"tpm": 12, "rebounds": 45}, "away": {"tpm": 8, "rebounds": 38}},
        quarter_scores=None,
        game_id="G-UNIT-01",
    )
    tp = next(d for d in diffs if d["metric"] == "three_point_points_diff")
    assert tp["home_val"] - tp["away_val"] == tp["diff"] == 12
    assert tp.get("unit") == "points"
    assert all(u.get("game_id") == "G-UNIT-01" for u in afus)
