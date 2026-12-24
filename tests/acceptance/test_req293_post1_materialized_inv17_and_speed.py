"""Regression tests for Hotfix v2.9.3.post1 (INV-17 materialized envelopes & Four Factors pre-index)."""
from __future__ import annotations

import json
import tarfile
from pathlib import Path
from typing import Any, Dict

from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.four_factors_and_historical_context import compute_team_season_advanced_factors


def _mk_box_log(
    gid: str,
    gdate: str,
    oid: str,
    uid: str,
    name: str,
    *,
    season: str = "2026-2027",
    pts: int = 20,
    reb: int = 5,
    ast: int = 4,
    fgm: int = 8,
    fga: int = 15,
    fg3m: int = 2,
    fta: int = 4,
    oreb: int = 2,
    dreb: int = 3,
    tov: int = 2,
    minutes: float = 30.0,
) -> Dict[str, Any]:
    return {
        "game_id": gid,
        "game_date": gdate,
        "season": season,
        "match_type": "REGULAR",
        "organization_id": oid,
        "person_uid": uid,
        "player_name": name,
        "status": "FINAL",
        "visibility": "public_safe",
        "visibility_tier": "public",
        "metrics": {
            "points": pts,
            "rebounds": reb,
            "assists": ast,
            "field_goals_made": fgm,
            "field_goals_attempted": fga,
            "three_point_made": fg3m,
            "three_point_attempted": max(5, fg3m * 2),
            "free_throws_made": 2,
            "free_throws_attempted": fta,
            "offensive_rebounds": oreb,
            "defensive_rebounds": dreb,
            "turnovers": tov,
            "minutes_played": minutes,
        },
    }


