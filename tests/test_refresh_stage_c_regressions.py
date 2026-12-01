"""Synthetic Stage C regressions exercised through the refresh CLI."""
import json

from acceptance import test_engine_v256_stage_a as qa


def _rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_registration_precision_survives_portal_and_shards(tmp_path):
    wire, out = tmp_path / "wire", tmp_path / "portal"
    batch = qa._wire(wire)
    rows = _rows(batch / "registration_roster.jsonl")
    rows[0]["published_at"] = "2026-11-16"
    rows[1].pop("published_at")
    for row in rows[:2]:
        row["birth_date"] = "1997-02-16"
    qa._write(batch, "registration_roster.jsonl", rows)
    qa._manifest(batch)

    receipt = qa._ok(qa._run(wire, out))
    assert not receipt["input_rows_quarantined"].get("REGISTRATION_TIME_INVALID")
    for row in rows[:2]:
        uid, org = row["person_uid"], row["organization_id"]
        roster = qa._call(out, "get_club_roster", {"club": org, "season": qa.SEASON})
        assert uid in json.dumps(roster["active_roster"])
        assert row["canonical_name"] in qa._club(out, org)
        assert qa.SOURCE in qa._person(out, uid)
        assert row["birth_date"] not in qa._person(out, uid)
        dossier = qa._call(out, "get_person_dossier", {"person_uid": uid, "sections": ["summary", "references"]})
        assert dossier["person_uid"] == uid
        assert qa.SOURCE in json.dumps(dossier)


def test_protected_story_remains_visible_with_inline_entity_links(tmp_path):
    history, newer, out = (tmp_path / name for name in ("history", "newer", "portal"))
    qa._source(history)
    qa._wire(newer)
    story = qa._story(history)
    story["title"] = "访虚构南湾训练设施"
    qa._write(history, "story_records.jsonl", [story])
    qa._ok(qa._run(history, out))

    for source in (newer, newer, history):
        receipt = qa._ok(qa._run(source, out, "--history-dir", history) if source == newer else qa._run(source, out))
        assert receipt["content"]["disposition_counts"]["RETAINED"] > 0
        page = qa._person(out, qa.DOMESTIC)
        assert 'href="../clubs/' in page
        assert "训练设施" in page
        dossier = qa._call(out, "get_person_dossier", {"person_uid": qa.DOMESTIC, "sections": ["stories"]})
        assert story["title"] in json.dumps(dossier, ensure_ascii=False)


def test_strict_career_import_retains_authorized_historical_stats(tmp_path):
    history, wire, out = (tmp_path / name for name in ("history", "wire", "portal"))
    qa._source(history)
    batch = qa._wire(wire)
    legacy = {"player_name": "裴澄川", "club": qa.GD, "season": qa.OLD_SEASON, "points_per_game": 6}
    qa._write(history, "season_stats.jsonl", [dict(legacy, record_id="fixture-legacy-season")])
    qa._write(history, "game_logs/legacy.jsonl", [
        dict(legacy, record_id="fixture-legacy-game", game_id="fixture-old-game", points=6),
    ])
    qa._write(batch, "career_stats.jsonl", [
        dict(legacy, record_id="fixture-unconfirmed", season=qa.SEASON),
        dict(legacy, record_id="fixture-confirmed", season=qa.SEASON, provider_player_id="9801"),
    ])
    qa._manifest(batch)

    for _ in range(2):
        qa._ok(qa._run(wire, out, "--history-dir", history))
        seasons = qa._call(out, "query_stats_and_games", {"mode": "season_stats", "person_uid": qa.DOMESTIC})
        assert {row["record_id"]: row["season"] for row in seasons["rows"]} == {
            "fixture-confirmed": qa.SEASON, "fixture-legacy-season": qa.OLD_SEASON,
        }
        games = qa._call(out, "query_stats_and_games", {"mode": "game_logs", "person_uid": qa.DOMESTIC})
        assert {row["record_id"] for row in games["games"]} == {"fixture-legacy-game"}
        other = qa._call(out, "query_stats_and_games", {"mode": "season_stats", "person_uid": qa.SAME_NAME})
        assert not other["rows"]


