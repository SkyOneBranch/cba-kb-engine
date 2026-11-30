"""Independent v2.5.6 acceptance through the Engine CLI and published consumers."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cba_kb.mcp_auth import MCPACLConfig
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset

GD = "ORG-CBA-GUANGDONG"
SZ = "ORG-CBA-SHENZHEN"
OTHER = "ORG-CBA-QA-256"
DOMESTIC = "PERS-a256000000000001"
FOREIGN = "PERS-a256000000000002"
OLD_FOREIGN = "PERS-a256000000000003"
SAME_NAME = "PERS-a256000000000004"
SEASON = "2026-2027"
OLD_SEASON = "2025-2026"
STAMP = "2026-11-16T00:00:00Z"
SOURCE = "https://records.engine256.test/registration"
STORY_URL = "https://records.engine256.test/story/court-opening"
STORY_TITLE = "虚构球馆开幕纪事"
ACCOUNT_URL = "https://www.douyin.com/user/MS4wLjABAAAA_Engine256FixtureClub"
PUBLIC = {"public_export_allowed": True}
BEARER_SCHEME = "Bearer"
REPO = Path(__file__).resolve().parents[2]


def _write(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = value if name.endswith(".jsonl") else [value]
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def _tree(root):
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*") if path.is_file()
    }


def _manifest(batch, version="0.2.0"):
    contents = _tree(batch)
    contents.pop("manifest.json", None)
    _write(batch, "manifest.json", {
        "contract_version": version, "batch_id": batch.name, "files_sha256": contents,
    })


def _evidence(root, value):
    blob = value.encode()
    digest = hashlib.sha256(blob).hexdigest()
    path = root / "evidence" / f"{digest}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    return digest


def _org(uid, name, provider_id):
    return {
        "organization_id": uid, "canonical_name": name, "short_name": name,
        "cba_team_id": provider_id, "seasons": [OLD_SEASON, SEASON],
    }


def _source(root):
    orgs = [_org(GD, "虚构南湾", "98256"), _org(SZ, "虚构东湾", "98257"),
            _org(OTHER, "虚构北湾", "98258")]
    _write(root, "organization_profiles.json", {"organizations": orgs})
    _write(root, "operational_checkpoint.json", {
        "release_id": root.name, "target_season": SEASON, "observed_until": "2026-11-28",
    })
    _write(root, "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": []})
    return root


def _registration(uid, name, club, kind, player_id, digest, **changes):
    return {
        "person_uid": uid, "canonical_name": name, "organization_id": club,
        "season": SEASON, "role": "PLAYER", "registration_type": kind,
        "provider_player_id": player_id, "published_at": STAMP, "source_url": SOURCE,
        "raw_sha256": digest, "rights": PUBLIC, "visibility": "public_safe", **changes,
    }


def _wire(root, *, version="0.2.0", account_rights=PUBLIC):
    batch = _source(root / "snapshots" / "batch-qa256")
    registration = _evidence(batch, "Synthetic official registration source")
    badge = _evidence(batch, "Synthetic evidence confirming the club badge")
    rows = [
        _registration(DOMESTIC, "裴澄川", GD, "DOMESTIC", "9801", registration),
        _registration(FOREIGN, "纳洛·岑", SZ, "FOREIGN", "9802", registration),
        _registration(OLD_FOREIGN, "洛恩·栾", SZ, "FOREIGN", "9803", registration,
                      season=OLD_SEASON, published_at="2025-11-16T00:00:00Z"),
        _registration(SAME_NAME, "裴澄川", SZ, "DOMESTIC", "9804", registration),
    ]
    _write(batch, "registration_roster.jsonl", rows)
    _write(batch, "person_registry.json", {
        "schema": "cba-kb.person-registry.v1",
        "persons": [
            {"person_uid": row["person_uid"], "canonical_name": row["canonical_name"],
             "aliases": [], "status": "ACTIVE",
             "record_links": [{"record_key": f"cba_player_id:{row['provider_player_id']}",
                               "link_status": "same"}],
             "role_tenures": [{"organization_id": row["organization_id"], "season": row["season"],
                               "role": "PLAYER"}]}
            for row in rows
        ],
    })
    _write(batch, "social_accounts.jsonl", [
        {"organization_id": GD, "platform": "DOUYIN", "status": "VERIFIED",
         "badge": "OFFICIAL_CLUB_BLUE_V", "platform_uid": "fixture-club-256",
         "profile_url": ACCOUNT_URL, "verified_at": STAMP, "raw_sha256": badge,
         "rights": account_rights, "visibility": "public_safe"},
        {"organization_id": SZ, "platform": "DOUYIN", "status": "PENDING_CONFIRMATION"},
    ])
    _manifest(batch, version)
    (root / "current").symlink_to("snapshots/batch-qa256", target_is_directory=True)
    return batch


def _story(root):
    digest = _evidence(root, "Synthetic public account of the court opening")
    _write(root, "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": [{
        "person_uid": DOMESTIC, "canonical_name": "裴澄川", "aliases": [], "status": "ACTIVE",
        "role_tenures": [{"organization_id": GD, "season_start": OLD_SEASON,
                          "season_end": OLD_SEASON, "role": "PLAYER"}],
    }]})
    return {
        "schema": "cba-kb.story-record.v1", "story_id": "story_a25600000000000000000001",
        "title": STORY_TITLE, "occurred_season": OLD_SEASON, "occurred_date": "2025-11-18",
        "published_at": "2025-11-19T00:00:00Z", "review_status": "VERIFIED",
        "organization_ids": [GD], "organization_summary": "合成俱乐部启用训练设施。",
        "canonical_source": {"url": STORY_URL, "title": STORY_TITLE, "raw_sha256": digest},
        "deduped_reprints": [], "participants": [{
            "person_uid": DOMESTIC, "role": "SUBJECT_INTERVIEWEE", "display_name": "裴澄川",
            "public_perspective_summary": "合成球员见证设施启用。", "internal_verbatim_or_note": None,
        }],
        "visibility_policy": {"public_export_allowed": True},
        "rights": PUBLIC,
    }


def _run(source, out, *options, injection=None):
    env = os.environ.copy()
    for name in ("CBA_KB_SHARD_ATTESTATION_KEY_FILE", "CBA_KB_SHARD_ATTESTATION_KEY"):
        env.pop(name, None)
    env["PYTHONPATH"] = str(REPO / "src")
    command = [sys.executable, "-m", "cba_kb.cli"]
    if injection is not None:
        command = [sys.executable, "-c", injection]
    return subprocess.run(
        [*command, "refresh-instance-shards", "--instance-dir", str(source),
         "--output-dir", str(out), "--no-single-bundle", *map(str, options)],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=30, check=False,
    )


def _ok(run):
    assert run.returncode == 0, f"refresh failed: {run.stderr}"
    return json.loads(run.stdout)


def _club(out, uid):
    return (out / "public_site" / "clubs" / uid.lower() / "index.html").read_text()


def _person(out, uid):
    return (out / "public_site" / "persons" / f"{uid.lower()}.html").read_text()


def _call(out, tool, arguments, tier="public"):
    acl = MCPACLConfig(anonymous_tier="public", bearer_tokens={
        f"qa256-{level}": level for level in ("club_media", "club_scout", "owner")
    })
    data = KnowledgeDataset.from_sharded_dir(out / "shards")
    server = TieredKnowledgeMCPServer(data, acl=acl)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if tier != "public":
        headers["Authorization"] = f"{BEARER_SCHEME} qa256-{tier}"
    status, _, body = handle_mcp_http_request("POST", "/mcp", headers, json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }), server=server, acl=acl)
    assert status == 200
    result = json.loads(body)["result"]
    assert not result["isError"], result
    return json.loads(result["content"][0]["text"])


def test_e1_published_wire_registration_maps_to_pages_and_sharded_rosters(tmp_path):
    wire, out = tmp_path / "latest", tmp_path / "portal"
    batch = _wire(wire)
    before = _tree(batch)
    receipt = _ok(_run(wire, out))
    assert _tree(batch) == before
    assert receipt["source_manifest_sha256"] == before["manifest.json"]
    current_gd = _call(out, "get_club_roster", {"club": GD, "season": SEASON})
    current_sz = _call(out, "get_club_roster", {"club": SZ, "season": SEASON})
    old_sz = _call(out, "get_club_roster", {"club": SZ, "season": OLD_SEASON})
    assert DOMESTIC in json.dumps(current_gd["active_roster"]["domestic"]), (
        "Collector domestic registration never reached the shard roster"
    )
    assert SAME_NAME not in json.dumps(current_gd)
    assert FOREIGN in json.dumps(current_sz) and SAME_NAME in json.dumps(current_sz)
    assert OLD_FOREIGN not in json.dumps(current_sz)
    assert OLD_FOREIGN in json.dumps(old_sz)
    assert f"{DOMESTIC.lower()}.html" in _club(out, GD)
    assert f"{FOREIGN.lower()}.html" in _club(out, SZ)
    assert SOURCE in _person(out, DOMESTIC)
    assert SOURCE in _person(out, FOREIGN)


def test_e1_unknown_manifest_stays_invalid_and_keeps_commit(tmp_path):
    valid, bad, out = tmp_path / "valid", tmp_path / "bad", tmp_path / "portal"
    _wire(valid)
    _wire(bad, version="99.0.0")
    _ok(_run(valid, out))
    before = _tree(out)
    run = _run(bad, out)
    assert run.returncode == 1
    assert "INVALID_COLLECTOR_SNAPSHOT_MANIFEST" in run.stderr
    assert _tree(out) == before


def test_e2_e5_omission_preserves_authorized_history_in_existing_portal(tmp_path):
    history, incoming, out = (_source(tmp_path / "history"), _source(tmp_path / "latest"),
                              tmp_path / "portal")
    _write(history, "story_records.jsonl", [_story(history)])
    initial = _ok(_run(history, out))
    old_html = _club(out, GD)
    assert initial["story_count"] == 1 and STORY_TITLE in old_html and STORY_URL in old_html
    before = _tree(history)
    _ok(_run(incoming, out))
    assert _tree(history) == before
    assert STORY_TITLE in _club(out, GD), "Refresh discarded an authorized historical story on undeclared omission"
    assert STORY_URL in _club(out, GD)
    assert STORY_TITLE in _person(out, DOMESTIC)
    assert STORY_TITLE not in _club(out, OTHER)
    _ok(_run(incoming, out))
    assert json.loads((out / "refresh_receipt.json").read_text())["story_count"] == 1


@pytest.mark.parametrize("coverage", ["INCREMENTAL", "UNAVAILABLE", "UNDECLARED", "AUTHORITATIVE_COMPLETE"])
def test_e3_authority_scope_ends_only_current_membership(tmp_path, coverage):
    old, new, out = tmp_path / "old", tmp_path / "new", tmp_path / "portal"
    old_batch, batch = _wire(old), _wire(new)
    path = batch / "registration_roster.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    _write(old_batch, "club_season_roster_ledger.jsonl", [
        {**row, "player_name": row["canonical_name"], "status": "ACTIVE",
         "club": row["organization_id"], "known_time": row["published_at"],
         "movement_category": "FOREIGN_RETAINED" if row["registration_type"] == "FOREIGN" else "RETAINED"}
        for row in rows
    ])
    _manifest(old_batch)
    _ok(_run(old, out))
    original = _call(out, "get_club_roster", {"club": SZ, "season": SEASON})
    assert FOREIGN in json.dumps(original), "Legacy fixture must establish the current registration"
    _write(batch, path.name, [row for row in rows if row["person_uid"] not in (FOREIGN, OLD_FOREIGN)])
    if coverage != "UNDECLARED":
        _write(batch, "coverage_scope.json", {"schema": "cba-kb.coverage-scope.v1", "scopes": [{
            "domain": "registration", "organization_id": SZ, "season": SEASON, "role": "PLAYER",
            "registration_type": "FOREIGN", "status": coverage, "effective_at": STAMP,
            "source_url": SOURCE, "raw_sha256": rows[1]["raw_sha256"],
        }]})
    _manifest(batch)
    _ok(_run(new, out))
    current = _call(out, "get_club_roster", {"club": SZ, "season": SEASON})
    past = _call(out, "get_club_roster", {"club": SZ, "season": OLD_SEASON})
    assert (FOREIGN in json.dumps(current["active_roster"])) == (coverage != "AUTHORITATIVE_COMPLETE")
    assert SAME_NAME in json.dumps(current)
    assert OLD_FOREIGN in json.dumps(past)


@pytest.mark.parametrize("permitted", [True, False])
def test_e4_club_badge_requires_evidence_and_public_rights(tmp_path, permitted):
    wire, out = tmp_path / "latest", tmp_path / "portal"
    batch = _wire(wire, account_rights=PUBLIC if permitted else {})
    _ok(_run(wire, out))
    gd, sz = _club(out, GD), _club(out, SZ)
    assert (ACCOUNT_URL in gd) == permitted, "Verified Collector account did not follow public rights"
    assert ACCOUNT_URL not in sz
    assert "PENDING_CONFIRMATION" not in sz
    evidence = json.loads((batch / "social_accounts.jsonl").read_text().splitlines()[0])["raw_sha256"]
    assert evidence not in gd + sz and "Synthetic evidence confirming" not in gd + sz


def test_e6_first_build_has_no_replacement_qualification(tmp_path):
    latest, out = _source(tmp_path / "latest"), tmp_path / "portal"
    receipt = _ok(_run(latest, out))
    assert receipt.get("replacement", {}).get("status") == "CANDIDATE_ONLY", (
        "CLI produced an ordinary published output without declaring the missing protected baseline"
    )
    assert receipt["replacement"]["reason"] == "NO_PROTECTED_BASELINE"


def test_e6_pre_publish_validation_failure_never_enters_publish(tmp_path):
    valid, malformed, out = tmp_path / "valid", tmp_path / "malformed", tmp_path / "portal"
    _wire(valid)
    batch = _wire(malformed)
    (batch / "registration_roster.jsonl").write_text("[]\n", encoding="utf-8")
    _manifest(batch)
    _ok(_run(valid, out))
    before = _tree(out)
    marker = tmp_path / "entered-publish"
    injection = f"""