def test_materialized_game_dossier_filters_metadata_link_only_and_passes_inv17(tmp_path: Path) -> None:
    """INV-17: METADATA_LINK_ONLY & club_media items must NOT leak into shared_core materialized_analytics_v1.json."""
    inst = tmp_path / "inst"
    inst.mkdir(parents=True, exist_ok=True)
    orgs = [
        {"organization_id": "ORG-CBA-SHENZHEN", "canonical_name": "深圳马可波罗", "short_name": "深圳", "org_type": "CLUB", "status": "ACTIVE"},
        {"organization_id": "ORG-CBA-BEIKONG", "canonical_name": "北京控股", "short_name": "北控", "org_type": "CLUB", "status": "ACTIVE"},
    ]
    persons = [{
        "person_uid": "PERS-SZ-POST101",
        "canonical_name": "贺希宁",
        "primary_organization_id": "ORG-CBA-SHENZHEN",
        "current_club": "深圳马可波罗",
        "primary_role": "PLAYER",
        "roles": ["PLAYER"],
        "role_tenures": [{
            "organization_id": "ORG-CBA-SHENZHEN",
            "organization_name": "深圳马可波罗",
            "season_start": "2026-2027",
            "season_end": "2026-2027",
            "role": "PLAYER",
        }],
    }]
    roster = [{
        "person_uid": "PERS-SZ-POST101",
        "organization_id": "ORG-CBA-SHENZHEN",
        "club": "深圳马可波罗",
        "season": "2026-2027",
        "role": "PLAYER",
        "status": "ACTIVE",
    }]
    gid = "G-POST1-01"
    m1 = {
        "game_id": gid,
        "season": "2026-2027",
        "match_type": "REGULAR",
        "game_date": "2026-12-23",
        "status": "FINAL",
        "home_org_id": "ORG-CBA-SHENZHEN",
        "home_team": "深圳马可波罗",
        "away_org_id": "ORG-CBA-BEIKONG",
        "away_team": "北京控股",
        "home_score": 100,
        "away_score": 92,
        "quarter_scores": {"home": [25, 25, 25, 25], "away": [23, 23, 23, 23]},
    }
    l1 = _mk_box_log(gid, "2026-12-23", "ORG-CBA-SHENZHEN", "PERS-SZ-POST101", "贺希宁", pts=24)
    envelopes = [
        {
            "envelope_id": "env-media-meta-only-01",
            "source_channel": "media_rss",
            "source_id": "rss-test",
            "source_name": "Test RSS",
            "account_type": "media",
            "author_name": "Test Reporter",
            "published_at": "2026-12-23T14:30:00Z",
            "title": "深圳击败北控赛后报道",
            "short_excerpt": "深圳马可波罗主场战胜北京控股。",
            "source_url": "https://example.com/news/1",
            "explicit_game_id": gid,
            "mentioned_clubs": ["深圳", "北控"],
            "mentioned_persons": [],
            "sensitivity_domain": "public",
            "usage_rights_stage": "METADATA_LINK_ONLY",
            "epistemic_status": "CHRONICLER_REPORT",
            "rights": {
                "classification": "LINK_AND_SHORT_EXCERPT_ONLY",
                "public_export_allowed": True,
                "public_fulltext_allowed": False,
            },
        },
        {
            "envelope_id": "env-official-pub-quote-02",
            "source_channel": "official_site",
            "source_id": "cba-official",
            "source_name": "CBA官网",
            "account_type": "official_league",
            "author_name": "CBA",
            "published_at": "2026-12-23T14:35:00Z",
            "title": "官方赛报：深圳胜北控",
            "short_excerpt": "官方战报摘要。",
            "source_url": "https://www.cbaleague.com/news/2",
            "explicit_game_id": gid,
            "mentioned_clubs": ["深圳", "北控"],
            "mentioned_persons": [],
            "sensitivity_domain": "public",
            "visibility": "public_safe",
            "public_export_allowed": True,
            "usage_rights_stage": "PUBLIC_QUOTE_ALLOWED",
            "epistemic_status": "OFFICIAL_FACT",
            "rights": {"public_export_allowed": True},
        },
    ]
    social_posts = [
        {
            "post_id": "sp-club-media-01",
            "source_channel": "social",
            "account_type": "official_club",
            "author_name": "深圳新世纪官微",
            "published_at": "2026-12-23T14:40:00Z",
            "title": "主场赢球",
            "text": "深圳马可波罗主场赢球。",
            "source_url": "https://weibo.com/test/1",
            "explicit_game_id": gid,
            "mentioned_clubs": ["深圳"],
            "sensitivity_domain": "public",
            "visibility": "club_media",
        }
    ]
    (inst / "organization_profiles.json").write_text(
        json.dumps({"schema": "cba-kb.organization-profiles.v1", "organizations": orgs}, ensure_ascii=False),
        encoding="utf-8",
    )
    (inst / "person_registry.json").write_text(
        json.dumps({"schema": "cba-kb.person-registry.v1", "persons": persons}, ensure_ascii=False),
        encoding="utf-8",
    )
    (inst / "club_season_roster_ledger.jsonl").write_text(
        json.dumps(roster[0], ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (inst / "match_results.jsonl").write_text(json.dumps(m1, ensure_ascii=False) + "\n", encoding="utf-8")
    (inst / "game_logs.jsonl").write_text(json.dumps(l1, ensure_ascii=False) + "\n", encoding="utf-8")
    (inst / "content_envelopes.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in envelopes) + "\n",
        encoding="utf-8",
    )
    (inst / "social_posts.jsonl").write_text(
        json.dumps(social_posts[0], ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (inst / "operational_checkpoint.json").write_text(
        json.dumps({"target_season": "2026-2027", "observed_until": "2026-12-23", "release_id": "v2.9.3"}, ensure_ascii=False),
        encoding="utf-8",
    )

    out = tmp_path / "out"
    rec = refresh_instance_shards(inst, out, reject_synthetic_stubs=False, build_single_bundle=False)
    assert rec["semantic_invariants_passed"] is True
    assert int(rec["semantic_invariant_violations"]) == 0

    with tarfile.open(out / "shards" / "shared_core.tar.gz", "r:gz") as tf:
        mat_raw = tf.extractfile("materialized_analytics_v1.json")
        assert mat_raw is not None
        mat_doc = json.loads(mat_raw.read().decode("utf-8"))

    gd = mat_doc["game_dossier"][gid]
    linked_ids = {item.get("envelope_id") for item in gd.get("linked_content", [])}
    assert "env-official-pub-quote-02" in linked_ids
    assert "env-media-meta-only-01" not in linked_ids
    assert "sp-club-media-01" not in linked_ids


def test_team_season_advanced_factors_preindexed_matches_exact_values() -> None:
    """Verify pre-indexed compute_team_season_advanced_factors matches exact boxscore Four Factors."""
    matches = [
        {
            "game_id": "G1", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-10",
            "status": "FINAL", "home_org_id": "ORG-A", "away_org_id": "ORG-B", "home_score": 100, "away_score": 90,
            "visibility": "public_safe", "visibility_tier": "public",
        },
        {
            "game_id": "G2", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-12",
            "status": "FINAL", "home_org_id": "ORG-C", "away_org_id": "ORG-A", "home_score": 80, "away_score": 96,
            "visibility": "public_safe", "visibility_tier": "public",
        },
        {
            "game_id": "G3", "season": "2026-2027", "match_type": "REGULAR", "game_date": "2026-12-13",
            "status": "FINAL", "home_org_id": "ORG-B", "away_org_id": "ORG-C", "home_score": 88, "away_score": 85,
            "visibility": "public_safe", "visibility_tier": "public",
        },
    ]
    logs = [
        _mk_box_log("G1", "2026-12-10", "ORG-A", "P-A1", "A1", pts=100, fgm=36, fga=80, fg3m=10, fta=20, oreb=10, dreb=30, tov=12),
        _mk_box_log("G1", "2026-12-10", "ORG-B", "P-B1", "B1", pts=90, fgm=32, fga=78, fg3m=8, fta=18, oreb=8, dreb=26, tov=14),
        _mk_box_log("G2", "2026-12-12", "ORG-A", "P-A1", "A1", pts=96, fgm=34, fga=76, fg3m=12, fta=16, oreb=8, dreb=32, tov=10),
        _mk_box_log("G2", "2026-12-12", "ORG-C", "P-C1", "C1", pts=80, fgm=30, fga=75, fg3m=6, fta=14, oreb=7, dreb=25, tov=15),
        _mk_box_log("G3", "2026-12-13", "ORG-B", "P-B1", "B1", pts=88, fgm=31, fga=74, fg3m=8, fta=18, oreb=9, dreb=26, tov=12),
        _mk_box_log("G3", "2026-12-13", "ORG-C", "P-C1", "C1", pts=85, fgm=30, fga=72, fg3m=7, fta=18, oreb=8, dreb=24, tov=13),
    ]
    ds = KnowledgeDataset(
        persons=[],
        organizations=[
            {"organization_id": "ORG-A", "canonical_name": "A队", "org_type": "CLUB"},
            {"organization_id": "ORG-B", "canonical_name": "B队", "org_type": "CLUB"},
            {"organization_id": "ORG-C", "canonical_name": "C队", "org_type": "CLUB"},
        ],
        stories=[],
        official_events=[],
        season_stats=[],
        game_logs=logs,
        match_results=matches,
        injury_availability_events=[],
        operational_checkpoint={"target_season": "2026-2027", "observed_until": "2026-12-13"},
        bio_profiles=[],
        roster_ledger=[],
        registration_time_slices=[],
        coach_role_facets=[],
        overseas_tenures=[],
        youth_tenures=[],
        coverage_ledger={},
        shenzhen_pilot_context={},
    )
    res = compute_team_season_advanced_factors(ds, "ORG-A", season="2026-2027", tier="public")
    assert res["games_sampled"] == 2
    assert res["efg_pct"] == round(((36 + 5) / 80 + (34 + 6) / 76) / 2, 4)
    assert res["ft_rate"] == round((20 / 80 + 16 / 76) / 2, 4)
    assert res["pace_40"] is not None and res["ortg"] is not None and res["drtg"] is not None