def test_staff_merges_into_existing_coach_facets(tmp_path):
    wire, out = tmp_path / "wire", tmp_path / "portal"
    batch = qa._wire(wire)
    rows = _rows(batch / "registration_roster.jsonl")
    existing = {"person_name": "虚构旧教练", "listed_role_raw": "ASSISTANT_COACH", "season": qa.SEASON}
    uid = "PERS-a256000000000077"
    rows.append(dict(rows[0], person_uid=uid, canonical_name="虚构新教练", provider_player_id=None,
                     role="HEAD_COACH", registration_type="STAFF"))
    qa._write(batch, "registration_roster.jsonl", rows)
    qa._write(batch, "coach_role_facets.json", {"clubs": {qa.GD: {"staff": [existing]}}})
    qa._manifest(batch)

    for _ in range(2):
        qa._ok(qa._run(wire, out))
        facets = json.loads((out / "staging/coach_role_facets.json").read_text())
        staff = facets["clubs"][qa.GD]["staff"]
        assert [row["person_name"] for row in staff] == ["虚构旧教练", "虚构新教练"]
        roster = qa._call(out, "get_club_roster", {"club": qa.GD, "season": qa.SEASON})
        assert uid in json.dumps(roster["coaching_staff"])


def test_unknown_registration_time_never_closes_by_absence(tmp_path):
    older, newer, out = (tmp_path / name for name in ("older", "newer", "portal"))
    old_batch, new_batch = qa._wire(older), qa._wire(newer)
    rows = _rows(old_batch / "registration_roster.jsonl")
    rows[1].pop("published_at")
    qa._write(old_batch, "registration_roster.jsonl", rows)
    qa._manifest(old_batch)
    qa._ok(qa._run(older, out))

    qa._write(new_batch, "registration_roster.jsonl", [rows[0], *rows[2:]])
    qa._write(new_batch, "coverage_scope.json", {"schema": "cba-kb.coverage-scope.v1", "scopes": [{
        "domain": "registration", "organization_id": qa.SZ, "season": qa.SEASON,
        "role": "PLAYER", "registration_type": "FOREIGN", "status": "AUTHORITATIVE_COMPLETE",
        "effective_at": qa.STAMP, "source_url": qa.SOURCE, "raw_sha256": rows[1]["raw_sha256"],
    }]})
    qa._manifest(new_batch)
    for source in (newer, older):
        qa._ok(qa._run(source, out))
        roster = qa._call(out, "get_club_roster", {"club": qa.SZ, "season": qa.SEASON})
        assert qa.FOREIGN in json.dumps(roster["active_roster"])
        saved = _rows(out / "staging/club_season_roster_ledger.jsonl")
        current = next(row for row in saved if row["person_uid"] == qa.FOREIGN)
        assert current["effective_at"] is None
        assert current["published_at"] is None


def test_registration_date_precision_does_not_resolve_same_day_conflict(tmp_path):
    wire, out = tmp_path / "wire", tmp_path / "portal"
    batch = qa._wire(wire)
    rows = _rows(batch / "registration_roster.jsonl")
    rows.append(dict(rows[0], organization_id=qa.SZ, published_at="2026-11-16"))
    qa._write(batch, "registration_roster.jsonl", rows)
    qa._manifest(batch)
    result = qa._ok(qa._run(wire, out))
    assert result["input_rows_quarantined"]["REGISTRATION_CONFLICT"] >= 1
    for org in (qa.GD, qa.SZ):
        roster = qa._call(out, "get_club_roster", {"club": org, "season": qa.SEASON})
        assert qa.DOMESTIC not in json.dumps(roster["active_roster"])
