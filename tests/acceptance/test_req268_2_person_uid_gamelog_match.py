from __future__ import annotations

from cba_kb.person_card_builder import (
    _match_game_stats,
    _match_prior_season_stats,
    _match_season_stats,
    build_person_card,
)


def test_match_stats_functions_include_person_uid_without_homonym_leak() -> None:
    """_match_game_stats, _match_season_stats, and _match_prior_season_stats must match person_uid."""
    person = {
        "person_uid": "PERS-synth-foreign-01",
        "player_uid": None,
        "player_name": "合成全名-外援甲",
        "provider_player_ids": [],
    }
    game_records = [
        {
            "person_uid": "PERS-synth-foreign-01",
            "player_name": "外援甲",
            "season": "2026-2027",
            "game_date": "2026-12-01",
            "match_id": "2026-2027-R01-G01",
            "points": 24,
        },
        {
            "person_uid": "PERS-synth-foreign-02",
            "player_name": "外援甲",
            "season": "2026-2027",
            "game_date": "2026-12-01",
            "match_id": "2026-2027-R01-G02",
            "points": 11,
        },
    ]
    season_records = [
        {
            "person_uid": "PERS-synth-foreign-01",
            "player_name": "外援甲",
            "season": "2026-2027",
            "games_played": 10,
            "points_pg": 22.5,
        },
        {
            "person_uid": "PERS-synth-foreign-02",
            "player_name": "外援甲",
            "season": "2026-2027",
            "games_played": 8,
            "points_pg": 9.0,
        },
        {
            "person_uid": "PERS-synth-foreign-01",
            "player_name": "外援甲",
            "season": "2025-2026",
            "games_played": 30,
            "points_pg": 20.0,
        },
        {
            "person_uid": "PERS-synth-foreign-02",
            "player_name": "外援甲",
            "season": "2025-2026",
            "games_played": 12,
            "points_pg": 7.5,
        },
    ]

    matched_games = _match_game_stats(person, game_records, season="2026-2027")
    assert len(matched_games) == 1
    assert matched_games[0]["person_uid"] == "PERS-synth-foreign-01"
    assert matched_games[0]["points"] == 24

    matched_season = _match_season_stats(person, season_records, season="2026-2027")
    assert len(matched_season) == 1
    assert matched_season[0]["person_uid"] == "PERS-synth-foreign-01"
    assert matched_season[0]["points_pg"] == 22.5

    prior_season, matched_prior = _match_prior_season_stats(
        person, season_records, target_season="2026-2027"
    )
    assert prior_season == "2025-2026"
    assert len(matched_prior) == 1
    assert matched_prior[0]["person_uid"] == "PERS-synth-foreign-01"
    assert matched_prior[0]["points_pg"] == 20.0


def test_build_person_card_wires_person_uid_to_recent_games() -> None:
    """Real call-chain test: build_person_card resolves person_registry entry and surfaces recent_games via person_uid."""
    person_registry = {
        "persons": [
            {
                "person_uid": "PERS-synth-foreign-01",
                "canonical_name": "合成全名-外援甲",
                "aliases": [],
                "linked_player_uids": [],
                "provider_player_ids": [],
                "current_club": "合成队A",
                "role_tenures": [
                    {
                        "role": "PLAYER",
                        "organization_name": "合成队A",
                        "season_start": "2026-2027",
                        "season_end": "2026-2027",
                    }
                ],
            }
        ]
    }
    game_stats_records = [
        {
            "person_uid": "PERS-synth-foreign-01",
            "player_name": "外援甲",
            "season": "2026-2027",
            "game_date": "2026-12-01",
            "match_id": "2026-2027-R01-G01",
            "team": "合成队A",
            "opponent": "合成队B",
            "points": 24,
            "rebounds": 7,
            "assists": 5,
            "minutes": 32,
        }
    ]

    card = build_person_card(
        "PERS-synth-foreign-01",
        season="2026-2027",
        person_registry=person_registry,
        game_stats_records=game_stats_records,
        season_stats_records=[],
        master_rows=[],
        foreign_rows=[],
        document_bundles=[],
        negative_receipts=[],
    )

    assert card["status"] == "BUILT"
    assert card["person_uid"] == "PERS-synth-foreign-01"
    recent = card.get("recent_games_summary") or {}
    assert recent.get("played_games_in_window", 0) >= 1
    assert len(recent.get("games") or []) == 1
    assert recent["games"][0]["points"] == 24