from pathlib import Path
from cba_kb import cli, instance_refresh
real_publish = instance_refresh.publish_directory
def publish(candidate, target):
    Path({str(marker)!r}).touch()
    real_publish(candidate, target)
instance_refresh.publish_directory = publish
cli.main()
"""
    run = _run(malformed, out, injection=injection)
    assert not marker.exists(), "Malformed manifested business input reached publish_directory"
    assert run.returncode == 1 and "REGISTRATION_INPUT_INVALID" in run.stderr
    assert _tree(out) == before


def test_e6_post_exchange_interruption_is_not_pre_publish_failure(tmp_path):
    old, new, out = _source(tmp_path / "old"), _source(tmp_path / "new"), tmp_path / "portal"
    _ok(_run(old, out))
    before = _tree(out)
    injection = """
from cba_kb import cli, instance_refresh
original = instance_refresh.publish_directory
def interrupt(candidate, target):
    original(candidate, target)
    raise OSError("synthetic interruption after atomic rename")
instance_refresh.publish_directory = interrupt
cli.main()
"""
    run = _run(new, out, injection=injection)
    assert run.returncode == 1
    # The syscall exchanged the directories before the injected error.
    assert _tree(out) != before
    assert json.loads((out / "refresh_receipt.json").read_text())["release_id"] == "new"
    assert "PUBLISH_RESULT_UNCONFIRMED" in run.stderr, (
        "CLI did not report an indeterminate result after the directory exchange"
    )
    retry = _ok(_run(new, out))
    assert retry["replacement"]["recovery"]["status"] == "CONFIRMED"


def test_e2_separate_history_is_read_only_and_dedup_is_attributed(tmp_path):
    latest, history, out = (_source(tmp_path / "latest"), _source(tmp_path / "history"),
                            tmp_path / "portal")
    story = {**_story(history), "event_cluster_key": "qa256-opening"}
    _write(history, "story_records.jsonl", [story])
    alternate_id = "story_a25600000000000000000002"
    (latest / "person_registry.json").write_bytes((history / "person_registry.json").read_bytes())
    _write(latest, "story_records.jsonl", [{**story, "story_id": alternate_id,
        "canonical_source": {**story["canonical_source"],
                             "raw_sha256": _evidence(latest, "Synthetic public account of the court opening")},
    }])
    history_before, latest_before = _tree(history), _tree(latest)
    receipt = _ok(_run(latest, out, "--history-dir", history))
    assert _tree(history) == history_before and _tree(latest) == latest_before
    assert STORY_TITLE in _club(out, GD)
    assert STORY_URL in _club(out, GD)
    assert receipt["story_count"] == 1
    assert receipt["content"]["disposition_counts"]["DEDUPED"] == 1
    difference = json.loads((out / "content_diff.json").read_text())
    merge = next(row for row in difference["records"] if row["disposition"] == "DEDUPED")
    assert set(merge["source_keys"]) == {story["story_id"], alternate_id}
    assert merge["target_key"] in merge["source_keys"]
    assert receipt["inputs"]["history_tree_sha256"]
    assert _ok(_run(latest, out, "--history-dir", history))["story_count"] == 1


def test_e3_current_cancellation_preserves_earlier_season_and_survives_replay(tmp_path):
    old, cancelled, out = tmp_path / "old", tmp_path / "cancelled", tmp_path / "portal"
    old_batch, new_batch = _wire(old), _wire(cancelled)
    name = "registration_roster.jsonl"
    rows = [json.loads(line) for line in (old_batch / name).read_text().splitlines()]
    foreign = next(row for row in rows if row["person_uid"] == FOREIGN)
    prior = {**foreign, "season": OLD_SEASON, "published_at": "2025-11-16T00:00:00Z"}
    _write(old_batch, name, [*rows, prior])
    _write(old_batch, "club_season_roster_ledger.jsonl", [
        {**row, "club": row["organization_id"], "status": "ACTIVE",
         "player_name": row["canonical_name"], "movement_category": "FOREIGN_RETAINED"}
        for row in (foreign, prior)
    ])
    _manifest(old_batch)
    _write(new_batch, name, [*rows, prior, {**foreign, "status": "CANCELLED",
        "effective_at": "2026-11-20T00:00:00Z", "published_at": "2026-11-20T01:00:00Z"}])
    _manifest(new_batch)
    _ok(_run(old, out))
    first = _call(out, "get_club_roster", {"club": SZ, "season": SEASON})["active_roster"]
    assert FOREIGN in json.dumps(first)
    for source in (cancelled, old):
        _ok(_run(source, out))
        current = _call(out, "get_club_roster", {"club": SZ, "season": SEASON})["active_roster"]
        prior = _call(out, "get_club_roster", {"club": SZ, "season": OLD_SEASON})["active_roster"]
        assert FOREIGN not in json.dumps(current)
        assert FOREIGN in json.dumps(prior)


def test_e4_restrictions_survive_into_four_tier_mcp_and_public_site(tmp_path):
    wire, out = tmp_path / "latest", tmp_path / "portal"
    batch = _wire(wire)
    restricted, unknown = "本夹具内部事件", "本夹具未知权利事件"
    evidence = _evidence(batch, "Synthetic event source")
    events = [{
        "schema": "cba-kb.official-event.v1", "event_id": event_id, "revision_id": "1",
        "event_domain": "DISCIPLINARY_SUSPENSION", "season": SEASON,
        "person_uids": [DOMESTIC], "organization_ids": [GD], "occurred_date": "2026-11-15",
        "known_time": STAMP, "published_at": STAMP, "captured_at": STAMP,
        "title": title, "summary": title, "details": {"games_suspended": 1},
        "source_url": SOURCE, "raw_sha256": evidence, "rights": {"public_export_allowed": False},
        "visibility": visibility,
    } for event_id, title, visibility in (
        ("qa256-restricted", restricted, "internal_full"),
        ("qa256-unknown", unknown, "unknown-tier"),
    )]
    _write(batch, "official_events.jsonl", events)
    _manifest(batch)
    _ok(_run(wire, out))
    for tier in ("public", "club_media", "club_scout", "owner"):
        result = _call(out, "query_official_events", {"organization_id": GD}, tier)
        rendered = json.dumps(result, ensure_ascii=False)
        assert (restricted in rendered) == (tier in ("club_scout", "owner"))
        assert unknown not in rendered
    public = _club(out, GD) + _person(out, DOMESTIC)
    assert all(value not in public for value in (restricted, unknown, evidence))


def test_e6_rights_revocation_beats_bad_candidate_and_old_snapshot_replay(tmp_path):
    old, denied, out = (_source(tmp_path / "old"), _source(tmp_path / "denied"),
                        tmp_path / "portal")
    story = _story(old)
    _write(old, "story_records.jsonl", [story])
    _ok(_run(old, out))
    assert STORY_TITLE in _club(out, GD)
    digest = _evidence(denied, "Synthetic signed public license revocation")
    _write(denied, "public_rights_revocations.jsonl", [{
        "schema": "cba-kb.public-rights-revocation.v1", "operation_id": "qa256-revoke",
        "domain": "story", "record_id": story["story_id"], "organization_id": GD,
        "channels": ["public_site", "mcp_public"], "operated_at": "2026-11-21T00:00:00Z",
        "source_url": "https://records.engine256.test/revocation", "raw_sha256": digest,
    }])
    _write(denied, "registration_roster.jsonl", [[]])
    _manifest(denied)
    failed = _run(denied, out)
    assert failed.returncode == 1
    assert "PUBLIC_SCOPE_BLOCKED" in failed.stderr
    safe = _ok(_run(old, out))
    assert STORY_TITLE not in _club(out, GD) and STORY_URL not in _club(out, GD)
    assert safe["content"]["disposition_counts"]["RESTRICTED"] >= 1


def test_e6_process_exit_after_exchange_is_reconciled_on_restart(tmp_path):
    old, new, out = _source(tmp_path / "old"), _source(tmp_path / "new"), tmp_path / "portal"
    _ok(_run(old, out))
    changed = _story(new)
    _write(new, "story_records.jsonl", [changed])
    injection = """
import os
from cba_kb import cli, instance_refresh
original = instance_refresh.publish_directory
def stop(candidate, target):
    original(candidate, target)
    os._exit(73)
instance_refresh.publish_directory = stop
cli.main()
"""
    interrupted = _run(new, out, injection=injection)
    assert interrupted.returncode == 73 and not interrupted.stdout
    assert STORY_TITLE in _club(out, GD)
    retry = _ok(_run(new, out))
    assert retry.get("replacement", {}).get("recovery", {}).get("status") == "CONFIRMED"
    assert retry["replacement"]["recovery"]["outcome"] == "CANDIDATE_COMMITTED"
