"""Synthetic evidence for Stage C public projections and repeatability."""
import json

import pytest

from acceptance import test_engine_v256_stage_a as qa


def _rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


@pytest.mark.parametrize("rights", [None, {"public_export_allowed": False}])
def test_legacy_bio_birth_date_is_private_on_portal_and_mcp(tmp_path, rights):
    history, wire, out = [tmp_path / name for name in ("history", "wire", "portal")]
    qa._source(history)
    qa._wire(wire)
    birthday = "1993-02-17"
    profile = {"person_uid": qa.DOMESTIC, "canonical_name": "裴澄川", "birth_date": birthday}
    if rights is not None:
        profile["rights"] = rights
        profile["public_note"] = "Synthetic restricted biography note"
    qa._write(history, "person_bio_profiles.json", {"profiles": [profile]})
    qa._ok(qa._run(wire, out, "--history-dir", history))
    html = qa._person(out, qa.DOMESTIC)
    assert birthday not in html and "1993年2月17日" not in html
    for tier in ("public", "club_media"):
        dossier = qa._call(out, "get_person_dossier", {"person_uid": qa.DOMESTIC, "sections": ["bio"]}, tier)
        assert "birth_date" not in dossier["bio"]
        assert "Synthetic restricted biography note" not in json.dumps(dossier)
    owner = qa._call(out, "get_person_dossier", {"person_uid": qa.DOMESTIC, "sections": ["bio"]}, "owner")
    assert owner["bio"]["birth_date"] == birthday


def test_same_batch_keeps_one_tenure_per_season_role_and_club(tmp_path):
    wire, out = tmp_path / "wire", tmp_path / "portal"
    qa._wire(wire)
    pages = []
    for _ in range(2):
        qa._ok(qa._run(wire, out))
        pages.append(qa._person(out, qa.DOMESTIC))
    registry = json.loads((out / "staging/person_registry.json").read_bytes())["persons"]
    person = next(row for row in registry if row["person_uid"] == qa.DOMESTIC)
    scoped = [row for row in person["role_tenures"] if row["role"] == "PLAYER"
              and row["organization_id"] == qa.GD and row["season_start"] == qa.SEASON]
    assert len(scoped) == 1
    assert pages[0] == pages[1]


def test_staff_replay_of_same_verified_assertion_does_not_duplicate_role(tmp_path):
    newer, older, out = [tmp_path / name for name in ("newer", "older", "portal")]
    primary_uid = "PERS-a256000000000081"
    alias_uid = "PERS-a256000000000082"
    same_name_uid = "PERS-a256000000000083"
    for source, uid in ((newer, primary_uid), (older, alias_uid)):
        batch = qa._wire(source)
        base = _rows(batch / "registration_roster.jsonl")
        staff = dict(base[0], person_uid=uid, canonical_name="虚构青屿", provider_player_id=None,
                     role="HEAD_COACH", registration_type="STAFF")
        proof = qa._evidence(batch, "Distinct synthetic official appointment")
        distinct = dict(staff, person_uid=same_name_uid, raw_sha256=proof)
        qa._write(batch, "registration_roster.jsonl", [*base, staff, distinct])
        qa._manifest(batch)

    for source in (newer, older):
        qa._ok(qa._run(source, out))
        roster = qa._call(out, "get_club_roster", {"club": qa.GD, "season": qa.SEASON})
        staff = roster["coaching_staff"]["staff"]
        assert {row["person_uid"] for row in staff if row["person_name"] == "虚构青屿"} == {
            primary_uid, same_name_uid,
        }
