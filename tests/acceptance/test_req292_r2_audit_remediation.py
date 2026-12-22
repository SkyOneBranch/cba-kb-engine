"""Stage A-R2 independent regression tests for REQ-292 Round-2 Q1+Q2 Audit remediation.

Covers every Major, Minor, Observation, and regression-sufficiency item from [Q1+Q2 Audit R2]:
- F1: Same-version heartbeat noop short-circuit writes top-level materialized_views_reused &
      stage_timings_ms matching disk refresh_receipt.json, operational_checkpoint.json & SLO.
- F2: Strict prior horizon <(t_date, target_game_id) blocks same-day later FINAL games from
      inflating consecutive_team_games_missed or leaking into prior_h2h_games, and undated
      horizons never leak full-season logs/H2H.
- F3: Appearance supersession requires positive minutes (_row_positive_minutes) & FINAL game
      evidence (0-minute rows without DNP flags & non-FINAL logs do NOT clear active injuries).
      Note: Prior-calendar-day cutoff (ev_date < gd < t_date) is preserved to honor the frozen
      zero-byte contract on test_req290_e1:596 (same-day synthetic fixture).
- F4: classify_refresh_kind requires explicit non-empty string engine_version and matching
      string materialized_views_impl_version (rejects release_id fallback and non-string values).
- F5: Unprofiled org aliases unify to deterministic per-(org_id, season) canonical display name
      across daily_slate headers, KEY_INJURY_MATCHUP, and h2h_desc while preserving team_names
      audit fields; tie-break & reversed order are exact and order-independent.
- N1: Malformed materialized daily_slate containers (None, {}, {"games": None}) fall back to
      live computation safely, while legitimate {"games": []} still hits cache.
- N2: Corrupted/truncated materialized_analytics.json returns False in _can_short_circuit_noop
      without raising JSONDecodeError.
- Observation & Multi-Game AFU: Prior-season REGULAR qualification allows independent PPG >= 8.0
  with GP >= 15 (matching Slot 00), and multi-game key_stat_diffs AFUs are non-empty and bound
  to each game's exact game_id.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Sequence

from cba_kb import __version__ as PKG_VERSION
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.postgame_recap_and_injury_quality import (
    _causal_prior_entries,
    _compute_rotation_baseline,
    build_key_injury_matchup_signal,
    resolve_canonical_season_team_display,
)
from cba_kb.mcp_domains.thick_query_views import compute_daily_slate
from cba_kb.refresh_stages.freshness_and_noop import _can_short_circuit_noop
from cba_kb.refresh_stages.materialized_views import (
    MATERIALIZED_VIEWS_FILENAME,
    MATERIALIZED_VIEWS_IMPL_VERSION,
    MATERIALIZED_VIEWS_SCHEMA,
    classify_refresh_kind,
)
from tests.acceptance.test_req264_decoupled_refresh_and_mapping_fixes import _write_c_batch
from tests.acceptance.test_req292_stage6_slate_recap_injury_rotation_and_refresh_slo import (
    BK_ORG,
    GS_ORG,
    SEASON_2627,
    _build_stage6_dataset,
)


def _jsonl_bytes(rows: Sequence[Dict[str, Any]]) -> bytes:
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows).encode("utf-8")


def _dataset_from_rows(
    *,
    organizations: Sequence[Dict[str, Any]],
    persons: Sequence[Dict[str, Any]],
    season_stats: Sequence[Dict[str, Any]],
    game_logs: Sequence[Dict[str, Any]],
    match_results: Sequence[Dict[str, Any]],
    standings: Sequence[Dict[str, Any]],
    injury_events: Sequence[Dict[str, Any]],
    observed_until: str,
    master_rows: Sequence[Dict[str, Any]] = (),
) -> KnowledgeDataset:
    files = {
        "organization_profiles.json": json.dumps({"organizations": list(organizations)}, ensure_ascii=False).encode("utf-8"),
        "person_registry.json": json.dumps({"persons": list(persons)}, ensure_ascii=False).encode("utf-8"),
        "master_rows.jsonl": _jsonl_bytes(master_rows),
        "season_stats.jsonl": _jsonl_bytes(season_stats),
        "game_logs/game_logs.jsonl": _jsonl_bytes(game_logs),
        "match_results.jsonl": _jsonl_bytes(match_results),
        "club_season_standings.jsonl": _jsonl_bytes(standings),
        "injury_availability_events.jsonl": _jsonl_bytes(injury_events),
        "operational_checkpoint.json": json.dumps(
            {
                "target_season": SEASON_2627,
                "observed_until": observed_until,
                "data_as_of_date": observed_until,
                "has_v33_injury_extension": True,
            },
            ensure_ascii=False,
        ).encode("utf-8"),
    }
    return KnowledgeDataset._from_file_map(files, audited_shards=True, from_engine_shard=True)


# ---------------------------------------------------------------------------
# F1: Same-version heartbeat noop receipt top-level fields & SLO parity
# ---------------------------------------------------------------------------
def test_r2_f1_same_version_heartbeat_noop_receipt_top_level_and_slo_parity(tmp_path: Path) -> None:
    out_dir = tmp_path / "out_f1"
    b1 = tmp_path / "batch_1"
    b2 = tmp_path / "batch_2"
    b3 = tmp_path / "batch_3"

    _write_c_batch(b1, ts="2026-12-03T06:00:00Z", ev_reg_text="f1-reg", ev_stat_text="f1-stat")
    _write_c_batch(b2, ts="2026-12-04T06:00:00Z", ev_reg_text="f1-reg", ev_stat_text="f1-stat")
    _write_c_batch(b3, ts="2026-12-05T06:00:00Z", ev_reg_text="f1-reg", ev_stat_text="f1-stat")

    r1 = refresh_instance_shards(b1, out_dir, build_single_bundle=False)
    assert r1.get("noop_business_short_circuit") is False
    assert r1.get("refresh_kind") == "cold_or_cross_version"

    for batch in (b2, b3):
        rec = refresh_instance_shards(batch, out_dir, build_single_bundle=False)
        disk_rec = json.loads((out_dir / "refresh_receipt.json").read_text(encoding="utf-8"))
        cp_doc = json.loads((out_dir / "staging" / "operational_checkpoint.json").read_text(encoding="utf-8"))

        for label, doc in (("returned", rec), ("disk", disk_rec)):
            assert doc.get("noop_business_short_circuit") is True, label
            assert doc.get("refresh_kind") == "incremental_same_version", label
            assert doc.get("incremental_slo_ceiling_seconds") == 240, label
            assert doc.get("incremental_slo_met") is True, label
            assert doc.get("materialized_views_reused") is True, f"{label} missing top-level materialized_views_reused"
            st = doc.get("stage_timings_ms")
            assert isinstance(st, dict), f"{label} missing top-level stage_timings_ms"
            assert isinstance(st.get("noop_short_circuit_ms"), int) and st["noop_short_circuit_ms"] >= 0, label
            assert isinstance(st.get("total_ms"), int) and st["total_ms"] >= st["noop_short_circuit_ms"], label
            assert doc["incremental_slo_met"] == (st["total_ms"] <= 240 * 1000), label

        assert rec["stage_timings_ms"] == disk_rec["stage_timings_ms"]
        assert cp_doc.get("stage_timings_ms") == disk_rec["stage_timings_ms"]


# ---------------------------------------------------------------------------
# F2: Strict prior horizon <(t_date, target_game_id) & undated non-leakage
# ---------------------------------------------------------------------------
def test_r2_f2_strict_prior_horizon_blocks_same_day_later_game_and_undated_leakage() -> None:
    ds_base = _build_stage6_dataset()
    # Keep target G292-SCHED (2026-12-21); remove G292-FINAL so 007 has missed only 2 prior games (02, 04)
    matches_no_final = [dict(m) for m in ds_base.match_results if m.get("game_id") != "G292-FINAL"]
    logs_no_final = [dict(g) for g in ds_base.game_logs if g.get("game_id") != "G292-FINAL"]

    # Inject a same-day later FINAL game G292-Z (> G292-SCHED) where 007 did NOT play
    later_same_day_game = {
        "game_id": "G292-Z",
        "season": SEASON_2627,
        "game_date": "2026-12-21",
        "status": "FINAL",
        "match_type": "REGULAR",
        "round": 6,
        "home_org_id": BK_ORG,
        "home_team": "北京控股",
        "home_score": 101,
        "away_org_id": GS_ORG,
        "away_team": "浙江方兴渡",
        "away_score": 95,
    }
    later_same_day_log = {
        "game_id": "G292-Z",
        "season": SEASON_2627,
        "game_date": "2026-12-21",
        "person_uid": "PERS-292000000001",
        "player_name": "廖三宁",
        "organization_id": BK_ORG,
        "metrics": {"minutes_played": 30, "points": 18, "rebounds": 5, "assists": 6},
    }

    ds_polluted = _dataset_from_rows(
        organizations=[dict(o) for o in ds_base.organizations],
        persons=[dict(p) for p in ds_base.persons],
        season_stats=[dict(s) for s in ds_base.season_stats],
        game_logs=logs_no_final + [later_same_day_log],
        match_results=matches_no_final + [later_same_day_game],
        standings=[dict(st) for st in ds_base.club_season_standings],
        injury_events=[dict(ev) for ev in ds_base.injury_availability_events],
        observed_until="2026-12-21",
        master_rows=[dict(r) for r in ds_base.master_rows],
    )

    slate = compute_daily_slate(ds_polluted, active_on_date="2026-12-21", club=None, season=None, tier="public", bypass_materialized=True)
    g_sched = next(g for g in slate["games"] if g["game_id"] == "G292-SCHED")
    inj_sig = next(s for s in g_sched["news_value_signals"] if s["code"] == "KEY_INJURY_MATCHUP")
    items = inj_sig["details"]["injuries_and_absences"]
    uids = {x.get("person_uid") for x in items}
    # 007 only missed 2 strictly-prior games; G292-Z is strictly AFTER G292-SCHED and must NOT inflate to 3
    assert "PERS-292000000007" not in uids, "Same-day later FINAL game G292-Z must not inflate missed count to 3"
    prior_h2h_gids = {g.get("game_id") for g in inj_sig["details"].get("prior_h2h_games") or ()}
    assert "G292-Z" not in prior_h2h_gids, "Same-day later FINAL game G292-Z must not leak into prior_h2h_games"

    # Undated target must NOT leak full-season logs
    fake_idx = {
        "logs_by_uid_season": {
            ("PERS-X", SEASON_2627): [("2026-12-10", "G1", {"game_id": "G1", "metrics": {"minutes_played": 20}})],
        },
        "h2h_by_pair": {
            (SEASON_2627, min(BK_ORG, GS_ORG), max(BK_ORG, GS_ORG)): [
                {"game_id": "G1", "game_date": "2026-12-10", "home_org_id": BK_ORG, "home_score": 90, "away_org_id": GS_ORG, "away_score": 88}
            ]
        },
        "sstats_by_uid": {},
    }
    assert _causal_prior_entries(fake_idx, "PERS-X", SEASON_2627, "", "G-UNDATED") == []


# ---------------------------------------------------------------------------
# F3: Positive-minutes & FINAL-game verification for appearance supersession
# ---------------------------------------------------------------------------
def test_r2_f3_zero_minute_and_non_final_logs_do_not_supersede_active_injury() -> None:
    p_zero = "PERS-F3-ZERO-MIN"
    p_nonfinal = "PERS-F3-NONFINAL"
    p_real_ret = "PERS-F3-REAL-RET"

    ds = SimpleNamespace(
        by_person_uid={
            p_zero: {"person_uid": p_zero, "canonical_name": "零分钟伤员", "primary_role": "PLAYER", "roles": ["PLAYER"]},
            p_nonfinal: {"person_uid": p_nonfinal, "canonical_name": "未完赛伤员", "primary_role": "PLAYER", "roles": ["PLAYER"]},
            p_real_ret: {"person_uid": p_real_ret, "canonical_name": "真实复出球员", "primary_role": "PLAYER", "roles": ["PLAYER"]},
        },
        injury_availability_events=[
            {
                "event_id": "EV-F3-1", "person_uid": p_zero, "player_name": "零分钟伤员",
                "organization_id": BK_ORG, "season": SEASON_2627, "event_date": "2026-12-05",
                "availability_code": "OUT_WEEKS", "resolution_status": "ACTIVE",
                "summary_zh": "脚踝扭伤", "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED", "public_export_allowed": True,
            },
            {
                "event_id": "EV-F3-2", "person_uid": p_nonfinal, "player_name": "未完赛伤员",
                "organization_id": BK_ORG, "season": SEASON_2627, "event_date": "2026-12-05",
                "availability_code": "OUT_WEEKS", "resolution_status": "ACTIVE",
                "summary_zh": "膝伤休战", "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED", "public_export_allowed": True,
            },
            {
                "event_id": "EV-F3-3", "person_uid": p_real_ret, "player_name": "真实复出球员",
                "organization_id": BK_ORG, "season": SEASON_2627, "event_date": "2026-12-05",
                "availability_code": "OUT_SHORT", "resolution_status": "ACTIVE",
                "summary_zh": "肩部拉伤", "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED", "public_export_allowed": True,
            },
        ],
        _person_display_name=lambda u: {p_zero: "零分钟伤员", p_nonfinal: "未完赛伤员", p_real_ret: "真实复出球员"}.get(u, u),
        _club_roster_uids=lambda oid, sea=None: [p_zero, p_nonfinal, p_real_ret] if oid == BK_ORG else [],
        _compute_person_form_and_injuries=lambda uid, **kw: ({"availability_status": {"consecutive_team_games_missed": 0}}, []),
    )
    all_matches = [
        {"game_id": "G-F3-FINAL", "season": SEASON_2627, "game_date": "2026-12-14", "status": "FINAL", "home_org_id": BK_ORG, "away_org_id": GS_ORG},
        {"game_id": "G-F3-SCHED-PRE", "season": SEASON_2627, "game_date": "2026-12-14", "status": "SCHEDULED", "home_org_id": BK_ORG, "away_org_id": GS_ORG},
    ]
    idx = {
        "logs_by_uid_season": {
            (p_zero, SEASON_2627): [("2026-12-14", "G-F3-FINAL", {"game_id": "G-F3-FINAL", "metrics": {"minutes_played": 0, "points": 0}})],
            (p_nonfinal, SEASON_2627): [("2026-12-14", "G-F3-SCHED-PRE", {"game_id": "G-F3-SCHED-PRE", "metrics": {"minutes_played": 20, "points": 10}})],
            (p_real_ret, SEASON_2627): [("2026-12-14", "G-F3-FINAL", {"game_id": "G-F3-FINAL", "metrics": {"minutes_played": 20, "points": 10}})],
        },
        "final_date_by_gid": {"G-F3-FINAL": "2026-12-14"},
        "sstats_by_uid": {},
        "h2h_by_pair": {},
    }

    sig = build_key_injury_matchup_signal(
        ds, idx, h_oid=BK_ORG, a_oid=GS_ORG, h_disp="北京控股", a_disp="浙江方兴渡",
        m_season=SEASON_2627, t_date="2026-12-21", all_matches=all_matches, target_game_id="G-F3-TARGET",
    )
    assert sig is not None
    uids = {x["person_uid"] for x in sig["details"]["injuries_and_absences"]}
    assert p_zero in uids, "0-minute row without DNP flag must NOT supersede active injury"
    assert p_nonfinal in uids, "Non-FINAL game log must NOT supersede active injury"
    assert p_real_ret not in uids, "Prior-date FINAL positive-minute appearance MUST supersede stale injury"


# ---------------------------------------------------------------------------
# F4: Strict classify_refresh_kind evidence validation
# ---------------------------------------------------------------------------
def test_r2_f4_strict_classify_refresh_kind_rejects_release_id_fallback_and_non_string_mv(tmp_path: Path) -> None:
    def _prep(name: str, receipt_doc: Dict[str, Any]) -> Path:
        d = tmp_path / name
        (d / "staging").mkdir(parents=True, exist_ok=True)
        (d / "staging" / MATERIALIZED_VIEWS_FILENAME).write_text(
            json.dumps({"schema": MATERIALIZED_VIEWS_SCHEMA, "impl_version": MATERIALIZED_VIEWS_IMPL_VERSION}),
            encoding="utf-8",
        )
        (d / "refresh_receipt.json").write_text(json.dumps(receipt_doc), encoding="utf-8")
        return d

    # release_id alone must NOT substitute for engine_version
    d_rel_only = _prep("rel_only", {"release_id": f"v{PKG_VERSION}", "materialized_views_impl_version": MATERIALIZED_VIEWS_IMPL_VERSION})
    r_rel = classify_refresh_kind(d_rel_only, current_engine_version=PKG_VERSION, total_ms=5000)
    assert r_rel["refresh_kind"] == "cold_or_cross_version"
    assert r_rel["incremental_slo_met"] is None

    # Non-string materialized_views_impl_version (e.g., int 291) must fail closed
    d_int_mv = _prep("int_mv", {"engine_version": PKG_VERSION, "materialized_views_impl_version": 291})
    r_int = classify_refresh_kind(d_int_mv, current_engine_version=PKG_VERSION, total_ms=5000)
    assert r_int["refresh_kind"] == "cold_or_cross_version"
    assert r_int["incremental_slo_met"] is None

    # Missing materialized_views_impl_version in receipt must fail closed
    d_no_mv_key = _prep("no_mv_key", {"engine_version": PKG_VERSION})
    r_no_mv = classify_refresh_kind(d_no_mv_key, current_engine_version=PKG_VERSION, total_ms=5000)
    assert r_no_mv["refresh_kind"] == "cold_or_cross_version"
    assert r_no_mv["incremental_slo_met"] is None

    # Exact string match on both engine_version and materialized_views_impl_version succeeds
    d_ok = _prep("ok_exact", {"engine_version": PKG_VERSION, "materialized_views_impl_version": MATERIALIZED_VIEWS_IMPL_VERSION})
    r_ok = classify_refresh_kind(d_ok, current_engine_version=PKG_VERSION, total_ms=5000)
    assert r_ok["refresh_kind"] == "incremental_same_version"
    assert r_ok["incremental_slo_met"] is True


# ---------------------------------------------------------------------------
# F5: Unprofiled org alias unification across slate, injury signals & H2H
# ---------------------------------------------------------------------------
def test_r2_f5_canonical_team_display_unifies_unprofiled_org_aliases_across_slate_signals_and_h2h() -> None:
    custom_oid = "ORG-CBA-CUSTOM-99"
    opp_oid = "ORG-CBA-CUSTOM-88"
    inj_uid = "PERS-F5-CUSTOM-1"

    matches = [
        {
            "game_id": "G-F5-H2H", "season": SEASON_2627, "game_date": "2026-12-10", "status": "FINAL",
            "home_org_id": custom_oid, "home_team": "别名甲", "home_score": 98,
            "away_org_id": opp_oid, "away_team": "客队甲", "away_score": 90,
        },
        {
            "game_id": "G-F5-S1", "season": SEASON_2627, "game_date": "2026-12-21", "status": "SCHEDULED",
            "home_org_id": custom_oid, "home_team": "别名甲", "home_score": None,
            "away_org_id": opp_oid, "away_team": "客队甲", "away_score": None,
        },
        {
            "game_id": "G-F5-S2", "season": SEASON_2627, "game_date": "2026-12-21", "status": "SCHEDULED",
            "home_org_id": custom_oid, "home_team": "别名乙", "home_score": None,
            "away_org_id": opp_oid, "away_team": "客队甲", "away_score": None,
        },
        {
            "game_id": "G-F5-S3", "season": SEASON_2627, "game_date": "2026-12-21", "status": "SCHEDULED",
            "home_org_id": custom_oid, "home_team": "别名乙", "home_score": None,
            "away_org_id": opp_oid, "away_team": "客队甲", "away_score": None,
        },
        {
            "game_id": "G-F5-S4", "season": SEASON_2627, "game_date": "2026-12-22", "status": "SCHEDULED",
            "home_org_id": custom_oid, "home_team": "别名乙", "home_score": None,
            "away_org_id": opp_oid, "away_team": "客队甲", "away_score": None,
        },
    ]

    ds = _dataset_from_rows(
        organizations=[],
        persons=[{"person_uid": inj_uid, "canonical_name": "自定义伤员", "primary_organization_id": custom_oid, "primary_role": "PLAYER", "roles": ["PLAYER"]}],
        season_stats=[],
        game_logs=[],
        match_results=matches,
        standings=[],
        injury_events=[
            {
                "event_id": "EV-F5-1", "person_uid": inj_uid, "player_name": "自定义伤员",
                "organization_id": custom_oid, "season": SEASON_2627, "event_date": "2026-12-18",
                "availability_code": "OUT_WEEKS", "resolution_status": "ACTIVE",
                "summary_zh": "膝盖休战", "visibility": "public_safe",
                "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED", "public_export_allowed": True,
            }
        ],
        observed_until="2026-12-21",
    )

    slate = compute_daily_slate(ds, active_on_date="2026-12-21", club=None, season=None, tier="public", bypass_materialized=True)
    assert len(slate["games"]) == 3
    for g in slate["games"]:
        assert g["home_team"] == "别名乙", f"Game {g['game_id']} failed to unify alias to 别名乙 (got {g['home_team']!r})"
        assert g["home_team_name"] == "别名乙"
        assert isinstance(g.get("team_names"), dict) and g["team_names"]["home"] is not None
        inj_sig = next(s for s in g["news_value_signals"] if s["code"] == "KEY_INJURY_MATCHUP")
        assert inj_sig["details"]["injuries_and_absences"][0]["team_name"] == "别名乙"
        assert "别名乙·自定义伤员" in inj_sig["summary_zh"]
        assert "本季前序交手别名乙98比90客队甲" in inj_sig["summary_zh"]

    # Deterministic tie-break (2 vs 2) and order invariance
    tie_fwd = SimpleNamespace(
        by_org_id={},
        club_registry=None,
        match_results=[
            {"season": SEASON_2627, "home_org_id": custom_oid, "home_team": "队伍B"},
            {"season": SEASON_2627, "home_org_id": custom_oid, "home_team": "队伍B"},
            {"season": SEASON_2627, "home_org_id": custom_oid, "home_team": "队伍A"},
            {"season": SEASON_2627, "home_org_id": custom_oid, "home_team": "队伍A"},
        ],
    )
    tie_rev = SimpleNamespace(by_org_id={}, club_registry=None, match_results=list(reversed(tie_fwd.match_results)))
    assert resolve_canonical_season_team_display(tie_fwd, custom_oid, None, season=SEASON_2627) == "队伍A"
    assert resolve_canonical_season_team_display(tie_rev, custom_oid, None, season=SEASON_2627) == "队伍A"


# ---------------------------------------------------------------------------
# N1: Malformed materialized daily_slate containers fall back safely
# ---------------------------------------------------------------------------
def test_r2_n1_malformed_materialized_daily_slate_containers_fall_back_safely() -> None:
    ds = _build_stage6_dataset()
    base_mat = {
        "schema": MATERIALIZED_VIEWS_SCHEMA,
        "impl_version": MATERIALIZED_VIEWS_IMPL_VERSION,
        "target_season": SEASON_2627,
        "daily_slate": {},
    }

    # Bad container shapes must fall back cleanly to live G292-FINAL (never crash or return empty)
    for bad_container in (None, {}, {"games": None}):
        bad_mat = copy.deepcopy(base_mat)
        bad_mat["daily_slate"]["2026-12-20"] = bad_container
        ds.materialized_analytics = bad_mat
        res = compute_daily_slate(ds, active_on_date="2026-12-20", club=None, season=None, tier="public", bypass_materialized=False)
        assert any(g["game_id"] == "G292-FINAL" for g in res["games"]), f"Failed fallback for container={bad_container!r}"

    # Valid empty list MUST still hit materialized cache
    empty_mat = copy.deepcopy(base_mat)
    empty_mat["daily_slate"]["2026-12-20"] = {
        "status": "FOUND", "mode": "daily_slate", "date": "2026-12-20", "games": [], "probe": "VALID_EMPTY",
    }
    ds.materialized_analytics = empty_mat
    res_empty = compute_daily_slate(ds, active_on_date="2026-12-20", club=None, season=None, tier="public", bypass_materialized=False)
    assert res_empty.get("probe") == "VALID_EMPTY" and res_empty["games"] == []


# ---------------------------------------------------------------------------
# N2: Corrupted MV JSON returns False cleanly in _can_short_circuit_noop
# ---------------------------------------------------------------------------
def test_r2_n2_corrupted_mv_json_returns_false_in_noop_guard(tmp_path: Path) -> None:
    prev = tmp_path / "prev_corrupt_mv"
    (prev / "staging").mkdir(parents=True, exist_ok=True)
    (prev / "shards").mkdir(parents=True, exist_ok=True)
    (prev / "public_site").mkdir(parents=True, exist_ok=True)
    for p in (
        prev / "published_projection_view.json",
        prev / "shards" / "shard_manifest.json",
        prev / "staging" / "operational_checkpoint.json",
        prev / "semantic_invariant_report.json",
        prev / "inventory.json",
        prev / "content_diff.json",
    ):
        p.write_text("{}\n", encoding="utf-8")
    (prev / "refresh_receipt.json").write_text(
        json.dumps({
            "replacement": {"stage": "CONFIRMED"},
            "engine_version": PKG_VERSION,
            "materialized_views_impl_version": MATERIALIZED_VIEWS_IMPL_VERSION,
            "operational_freshness_digest": "old-hb",
            "business_content_digest": "biz-1",
            "control_operations_digest": "ctrl-1",
            "contract_admission_digest": "adm-1",
            "reference_year": 2026,
            "local_archive_viewer": True,
        }),
        encoding="utf-8",
    )
    # Truncated / corrupted materialized_analytics.json
    (prev / "staging" / MATERIALIZED_VIEWS_FILENAME).write_text("{truncated json", encoding="utf-8")

    src = SimpleNamespace(files={}, expanded_files=lambda: {})
    assert _can_short_circuit_noop(
        prev, src, [], "biz-1", "ctrl-1", "adm-1", True, "new-hb", 2026, True, None, False,
    ) is False


# ---------------------------------------------------------------------------
# Observation & Multi-Game AFU binding
# ---------------------------------------------------------------------------
def test_r2_obs_prior_season_ppg_independent_qualification_and_multi_game_afu_binding() -> None:
    # Observation: Slot 00 states prior-season REGULAR GP >= 15 and (MPG >= 12.0 or PPG >= 8.0)
    idx_ppg_only = {
        "sstats_by_uid": {
            "P-SCORER": [
                {"season": "2025-2026", "competition_phase": "REGULAR", "games_played": 20, "minutes_per_game": 11.0, "points_per_game": 9.0}
            ]
        }
    }
    qual, _, _ = _compute_rotation_baseline(idx_ppg_only, "P-SCORER", SEASON_2627, [])
    assert qual is True, "Prior-season REGULAR GP=20, MPG=11.0, PPG=9.0 must qualify via independent PPG >= 8.0"

    # Multi-game AFU binding: 2 FINAL games on same slate -> non-empty key_stat_diff AFUs bound to exact game_id
    ds_base = _build_stage6_dataset()
    g1 = copy.deepcopy(next(m for m in ds_base.match_results if m["game_id"] == "G292-FINAL"))
    g2 = copy.deepcopy(g1)
    g2["game_id"] = "G292-FINAL-2"
    g2_logs = []
    for gl in ds_base.game_logs:
        if gl.get("game_id") == "G292-FINAL":
            c = copy.deepcopy(gl)
            c["game_id"] = "G292-FINAL-2"
            g2_logs.append(c)

    ds_two = _dataset_from_rows(
        organizations=[dict(o) for o in ds_base.organizations],
        persons=[dict(p) for p in ds_base.persons],
        season_stats=[dict(s) for s in ds_base.season_stats],
        game_logs=[dict(g) for g in ds_base.game_logs] + g2_logs,
        match_results=[dict(m) for m in ds_base.match_results] + [g2],
        standings=[dict(st) for st in ds_base.club_season_standings],
        injury_events=[dict(ev) for ev in ds_base.injury_availability_events],
        observed_until="2026-12-20",
    )
    slate = compute_daily_slate(ds_two, active_on_date="2026-12-20", club=None, season=None, tier="public", bypass_materialized=True)
    final_games = [g for g in slate["games"] if g["status"] == "FINAL"]
    assert {g["game_id"] for g in final_games} == {"G292-FINAL", "G292-FINAL-2"}
    for fg in final_games:
        ksd_afus = [a for a in fg.get("atomic_fact_units") or () if str(a.get("metric_family") or "").startswith("key_stat_diff_")]
        assert len(ksd_afus) >= 2, f"Expected >=2 key_stat_diff AFUs for {fg['game_id']}"
        assert all(a.get("game_id") == fg["game_id"] for a in ksd_afus)
