"""Stage B regression coverage for the access and provenance edges identified by Q1."""
from __future__ import annotations

import json

import pytest

from acceptance import test_engine_v256_stage_a as qa


def _read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def _roster(out, org=qa.GD, season=qa.SEASON):
    return qa._call(out, "get_club_roster", {"club": org, "season": season})


def _wire_registrations(batch, rows):
    qa._write(batch, "registration_roster.jsonl", rows)
    qa._manifest(batch)


def test_unknown_source_cannot_promote_legacy_registration(tmp_path):
    wire, out = tmp_path / "latest", tmp_path / "portal"
    batch = qa._wire(wire)
    rows = _read_rows(batch / "registration_roster.jsonl")
    rows[0].pop("rights")
    rows[0].pop("visibility")
    rows[0]["source_url"] = "https://unknown-registrar.example/registration"
    rows[0]["birth_date"] = "1997-02-16"
    _wire_registrations(batch, rows)
    result = qa._ok(qa._run(wire, out))
    assert result["input_rows_quarantined"]["REGISTRATION_PUBLIC_RIGHTS_UNVERIFIED"] == 1
    assert qa.DOMESTIC not in json.dumps(_roster(out)["active_roster"])
    assert qa.FOREIGN in json.dumps(_roster(out, qa.SZ)["active_roster"])
    assert "unknown-registrar.example" not in qa._person(out, qa.DOMESTIC)
    assert "1997-02-16" not in qa._person(out, qa.DOMESTIC)


def test_versioned_staff_registration_is_coaching_not_player_roster(tmp_path):
    wire, out = tmp_path / "latest", tmp_path / "portal"
    batch = qa._wire(wire)
    staff_uid = "PERS-a256000000000077"
    rows = _read_rows(batch / "registration_roster.jsonl")
    rows.append(dict(rows[0], person_uid=staff_uid, canonical_name="程苇舟", provider_player_id=None,
                     role="HEAD_COACH", registration_type="STAFF"))
    _wire_registrations(batch, rows)
    qa._ok(qa._run(wire, out))
    roster = _roster(out)
    assert staff_uid not in json.dumps(roster["active_roster"])
    assert staff_uid in json.dumps(roster["coaching_staff"])
    assert "程苇舟" in qa._club(out, qa.GD)
    assert qa.SOURCE in qa._person(out, staff_uid)


@pytest.mark.parametrize("verified", [False, True])
def test_authoritative_empty_coverage_needs_verified_proof(tmp_path, verified):
    old, latest, out = tmp_path / "old", tmp_path / "latest", tmp_path / "portal"
    qa._wire(old)
    batch = qa._wire(latest)
    qa._ok(qa._run(old, out))
    rows = _read_rows(batch / "registration_roster.jsonl")
    qa._write(batch, "registration_roster.jsonl", [])
    qa._write(batch, "coverage_scope.json", {"schema": "cba-kb.coverage-scope.v1", "scopes": [{
        "domain": "registration", "organization_id": qa.SZ, "season": qa.SEASON,
        "role": "PLAYER", "registration_type": "FOREIGN", "status": "AUTHORITATIVE_COMPLETE",
        "effective_at": qa.STAMP, "source_url": qa.SOURCE,
        "raw_sha256": rows[1]["raw_sha256"] if verified else "0" * 64,
    }]})
    qa._manifest(batch)
    qa._ok(qa._run(latest, out))
    current = json.dumps(_roster(out, qa.SZ)["active_roster"])
    assert (qa.FOREIGN in current) is (not verified)
    assert qa.SAME_NAME in current
    assert qa.OLD_FOREIGN in json.dumps(_roster(out, qa.SZ, qa.OLD_SEASON)["active_roster"])


def test_multiple_history_inputs_and_overlap_rejection(tmp_path):
    wire, one, two, out = (tmp_path / name for name in ("latest", "history-a", "history-b", "portal"))
    qa._wire(wire)
    qa._source(one)
    qa._source(two)
    first = qa._story(one)
    second = dict(qa._story(two), story_id="story_a25600000000000000000009", title="虚构俱乐部历史资料")
    qa._write(one, "story_records.jsonl", [first])
    qa._write(two, "story_records.jsonl", [second])
    source = [qa._tree(item) for item in (one, two)]
    qa._ok(qa._run(wire, out, "--history-dir", one, "--history-dir", two))
    portal = qa._club(out, qa.GD)
    assert first["title"] in portal and second["title"] in portal
    assert source == [qa._tree(item) for item in (one, two)]
    result = qa._run(wire, out, "--history-dir", out)
    assert result.returncode == 1 and "REFRESH_INPUT_OUTPUT_OVERLAP" in result.stderr
    assert qa._club(out, qa.GD) == portal


