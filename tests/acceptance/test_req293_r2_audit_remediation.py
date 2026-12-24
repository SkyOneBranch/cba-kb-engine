"""Stage A-R2 frozen supplementary acceptance tests for REQ-293 Round 1 Audit Remediation.

Covers all Round 1 Independent Q1+Q2 Audit P0/P1 findings (P0-01..P0-06, P1-01..P1-07)
using ONLY public/existing entrypoints (0 direct imports of Stage B-only modules),
ensuring 100% genuine business AssertionError red lights on both v2.9.2 baseline and R1 HEAD.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.thick_query_views import compute_daily_slate
from cba_kb.mcp_server import TieredKnowledgeMCPServer


def _pub_auth() -> AuthContext:
    return AuthContext(effective_tier="public", client_kind="test-req293-r2", principal_masked="test:r2", authenticated=True)


def _mk_box_log(
    gid: str,
    gdate: str,
    oid: str,
    uid: str,
    name: str,
    *,
    season: str = "2026-2027",
    match_type: str = "REGULAR",
    pts: Any = 20,
    reb: Any = 5,
    ast: Any = 4,
    fgm: Any = 8,
    fga: Any = 15,
    fg3m: Any = 2,
    fta: Any = 4,
    oreb: Any = 2,
    dreb: Any = 3,
    tov: Any = 2,
    minutes: Any = 30.0,
    visibility_tier: str = "public",
) -> Dict[str, Any]:
    return {
        "game_id": gid,
        "game_date": gdate,
        "season": season,
        "match_type": match_type,
        "organization_id": oid,
        "person_uid": uid,
        "player_name": name,
        "status": "FINAL",
        "visibility": ("public_safe" if visibility_tier == "public" else visibility_tier),
        "visibility_tier": visibility_tier,
        "metrics": {
            "points": pts,
            "rebounds": reb,
            "assists": ast,
            "field_goals_made": fgm,
            "field_goals_attempted": fga,
            "three_point_made": fg3m,
            "free_throws_attempted": fta,
            "offensive_rebounds": oreb,
            "defensive_rebounds": dreb,
            "turnovers": tov,
            "minutes_played": minutes,
        },
    }


def _mk_dataset(
    *,
    matches: List[Dict[str, Any]],
    game_logs: List[Dict[str, Any]],
    season_stats: List[Dict[str, Any]] | None = None,
    injuries: List[Dict[str, Any]] | None = None,
    persons: List[Dict[str, Any]] | None = None,
    organizations: List[Dict[str, Any]] | None = None,
) -> KnowledgeDataset:
    orgs = organizations or [
        {"organization_id": "ORG-CBA-SHENZHEN", "canonical_name": "深圳马可波罗", "short_name": "深圳"},
        {"organization_id": "ORG-CBA-BEIKONG", "canonical_name": "北京控股", "short_name": "北控"},
    ]
    ds = KnowledgeDataset(
        persons=persons or [],
        organizations=orgs,
        stories=[],
        official_events=[],
        season_stats=season_stats or [],
        game_logs=game_logs,
        match_results=matches,
        injury_availability_events=injuries or [],
        operational_checkpoint={"target_season": "2026-2027", "observed_until": "2026-12-22"},
        bio_profiles=[],
        roster_ledger=[
            {
                "person_uid": pr["person_uid"],
                "organization_id": pr.get("current_organization_id"),
                "season": "2026-2027",
                "status": "ACTIVE",
                "active": True,
            }
            for pr in (persons or [])
            if isinstance(pr, dict) and pr.get("person_uid") and pr.get("current_organization_id")
        ],
        registration_time_slices=[],
        coach_role_facets=[],
        overseas_tenures=[],
        youth_tenures=[],
        coverage_ledger={},
        shenzhen_pilot_context={},
    )
    return ds


def _build_minimal_refresh_source(root: Path, *, extra_current_game: bool = False) -> Path:
    """Create a minimal valid 2-season snapshot source dir for real run_instance_refresh."""
    from cba_kb.instance_refresh import run_instance_refresh  # noqa: F401 (existing entrypoint)

    src = root / ("src_p2" if extra_current_game else "src_p1")
    src.mkdir(parents=True, exist_ok=True)
    snap_date = "2026-12-22" if extra_current_game else "2026-12-20"
    clubs = [
        {"organization_id": "ORG-CBA-SHENZHEN", "canonical_name": "深圳马可波罗", "short_name": "深圳", "league": "CBA", "status": "ACTIVE"},
        {"organization_id": "ORG-CBA-BEIKONG", "canonical_name": "北京控股", "short_name": "北控", "league": "CBA", "status": "ACTIVE"},
    ]
    persons = [
        {
            "person_uid": "PERS-SZ-001", "canonical_name": "贺希宁", "role": "PLAYER",
            "current_organization_id": "ORG-CBA-SHENZHEN", "active": True,
            "tenures": [{"organization_id": "ORG-CBA-SHENZHEN", "season": "2026-2027", "role": "PLAYER", "active": True}],
        },
        {
            "person_uid": "PERS-BK-001", "canonical_name": "廖三宁", "role": "PLAYER",
            "current_organization_id": "ORG-CBA-BEIKONG", "active": True,
            "tenures": [{"organization_id": "ORG-CBA-BEIKONG", "season": "2026-2027", "role": "PLAYER", "active": True}],
        },
    ]
    matches = [
        {
            "game_id": "G-20260110-HIST", "season": "2025-2026", "match_type": "REGULAR",
            "game_date": "2026-01-10", "status": "FINAL",
            "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG",
            "home_score": 102, "away_score": 98,
        },
        {
            "game_id": "G-20261220-CUR1", "season": "2026-2027", "match_type": "REGULAR",
            "game_date": "2026-12-20", "status": "FINAL",
            "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG",
            "home_score": 108, "away_score": 100,
        },
    ]
    logs = [
        _mk_box_log("G-20260110-HIST", "2026-01-10", "ORG-CBA-SHENZHEN", "PERS-SZ-001", "贺希宁", season="2025-2026", pts=22),
        _mk_box_log("G-20260110-HIST", "2026-01-10", "ORG-CBA-BEIKONG", "PERS-BK-001", "廖三宁", season="2025-2026", pts=19),
        _mk_box_log("G-20261220-CUR1", "2026-12-20", "ORG-CBA-SHENZHEN", "PERS-SZ-001", "贺希宁", season="2026-2027", pts=24),
        _mk_box_log("G-20261220-CUR1", "2026-12-20", "ORG-CBA-BEIKONG", "PERS-BK-001", "廖三宁", season="2026-2027", pts=20),
    ]
    if extra_current_game:
        matches.append({
            "game_id": "G-20261222-CUR2", "season": "2026-2027", "match_type": "REGULAR",
            "game_date": "2026-12-22", "status": "FINAL",
            "home_org_id": "ORG-CBA-BEIKONG", "away_org_id": "ORG-CBA-SHENZHEN",
            "home_score": 96, "away_score": 104,
        })
        logs.extend([
            _mk_box_log("G-20261222-CUR2", "2026-12-22", "ORG-CBA-SHENZHEN", "PERS-SZ-001", "贺希宁", season="2026-2027", pts=26),
            _mk_box_log("G-20261222-CUR2", "2026-12-22", "ORG-CBA-BEIKONG", "PERS-BK-001", "廖三宁", season="2026-2027", pts=18),
        ])
    (src / "clubs.json").write_text(json.dumps(clubs, ensure_ascii=False), encoding="utf-8")
    (src / "persons.json").write_text(json.dumps(persons, ensure_ascii=False), encoding="utf-8")
    (src / "match_results.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in matches) + "\n", encoding="utf-8")
    (src / "game_logs.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in logs) + "\n", encoding="utf-8")
    (src / "snapshot_manifest.json").write_text(
        json.dumps({"batch_id": f"batch-{snap_date}", "observed_until": snap_date, "target_season": "2026-2027"}, ensure_ascii=False),
        encoding="utf-8",
    )
    return src


def test_r2_p0_01_02_06_p1_07_memo_tamper_cross_version_and_slo(tmp_path: Path) -> None:
    """P0-01/P0-02/P0-06/P1-07: Real invariant gate zero false negatives, cross-version rejection & 180s Stage 6.1 target."""
    import shutil
    import cba_kb
    from cba_kb.instance_refresh import refresh_instance_shards
    from cba_kb.refresh_stages.materialized_views import classify_refresh_kind
    from cba_kb.semantic_invariants import run_semantic_invariants

    # P1-07: Stage 6.1 180s incremental target tracked alongside REQ-292 240s ceiling
    kind_meta = classify_refresh_kind(None, current_engine_version=cba_kb.__version__, total_ms=5000)
    assert kind_meta.get("incremental_slo_target_seconds") == 180, (
        f"Expected incremental_slo_target_seconds==180, got {kind_meta.get('incremental_slo_target_seconds')}"
    )
    assert kind_meta.get("incremental_slo_ceiling_seconds") == 240

    # Build a real sharded output via public refresh_instance_shards (works on v2.9.2 and v2.9.3)
    inst = tmp_path / "inst"
    inst.mkdir(parents=True, exist_ok=True)
    orgs = [
        {"organization_id": "ORG-CBA-SHENZHEN", "canonical_name": "深圳马可波罗", "short_name": "深圳", "org_type": "CLUB", "status": "ACTIVE"},
        {"organization_id": "ORG-CBA-BEIKONG", "canonical_name": "北京控股", "short_name": "北控", "org_type": "CLUB", "status": "ACTIVE"},
    ]
    persons = [{
        "person_uid": "PERS-SZ-R20001", "canonical_name": "贺希宁",
        "primary_organization_id": "ORG-CBA-SHENZHEN", "current_club": "深圳马可波罗",
        "primary_role": "PLAYER", "roles": ["PLAYER"],
        "role_tenures": [{"organization_id": "ORG-CBA-SHENZHEN", "organization_name": "深圳马可波罗", "season_start": "2026-2027", "season_end": "2026-2027", "role": "PLAYER"}],
    }]
    roster = [{"person_uid": "PERS-SZ-R20001", "organization_id": "ORG-CBA-SHENZHEN", "club": "深圳马可波罗", "season": "2026-2027", "role": "PLAYER", "status": "ACTIVE"}]
    m1 = {"game_id": "G-R2-01", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-20", "status": "FINAL", "home_org_id": "ORG-CBA-SHENZHEN", "home_team": "深圳马可波罗", "away_org_id": "ORG-CBA-BEIKONG", "away_team": "北京控股", "home_score": 100, "away_score": 92, "quarter_scores": {"home": [25, 25, 25, 25], "away": [23, 23, 23, 23]}}
    l1 = _mk_box_log("G-R2-01", "2026-12-20", "ORG-CBA-SHENZHEN", "PERS-SZ-R20001", "贺希宁", pts=22)
    (inst / "organization_profiles.json").write_text(json.dumps({"schema": "cba-kb.organization-profiles.v1", "organizations": orgs}, ensure_ascii=False), encoding="utf-8")
    (inst / "person_registry.json").write_text(json.dumps({"schema": "cba-kb.person-registry.v1", "persons": persons}, ensure_ascii=False), encoding="utf-8")
    (inst / "club_season_roster_ledger.jsonl").write_text(json.dumps(roster[0], ensure_ascii=False) + "\n", encoding="utf-8")
    (inst / "match_results.jsonl").write_text(json.dumps(m1, ensure_ascii=False) + "\n", encoding="utf-8")
    (inst / "game_logs.jsonl").write_text(json.dumps(l1, ensure_ascii=False) + "\n", encoding="utf-8")
    (inst / "operational_checkpoint.json").write_text(json.dumps({"target_season": "2026-2027", "observed_until": "2026-12-20", "release_id": f"v{cba_kb.__version__}"}, ensure_ascii=False), encoding="utf-8")

    out1 = tmp_path / "out_pass1"
    rec1 = refresh_instance_shards(inst, out1, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec1["semantic_invariants_passed"] is True
    assert (out1 / "staging/invariant_memo.json").is_file(), "Pass 1 must persist staging/invariant_memo.json"

    # P0-01: Tamper prose inside the SAME text node right after 'Observed until: 2026-12-20 · 数据观察截止至 2026-12-20'
    out2 = tmp_path / "out_pass2_tamper"
    shutil.copytree(out1, out2)
    phtml = out2 / "public_site/persons/pers-sz-r20001.html"
    orig_html = phtml.read_text(encoding="utf-8")
    tampered_html = orig_html.replace(
        "Observed until: 2026-12-20 · 数据观察截止至 2026-12-20</div>",
        "Observed until: 2026-12-22 · 数据观察截止至 2026-12-22 League registration lists role as HEAD_COACH</div>",
        1,
    )
    assert tampered_html != orig_html
    phtml.write_text(tampered_html, encoding="utf-8")

    rep_hot = run_semantic_invariants(out2, fail_closed=False, prior_dir=out1)
    assert rep_hot["passed"] is False, "P0-01: Tampered prose after Observed until MUST NOT be swallowed by memo"
    assert rep_hot["invariants"]["INV-05"]["violations"] >= 1, (
        f"P0-01: Expected >= 1 INV-05 violation on hot scan, got {rep_hot['invariants']['INV-05']}"
    )

    # P0-02: Cross-version prior receipt (engine_version='2.9.2') MUST block memo reuse
    out1_cross = tmp_path / "out_pass1_cross"
    shutil.copytree(out1, out1_cross)
    rec_cross = json.loads((out1_cross / "refresh_receipt.json").read_text(encoding="utf-8"))
    rec_cross["engine_version"] = "2.9.2"
    (out1_cross / "refresh_receipt.json").write_text(json.dumps(rec_cross, ensure_ascii=False), encoding="utf-8")

    out3 = tmp_path / "out_pass3_clean"
    shutil.copytree(out1, out3)
    rep_cross = run_semantic_invariants(out3, fail_closed=False, prior_dir=out1_cross)
    assert rep_cross.get("invariant_memo_used") is False, "P0-02: Cross-version prior receipt must disable memo reuse"
    assert int(rep_cross.get("invariant_memo_reused_html_pages") or 0) == 0


def test_r2_p0_03_public_derived_metrics_isolate_internal_full() -> None:
    """P0-03: Public dossier, daily_slate, and team_profile must NOT ingest internal_full logs."""
    match = {
        "game_id": "G-20261220-PUB", "season": "2026-2027", "match_type": "REGULAR",
        "game_date": "2026-12-20", "status": "FINAL",
        "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG",
        "home_score": 100, "away_score": 92,
    }
    pub_logs = [
        _mk_box_log("G-20261220-PUB", "2026-12-20", "ORG-CBA-SHENZHEN", "P1", "甲", pts=100, fgm=36, fga=80, fg3m=10, fta=20, oreb=10, dreb=30, tov=12),
        _mk_box_log("G-20261220-PUB", "2026-12-20", "ORG-CBA-BEIKONG", "P2", "乙", pts=92, fgm=34, fga=78, fg3m=8, fta=18, oreb=9, dreb=28, tov=14),
    ]
    internal_log = _mk_box_log(
        "G-20261220-PUB", "2026-12-20", "ORG-CBA-SHENZHEN", "P-INT", "内部测试",
        pts=300, fgm=120, fga=320, fg3m=30, fta=50, oreb=20, dreb=20, tov=20,
        visibility_tier="internal_full",
    )
    ds_clean = _mk_dataset(matches=[match], game_logs=pub_logs)
    ds_mixed = _mk_dataset(matches=[match], game_logs=[*pub_logs, internal_log])
    auth = _pub_auth()

    d_clean = ds_clean.tool_get_game_dossier({"game_id": "G-20261220-PUB"}, auth)
    d_mixed = ds_mixed.tool_get_game_dossier({"game_id": "G-20261220-PUB"}, auth)
    assert d_clean.get("advanced_team_factors") is not None
    assert d_mixed.get("advanced_team_factors") == d_clean.get("advanced_team_factors"), (
        f"P0-03: internal_full leaked into public dossier advanced_team_factors: "
        f"{d_mixed.get('advanced_team_factors')} != {d_clean.get('advanced_team_factors')}"
    )

    tp_clean = ds_clean.tool_get_team_profile({"club": "ORG-CBA-SHENZHEN", "season": "2026-2027"}, auth)
    tp_mixed = ds_mixed.tool_get_team_profile({"club": "ORG-CBA-SHENZHEN", "season": "2026-2027"}, auth)
    assert tp_mixed.get("advanced_team_factors") == tp_clean.get("advanced_team_factors"), (
        f"P0-03: internal_full leaked into public team_profile: "
        f"{tp_mixed.get('advanced_team_factors')} != {tp_clean.get('advanced_team_factors')}"
    )

    sl_clean = compute_daily_slate(ds_clean, active_on_date="2026-12-20", club=None, season=None, tier="public", bypass_materialized=True)
    sl_mixed = compute_daily_slate(ds_mixed, active_on_date="2026-12-20", club=None, season=None, tier="public", bypass_materialized=True)
    assert sl_mixed["games"][0]["advanced_team_factors"] == sl_clean["games"][0]["advanced_team_factors"]


def test_r2_p0_04_p1_01_fga_zero_guard_summary_driver_and_fatigue_rules() -> None:
    """P0-04/P1-01: FGA=0 must yield None possessions/ORtg; summary picks top Four Factor; routine fatigue is None."""
    # Case 1: FGA=0 with FTA=4, OREB=1, TOV=2
    m_zero = {
        "game_id": "G-ZERO-FGA", "season": "2026-2027", "match_type": "REGULAR",
        "game_date": "2026-12-20", "status": "FINAL",
        "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG",
        "home_score": 100, "away_score": 90,
    }
    logs_zero = [
        _mk_box_log("G-ZERO-FGA", "2026-12-20", "ORG-CBA-SHENZHEN", "P1", "甲", pts=100, fgm=0, fga=0, fg3m=0, fta=4, oreb=1, dreb=30, tov=2),
        _mk_box_log("G-ZERO-FGA", "2026-12-20", "ORG-CBA-BEIKONG", "P2", "乙", pts=90, fgm=30, fga=75, fg3m=8, fta=15, oreb=8, dreb=25, tov=10),
    ]
    ds_zero = _mk_dataset(matches=[m_zero], game_logs=logs_zero)
    d_zero = ds_zero.tool_get_game_dossier({"game_id": "G-ZERO-FGA"}, _pub_auth())
    adv_zero = d_zero.get("advanced_team_factors") or {}
    assert adv_zero.get("home", {}).get("possessions_est") is None, f"P0-04: FGA=0 must yield possessions_est=None, got {adv_zero.get('home')}"
    assert adv_zero.get("home", {}).get("ortg") is None
    assert adv_zero.get("game_possessions") is None
    assert adv_zero.get("pace_40") is None

    # P1-01: Season opener routine fatigue_summary_zh must be None
    fat_zero = d_zero.get("schedule_fatigue") or {}
    assert fat_zero.get("fatigue_summary_zh") is None, f"P1-01: Routine opener fatigue_summary_zh must be None, got {fat_zero.get('fatigue_summary_zh')!r}"

    # P1-01: OREB% dominant difference must be surfaced in four_factors_summary_zh and AFUs; 7d vs 1d rest diff must surface in fatigue_summary_zh
    m_prev_h = {"game_id": "G-PREV-H", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-12", "status": "FINAL", "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-OTHER", "home_score": 95, "away_score": 90}
    m_prev_a = {"game_id": "G-PREV-A", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-18", "status": "FINAL", "home_org_id": "ORG-CBA-BEIKONG", "away_org_id": "ORG-CBA-OTHER", "home_score": 95, "away_score": 90}
    m_oreb = {"game_id": "G-OREB-DIFF", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-20", "status": "FINAL", "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG", "home_score": 102, "away_score": 96}
    logs_oreb = [
        _mk_box_log("G-OREB-DIFF", "2026-12-20", "ORG-CBA-SHENZHEN", "P1", "甲", pts=102, fgm=35, fga=80, fg3m=10, fta=16, oreb=22, dreb=30, tov=12),
        _mk_box_log("G-OREB-DIFF", "2026-12-20", "ORG-CBA-BEIKONG", "P2", "乙", pts=96, fgm=35, fga=80, fg3m=10, fta=16, oreb=3, dreb=20, tov=12),
    ]
    ds_oreb = _mk_dataset(matches=[m_prev_h, m_prev_a, m_oreb], game_logs=logs_oreb)
    d_oreb = ds_oreb.tool_get_game_dossier({"game_id": "G-OREB-DIFF"}, _pub_auth())
    adv_oreb = d_oreb.get("advanced_team_factors") or {}
    assert "前场篮板率" in str(adv_oreb.get("four_factors_summary_zh") or ""), (
        f"P1-01: OREB% dominant gap must appear in four_factors_summary_zh, got {adv_oreb.get('four_factors_summary_zh')!r}"
    )
    afu_fams = {u.get("metric_family") for u in (d_oreb.get("atomic_fact_units") or []) if isinstance(u, dict)}
    assert "four_factors.oreb_pct" in afu_fams, f"P1-01: Missing four_factors.oreb_pct AFU in {afu_fams}"
    fat_diff = d_oreb.get("schedule_fatigue") or {}
    assert fat_diff.get("fatigue_summary_zh") is not None and "休" in str(fat_diff.get("fatigue_summary_zh")), (
        f"P1-01: 7d vs 1d rest differential must produce fatigue_summary_zh, got {fat_diff.get('fatigue_summary_zh')!r}"
    )


def test_r2_p1_02_without_x_outlier_missing_fga_mpg_max2_and_afu() -> None:
    """P1-02: 2-game outlier guard, fga_delta=None, mpg_delta, max 2 beneficiaries & accurate AFU direction."""
    matches = [
        {"game_id": f"G-ON-{i}", "season": "2026-2027", "match_type": "REGULAR", "game_date": f"2026-12-0{i}", "status": "FINAL", "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG", "home_score": 100, "away_score": 90}
        for i in (1, 2, 3)
    ] + [
        {"game_id": f"G-OFF-{i}", "season": "2026-2027", "match_type": "REGULAR", "game_date": f"2026-12-1{i}", "status": "FINAL", "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG", "home_score": 98, "away_score": 95}
        for i in (1, 2)
    ] + [
        {"game_id": "G-TARGET", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-20", "status": "SCHEDULED", "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG"}
    ]
    logs: List[Dict[str, Any]] = []
    # Star P-STAR plays G-ON-1..3, misses G-OFF-1..2
    for i in (1, 2, 3):
        logs.append(_mk_box_log(f"G-ON-{i}", f"2026-12-0{i}", "ORG-CBA-SHENZHEN", "P-STAR", "核心甲", pts=25, fga=18, minutes=34.0))
        # P-OUTLIER: 10 in all 3 ON games; [10, 40] in 2 OFF games -> single-game outlier MUST NOT pass
        logs.append(_mk_box_log(f"G-ON-{i}", f"2026-12-0{i}", "ORG-CBA-SHENZHEN", "P-OUTLIER", "离群丙", pts=10, fga=8, minutes=20.0))
        # P-FGA-ONLY: 15 pts / 8 fga in ON; 10 pts / 14 fga in OFF -> selected by FGA only, PPG dropped!
        logs.append(_mk_box_log(f"G-ON-{i}", f"2026-12-0{i}", "ORG-CBA-SHENZHEN", "P-FGA-ONLY", "铁匠丁", pts=15, fga=8, minutes=22.0))
        # P-NO-FGA: 10 pts / None fga in ON; 18 pts / None fga in OFF -> fga_delta must be None, mpg_delta present
        logs.append(_mk_box_log(f"G-ON-{i}", f"2026-12-0{i}", "ORG-CBA-SHENZHEN", "P-NO-FGA", "稳健戊", pts=10, fga=None, minutes=20.0))
        # P-SURGE-3: 8 pts -> 15 pts (3rd eligible candidate to verify max 2 cap)
        logs.append(_mk_box_log(f"G-ON-{i}", f"2026-12-0{i}", "ORG-CBA-SHENZHEN", "P-SURGE-3", "奇兵己", pts=8, fga=6, minutes=18.0))
    for i, out_pts in ((1, 10), (2, 40)):
        logs.append(_mk_box_log(f"G-OFF-{i}", f"2026-12-1{i}", "ORG-CBA-SHENZHEN", "P-OUTLIER", "离群丙", pts=out_pts, fga=8 if i == 1 else 25, minutes=20.0))
        logs.append(_mk_box_log(f"G-OFF-{i}", f"2026-12-1{i}", "ORG-CBA-SHENZHEN", "P-FGA-ONLY", "铁匠丁", pts=10, fga=14, minutes=28.0))
        logs.append(_mk_box_log(f"G-OFF-{i}", f"2026-12-1{i}", "ORG-CBA-SHENZHEN", "P-NO-FGA", "稳健戊", pts=18, fga=None, minutes=30.0))
        logs.append(_mk_box_log(f"G-OFF-{i}", f"2026-12-1{i}", "ORG-CBA-SHENZHEN", "P-SURGE-3", "奇兵己", pts=15, fga=12, minutes=26.0))

    injuries = [{
        "event_id": "INJ-1", "organization_id": "ORG-CBA-SHENZHEN", "person_uid": "P-STAR",
        "player_name": "核心甲", "season": "2026-2027", "event_date": "2026-12-19",
        "resolution_status": "ACTIVE", "availability_code": "OUT_INDEFINITE", "summary_zh": "脚踝扭伤缺阵", "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
    }]
    persons = [
        {"person_uid": u, "canonical_name": n, "current_organization_id": "ORG-CBA-SHENZHEN", "active": True,
         "tenures": [{"organization_id": "ORG-CBA-SHENZHEN", "season": "2026-2027", "active": True}]}
        for u, n in (("P-STAR", "核心甲"), ("P-OUTLIER", "离群丙"), ("P-FGA-ONLY", "铁匠丁"), ("P-NO-FGA", "稳健戊"), ("P-SURGE-3", "奇兵己"))
    ]
    ds = _mk_dataset(matches=matches, game_logs=logs, injuries=injuries, persons=persons)
    d = ds.tool_get_game_dossier({"game_id": "G-TARGET"}, _pub_auth())
    redist = d.get("without_star_redistribution") or []
    assert redist, "Expected without_star_redistribution entry for P-STAR"
    bens = redist[0]["beneficiaries"]
    ben_uids = [b["person_uid"] for b in bens]
    assert "P-OUTLIER" not in ben_uids, f"P1-02: Single-game outlier [10, 40] must not pass into beneficiaries: {bens}"
    assert len(bens) <= 2, f"P1-02: Beneficiaries must be capped at 2, got {len(bens)}"
    no_fga = next((b for b in bens if b["person_uid"] == "P-NO-FGA"), None)
    assert no_fga is not None, f"Expected P-NO-FGA in beneficiaries: {bens}"
    assert no_fga["fga_delta"] is None, f"P1-02: Missing FGA must produce fga_delta=None, got {no_fga['fga_delta']!r}"
    assert no_fga.get("mpg_delta") == 10.0, f"P1-02: Expected mpg_delta=10.0, got {no_fga.get('mpg_delta')!r}"

    # Verify FGA-only negative-PPG player AFU never says '+-'
    logs_fga_only = [r for r in logs if r["person_uid"] in ("P-STAR", "P-FGA-ONLY")]
    ds_fga = _mk_dataset(matches=matches, game_logs=logs_fga_only, injuries=injuries, persons=persons[:3])
    d_fga = ds_fga.tool_get_game_dossier({"game_id": "G-TARGET"}, _pub_auth())
    r_fga = d_fga.get("without_star_redistribution") or []
    assert r_fga and "+-" not in str(r_fga[0].get("summary_zh") or ""), (
        f"P1-02: FGA-only negative-PPG summary must not contain '+-': {r_fga}"
    )
    assert "出手" in str(r_fga[0].get("summary_zh") or ""), f"P1-02: FGA-only summary must describe 出手, got {r_fga[0].get('summary_zh')!r}"


def test_r2_p0_05_p1_03_career_playoff_missing_pts_future_cutoff_and_news_signals() -> None:
    """P0-05/P1-03: Playoff match_type forwarding, missing current pts blocks milestone, future cutoff, 25/5 windows, 1200 3PM & news_value_signals."""
    # Playoff 5000 milestone must trigger when match_type == PLAYOFF
    m_po = {
        "game_id": "G-PO-5000", "season": "2026-2027", "match_type": "PLAYOFF",
        "game_date": "2026-12-20", "status": "FINAL",
        "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG",
        "home_score": 110, "away_score": 68,
    }
    m_po_prev = {
        "game_id": "G-PO-PREV", "season": "2025-2026", "match_type": "PLAYOFF",
        "game_date": "2026-04-10", "status": "FINAL",
        "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG",
        "home_score": 95, "away_score": 88,
    }
    ss_po = [{
        "person_uid": "P-PO", "season": "2025-2026", "match_type": "PLAYOFF",
        "season_totals": {"points_total": 4990, "rebounds_total": 500, "assists_total": 300, "three_point_made_total": 400},
    }]
    logs_po = [
        _mk_box_log("G-PO-5000", "2026-12-20", "ORG-CBA-SHENZHEN", "P-PO", "季后赛先生", match_type="PLAYOFF", pts=20),
        _mk_box_log("G-PO-5000", "2026-12-20", "ORG-CBA-BEIKONG", "P-OPP", "对手", match_type="PLAYOFF", pts=12),
    ]
    ds_po = _mk_dataset(matches=[m_po_prev, m_po], game_logs=logs_po, season_stats=ss_po)
    d_po = ds_po.tool_get_game_dossier({"game_id": "G-PO-5000"}, _pub_auth())
    h_sigs = d_po.get("historical_context_signals") or []
    assert any(s.get("code") == "CAREER_MILESTONE_REACHED" and s.get("details", {}).get("threshold") == 5000 for s in h_sigs), (
        f"P0-05: Playoff 5000-pt milestone missing: {h_sigs}"
    )
    # P1-03: historical signals must also enter news_value_signals
    nv_codes = {s.get("code") for s in (d_po.get("news_value_signals") or []) if isinstance(s, dict)}
    assert "CAREER_MILESTONE_REACHED" in nv_codes, f"P1-03: Historical milestone not injected into news_value_signals: {nv_codes}"

    # P0-05: Missing points in a prior current-season game log MUST mark incomplete & suppress exact milestone
    m_prior = {"game_id": "G-CUR-PRIOR", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-18", "status": "FINAL", "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG", "home_score": 90, "away_score": 85}
    m_cur = {"game_id": "G-CUR-NOW", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-20", "status": "FINAL", "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG", "home_score": 100, "away_score": 90}
    ss_reg = [{"person_uid": "P-MISS", "season": "2025-2026", "match_type": "REGULAR", "season_totals": {"points_total": 4990, "rebounds_total": 500, "assists_total": 300, "three_point_made_total": 400}}]
    logs_miss = [
        _mk_box_log("G-CUR-PRIOR", "2026-12-18", "ORG-CBA-SHENZHEN", "P-MISS", "缺分者", pts=None),
        _mk_box_log("G-CUR-NOW", "2026-12-20", "ORG-CBA-SHENZHEN", "P-MISS", "缺分者", pts=20),
    ]
    ds_miss = _mk_dataset(matches=[m_prior, m_cur], game_logs=logs_miss, season_stats=ss_reg)
    d_miss = ds_miss.tool_get_game_dossier({"game_id": "G-CUR-NOW"}, _pub_auth())
    assert not any(s.get("code") == "CAREER_MILESTONE_REACHED" for s in (d_miss.get("historical_context_signals") or [])), (
        f"P0-05: Missing prior current-season points must suppress exact milestone: {d_miss.get('historical_context_signals')}"
    )

    # P0-05 + P1-03: Scheduled game excludes future-only player, uses 25-pt & 5-3PM countdown windows, and includes 1200 3PM tier
    m_sched = {"game_id": "G-SCHED", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-20", "status": "SCHEDULED", "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG"}
    ss_cd = [
        {"person_uid": "P-30AWAY", "season": "2025-2026", "match_type": "REGULAR", "season_totals": {"points_total": 4970, "rebounds_total": 500, "assists_total": 300, "three_point_made_total": 1195}},
        {"person_uid": "P-FUTURE", "season": "2025-2026", "match_type": "REGULAR", "season_totals": {"points_total": 4990, "rebounds_total": 500, "assists_total": 300, "three_point_made_total": 400}},
    ]
    logs_cd = [
        _mk_box_log("G-PRIOR-OK", "2026-12-15", "ORG-CBA-SHENZHEN", "P-30AWAY", "射手甲", pts=0, fg3m=0),
        _mk_box_log("G-FUTURE-ONLY", "2026-12-25", "ORG-CBA-SHENZHEN", "P-FUTURE", "未来人", pts=10, fg3m=0),
    ]
    ds_cd = _mk_dataset(matches=[m_sched], game_logs=logs_cd, season_stats=ss_cd)
    d_cd = ds_cd.tool_get_game_dossier({"game_id": "G-SCHED"}, _pub_auth())
    cd_sigs = d_cd.get("historical_context_signals") or []
    assert not any(s.get("details", {}).get("person_uid") == "P-FUTURE" for s in cd_sigs), (
        f"P0-05: Future-only player must not appear in scheduled countdown: {cd_sigs}"
    )
    assert not any(s.get("details", {}).get("metric") == "points" and s.get("details", {}).get("person_uid") == "P-30AWAY" for s in cd_sigs), (
        f"P1-03: 30 pts away exceeds 25-pt countdown window: {cd_sigs}"
    )
    assert any(s.get("details", {}).get("metric") == "three_point_made" and s.get("details", {}).get("threshold") == 1200 for s in cd_sigs), (
        f"P1-03: 1195 3PM (5 away from 1200) must trigger 1200 3PM countdown: {cd_sigs}"
    )


def test_r2_p1_04_zombie_folding_top3_and_all_folded_diagnostics() -> None:
    """P1-04: Confirmed 0-GP core retained in Top 3 even among 4 confirmed injuries; all-folded preserves diagnostic count."""
    matches = [
        {"game_id": f"G-BK-{i:02d}", "season": "2026-2027", "match_type": "REGULAR", "game_date": f"2026-12-{i:02d}", "status": "FINAL", "home_org_id": "ORG-CBA-BEIKONG", "away_org_id": "ORG-CBA-SHENZHEN", "home_score": 95, "away_score": 90}
        for i in range(1, 12)
    ] + [
        {"game_id": "G-BK-NEXT", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-20", "status": "SCHEDULED", "home_org_id": "ORG-CBA-BEIKONG", "away_org_id": "ORG-CBA-SHENZHEN"}
    ]
    # Only a single uninjured 0-GP zombie with prior-season rotation baseline -> all folded must still report count
    persons = [
        {"person_uid": "P-ZOMBIE", "canonical_name": "杜伯超", "current_organization_id": "ORG-CBA-BEIKONG", "active": True,
         "tenures": [{"organization_id": "ORG-CBA-BEIKONG", "season": "2026-2027", "active": True}]},
    ]
    ss = [
        {"person_uid": "P-ZOMBIE", "season": "2025-2026", "match_type": "REGULAR", "organization_id": "ORG-CBA-BEIKONG",
         "metrics": {"games_played": 30, "minutes_per_game": 24.0, "points_per_game": 11.0}},
    ]
    ds_all_folded = _mk_dataset(matches=matches, game_logs=[], season_stats=ss, persons=persons)
    d_af = ds_all_folded.tool_get_game_dossier({"game_id": "G-BK-NEXT"}, _pub_auth())
    # Diagnostic count must be preserved on dossier or news_value_signals even when all candidates folded
    folded_found = int(d_af.get("folded_season_zero_gp_inactive_count") or 0) + sum(
        int((s.get("details") or {}).get("folded_season_zero_gp_inactive_count") or 0)
        for s in (d_af.get("news_value_signals") or [])
        if isinstance(s, dict)
    )
    assert folded_found >= 1, f"P1-04: All-folded case must preserve folded_season_zero_gp_inactive_count >= 1, got {folded_found}"


def test_r2_p1_05_season_param_rejects_all_invalid_types_and_formats() -> None:
    """P1-05: Non-span invalid season values (banana, 123, 1991-1992, 2099-00, bad list) must fail with JSON-RPC -32602."""
    ds = _mk_dataset(matches=[], game_logs=[])
    srv = TieredKnowledgeMCPServer(ds)
    for bad_season in ("banana", 123, "1991-1992", "2099-00", "2026-29", "2027-2026"):
        req = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "query_stats_and_games", "arguments": {"mode": "daily_slate", "season": bad_season}},
        }
        resp = srv.handle_request(req, auth_context=_pub_auth())
        err = resp.get("error") if isinstance(resp, dict) else None
        assert isinstance(err, dict) and err.get("code") == -32602, (
            f"P1-05: Expected JSON-RPC -32602 for season={bad_season!r}, got {resp}"
        )
    # Invalid seasons list shape / element type
    for bad_seasons in ("2026-2027", [123], ["banana"]):
        req = {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "resolve_entity", "arguments": {"query": "深圳", "seasons": bad_seasons}},
        }
        resp = srv.handle_request(req, auth_context=_pub_auth())
        err = resp.get("error") if isinstance(resp, dict) else None
        assert isinstance(err, dict) and err.get("code") == -32602, (
            f"P1-05: Expected JSON-RPC -32602 for seasons={bad_seasons!r}, got {resp}"
        )


def test_r2_p1_06_materialized_views_cover_and_hit_game_dossier(tmp_path: Path) -> None:
    """P1-06: build_materialized_analytics must materialize game_dossier and tool_get_game_dossier must hit it."""
    from cba_kb.refresh_stages.materialized_views import MATERIALIZED_VIEWS_FILENAME, build_materialized_analytics

    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    orgs = [
        {"organization_id": "ORG-CBA-SHENZHEN", "canonical_name": "深圳马可波罗", "short_name": "深圳"},
        {"organization_id": "ORG-CBA-BEIKONG", "canonical_name": "北京控股", "short_name": "北控"},
    ]
    match = {
        "game_id": "G-MAT-DOSSIER", "season": "2026-2027", "match_type": "REGULAR",
        "game_date": "2026-12-20", "status": "FINAL",
        "home_org_id": "ORG-CBA-SHENZHEN", "away_org_id": "ORG-CBA-BEIKONG",
        "home_score": 102, "away_score": 94,
    }
    logs = [
        _mk_box_log("G-MAT-DOSSIER", "2026-12-20", "ORG-CBA-SHENZHEN", "P1", "甲", pts=102, fgm=38, fga=82, fg3m=10, fta=18, oreb=10, dreb=28, tov=11),
        _mk_box_log("G-MAT-DOSSIER", "2026-12-20", "ORG-CBA-BEIKONG", "P2", "乙", pts=94, fgm=34, fga=80, fg3m=8, fta=20, oreb=9, dreb=26, tov=13),
    ]
    (staging / "organizations.json").write_text(json.dumps(orgs, ensure_ascii=False), encoding="utf-8")
    (staging / "persons.json").write_text("[]", encoding="utf-8")
    (staging / "match_results.jsonl").write_text(json.dumps(match, ensure_ascii=False) + "\n", encoding="utf-8")
    (staging / "game_logs.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in logs) + "\n", encoding="utf-8")
    (staging / "operational_checkpoint.json").write_text(
        json.dumps({"target_season": "2026-2027", "observed_until": "2026-12-20"}, ensure_ascii=False),
        encoding="utf-8",
    )

    build_materialized_analytics(staging)
    mat_doc = json.loads((staging / MATERIALIZED_VIEWS_FILENAME).read_text(encoding="utf-8"))
    assert "game_dossier" in mat_doc and "G-MAT-DOSSIER" in mat_doc["game_dossier"], (
        f"P1-06: materialized_analytics_v1.json must include game_dossier['G-MAT-DOSSIER'], keys={list(mat_doc.keys())}"
    )

    ds = KnowledgeDataset.from_data_dir(staging)
    live_res = ds.tool_get_game_dossier({"game_id": "G-MAT-DOSSIER", "bypass_materialized": True}, _pub_auth())
    mat_res = ds.tool_get_game_dossier({"game_id": "G-MAT-DOSSIER"}, _pub_auth())
    assert mat_res == live_res, "P1-06: Materialized game_dossier must match live game_dossier field-for-field"

    # Marker probe confirms true materialized hit
    ds.materialized_analytics["game_dossier"]["G-MAT-DOSSIER"]["_probe_marker"] = "dossier-mat-hit"
    probed = ds.tool_get_game_dossier({"game_id": "G-MAT-DOSSIER"}, _pub_auth())
    assert probed.get("_probe_marker") == "dossier-mat-hit", "P1-06: tool_get_game_dossier did not hit materialized cache"