def test_authorized_story_source_deletion_is_scoped_and_survives_replay(tmp_path):
    source, latest, out = (tmp_path / name for name in ("source", "latest", "portal"))
    qa._source(source)
    story = qa._story(source)
    qa._write(source, "story_records.jsonl", [story])
    qa._ok(qa._run(source, out))
    assert story["title"] in qa._club(out, qa.GD)
    batch = qa._wire(latest)
    proof = qa._evidence(batch, "Fictional signed withdrawal of the source notice")
    qa._write(batch, "source_deletions.jsonl", [{
        "schema": "cba-kb.source-deletion.v1", "operation_id": "qa-source-delete",
        "domain": "story", "record_id": story["story_id"], "organization_id": qa.GD,
        "operated_at": "2026-11-20T00:00:00Z", "source_url": qa.SOURCE, "raw_sha256": proof,
    }])
    qa._manifest(batch)
    receipt = qa._ok(qa._run(latest, out))
    assert receipt["content"]["disposition_counts"]["WITHDRAWN"] >= 1
    qa._ok(qa._run(source, out))
    dossier = qa._call(out, "get_person_dossier", {"person_uid": qa.DOMESTIC, "sections": ["stories"]})
    assert story["title"] not in qa._club(out, qa.GD)
    assert story["title"] not in json.dumps(dossier, ensure_ascii=False)


def test_conflicting_registration_cannot_select_one_club_by_wire_order(tmp_path):
    wire, out = tmp_path / "latest", tmp_path / "portal"
    batch = qa._wire(wire)
    rows = _read_rows(batch / "registration_roster.jsonl")
    rows.append(dict(rows[0], organization_id=qa.SZ))
    _wire_registrations(batch, rows)
    result = qa._ok(qa._run(wire, out))
    assert result["input_rows_quarantined"]["REGISTRATION_CONFLICT"] >= 1
    for org in (qa.GD, qa.SZ):
        assert qa.DOMESTIC not in json.dumps(_roster(out, org)["active_roster"])


def test_xhs_projection_cleans_tracking_and_limits_unverified_transcript(tmp_path):
    wire, out = tmp_path / "latest", tmp_path / "portal"
    batch = qa._wire(wire)
    row = _read_rows(batch / "social_accounts.jsonl")[0]
    base = "https://www.xiaohongshu.com/user/profile/fixture256"
    tracked = base + "?utm_" + "source=synthetic&xsec_" + "token=synthetic"
    qa._write(batch, "social_accounts.jsonl", [dict(row, platform="XHS", profile_url=tracked)])
    qa._write(batch, "social_posts.jsonl", [{
        "schema": "cba-kb.social-post.v1", "post_id": "fixture-hidden-transcript",
        "organization_id": qa.GD, "person_uid": qa.DOMESTIC, "platform": "XIAOHONGSHU",
        "clean_post_url": "https://www.xiaohongshu.com/explore/fixture256",
        "epistemic_source_kind": "DERIVED_TRANSCRIPT", "topic_category": "TRAINING_MATCH",
        "summary_or_quote": "不应公开的合成训练转录", "transcript_human_confirmed": "false",
    }])
    qa._manifest(batch)
    qa._ok(qa._run(wire, out))
    assert base in qa._club(out, qa.GD) and tracked not in qa._club(out, qa.GD)
    dossier = qa._call(out, "get_person_dossier", {"person_uid": qa.DOMESTIC, "sections": ["social"]})
    assert dossier["social"]["posts"] == []
    media = qa._call(out, "get_person_dossier",
                     {"person_uid": qa.DOMESTIC, "sections": ["social"]}, "club_media")
    assert media["social"]["posts"][0]["transcript_human_confirmed"] is False


def test_collector_stats_keep_grain_and_avoid_name_only_merge(tmp_path):
    wire, out = tmp_path / "latest", tmp_path / "portal"
    batch = qa._wire(wire)
    shared = {
        "player_name": "裴澄川", "competition": "CBA", "season": qa.SEASON, "match_type": "REGULAR",
        "team_id": "98256", "metrics": {"games_played": 1, "points_per_game": 11.5},
    }
    season = dict(shared, record_id="fixture-whole-season", person_uid=qa.DOMESTIC, provider_player_id="9801",
                  scope="WHOLE_SEASON", semantic_grain="PLAYER_SEASON")
    split = dict(season, record_id="fixture-team-season", scope="TEAM_SPLIT", team_id="98257")
    ambiguous = dict(shared, record_id="fixture-unmapped", scope="WHOLE_SEASON", semantic_grain="PLAYER_SEASON")
    qa._write(batch, "career_stats.jsonl", [season, split, ambiguous])
    game = dict(shared, record_id="fixture-appearance", game_id="synthetic-game", game_date="2026-11-19",
                person_uid=qa.DOMESTIC, provider_player_id="9801", semantic_grain="PLAYER_GAME",
                opponent_team_id="98257", metrics={"points": 11})
    qa._write(batch, "game_logs/daily.jsonl", [game])
    qa._manifest(batch)
    for _ in range(2):
        qa._ok(qa._run(wire, out))
        result = qa._call(out, "query_stats_and_games", {"mode": "season_stats", "person_uid": qa.DOMESTIC})
        assert {row["record_id"] for row in result["rows"]} == {season["record_id"], split["record_id"]}
        games = qa._call(out, "query_stats_and_games", {"mode": "game_logs", "person_uid": qa.DOMESTIC})
        assert [row["record_id"] for row in games["games"]] == [game["record_id"]]
        same = qa._call(out, "query_stats_and_games", {"mode": "season_stats", "person_uid": qa.SAME_NAME})
        assert same["rows"] == []


def test_unmerge_keeps_registered_person_but_blocks_replayed_id_binding(tmp_path):
    before, latest, out = (tmp_path / name for name in ("before", "latest", "portal"))
    qa._wire(before)
    latest_batch = qa._wire(latest)
    qa._ok(qa._run(before, out))
    assert qa.DOMESTIC in json.dumps(_roster(out)["active_roster"])
    qa._write(latest_batch, "identity_unmerge_ledger.jsonl", [{
        "external_system": "CBA_PLAYER_ID", "external_id": "9801", "person_uid": qa.DOMESTIC,
        "operated_at": "2026-11-21T00:00:00Z",
    }])
    qa._manifest(latest_batch)
    for source in (latest, before):
        qa._ok(qa._run(source, out))
        assert qa.DOMESTIC not in json.dumps(_roster(out)["active_roster"])
        dossier = qa._call(out, "get_person_dossier", {"person_uid": qa.DOMESTIC, "sections": ["summary"]})
        assert dossier["person_uid"] == qa.DOMESTIC


def test_cached_mcp_stops_serving_after_revocation_even_with_reload_ttl(tmp_path):
    from cba_kb.club_sharding import ShardedHotReloadManager
    from cba_kb.mcp_auth import AuthContext
    from cba_kb.mcp_server import TieredKnowledgeMCPServer

    before, latest, out = (tmp_path / name for name in ("before", "latest", "portal"))
    qa._source(before)
    story = qa._story(before)
    qa._write(before, "story_records.jsonl", [story])
    qa._ok(qa._run(before, out))
    manager = ShardedHotReloadManager(shard_dir=out / "shards", reload_ttl_seconds=3600)
    server = TieredKnowledgeMCPServer(manager.initial_load(), reload_manager=manager)
    public = AuthContext("public", "local", "local", False)
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "get_person_dossier", "arguments": {"person_uid": qa.DOMESTIC, "sections": ["stories"]},
    }}
    assert story["title"] in json.dumps(server.handle_jsonrpc_message(message, auth_context=public), ensure_ascii=False)
    batch = qa._wire(latest)
    proof = qa._evidence(batch, "Fictional signed withdrawal of public story rights")
    qa._write(batch, "public_rights_revocations.jsonl", [{
        "schema": "cba-kb.public-rights-revocation.v1", "operation_id": "qa-cache-revoke",
        "domain": "story", "record_id": story["story_id"], "organization_id": qa.GD,
        "channels": ["mcp_public", "public_site"], "operated_at": "2026-11-20T00:00:00Z",
        "source_url": qa.SOURCE, "raw_sha256": proof,
    }])
    qa._write(batch, "registration_roster.jsonl", [[]])
    qa._manifest(batch)
    assert "PUBLIC_SCOPE_BLOCKED" in qa._run(latest, out).stderr
    cached = server.handle_jsonrpc_message(message, auth_context=public)
    assert cached["result"]["isError"]
    assert "PUBLIC_SCOPE_BLOCKED" in json.dumps(cached)
    assert story["title"] not in json.dumps(cached, ensure_ascii=False)
    qa._ok(qa._run(before, out))
    assert manager.maybe_reload(server, force=True)["reloaded"]
    resumed = server.handle_jsonrpc_message(message, auth_context=public)
    assert not resumed["result"]["isError"]
    assert story["title"] not in json.dumps(resumed, ensure_ascii=False)
