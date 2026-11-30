"""Synthetic regression checks for the REQ-253 independent review findings."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from threading import Event

import pytest

from acceptance import test_req253_league_wide_identity_events_known_time_and_portal as qa
from cba_kb.club_sharding import ShardedHotReloadManager, build_sharded_bundle, load_sharded_file_map
from cba_kb.identity_links import EVIDENCE_RECEIPT, evidence_row_fingerprint, jsonl_rows
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset


def server(dataset):
    return TieredKnowledgeMCPServer(dataset, acl=qa._acl())


def refresh(source, output):
    return refresh_instance_shards(source, output, build_single_bundle=False)


def test_history_gap_excludes_hidden_and_unrelated_rows(tmp_path):
    source = qa._base(tmp_path / "source")
    qa._jsonl(source / "season_stats.jsonl", [
        qa._season_stat(qa.PERSON, qa.ACTIVE_SEASON, 3, 5),
        qa._season_stat(qa.HOMONYM, qa.ACTIVE_SEASON, 4, 8),
        qa._season_stat(qa.PERSON, qa.BASE_SEASON, 3, 2),
    ])
    args = {"mode": "season_stats", "person_uid": qa.PERSON, "season": qa.ACTIVE_SEASON, "as_of": qa.CUTOFF}
    before = qa._call(qa._server(source), qa.STATS, args)
    qa._jsonl(source / "social_posts.jsonl", [
        {"person_uid": qa.PERSON, "visibility": "internal_full"},
        {"person_uid": qa.PERSON, "visibility": "club_media"},
    ])
    doc = {"person_uid": qa.PERSON, "sections": ["social"], "as_of": qa.CUTOFF}
    assert qa._call(qa._server(source), "get_person_dossier", doc)["gap_count"] == 0
    assert before["gap_count"] == 1
    assert qa._call(qa._server(source), qa.STATS, args) == before


def test_event_tiers_cursor_and_mixed_visibility_conflict(tmp_path):
    source = qa._base(tmp_path / "source")
    public = qa._event(source, number=1)
    media = qa._event(source, number=2, visibility="club_media")
    conflict = qa._event(source, number=3)
    restricted_revision = {
        **conflict, "revision_id": "2", "visibility": "internal_full",
        "summary": "Synthetic different revision", "details": {"games_suspended": 5},
        "raw_sha256": qa._evidence(source, "Synthetic different revision"),
    }
    qa._jsonl(source / "official_events.jsonl", [public, media, conflict, restricted_revision])
    live = qa._server(source)
    filters = {"person_uid": qa.PERSON, "limit": 1}
    public_result = qa._call(live, qa.EVENTS, filters)
    media_result = qa._call(live, qa.EVENTS, filters, "club_media")
    assert public_result["gap_count"] == 0 and qa._event_ids(public_result) == {"event-01"}
    assert media_result["gap_count"] == 0 and media_result["total_count"] == 2
    assert qa._error(qa._rpc(live, qa.EVENTS, {**filters, "cursor": media_result["next_cursor"]}))
    assert qa._call(live, qa.EVENTS, {"person_uid": qa.PERSON}, "owner")["gap_count"] == 1


def test_evidence_proof_requires_refresh_authority(tmp_path):
    source = qa._base(tmp_path / "incoming")
    event = qa._event(source)
    qa._jsonl(source / "official_events.jsonl", [event])
    qa._json(source / EVIDENCE_RECEIPT, [evidence_row_fingerprint(event)])
    external = tmp_path / "external"
    build_sharded_bundle(source, external)
    assert EVIDENCE_RECEIPT not in load_sharded_file_map(external)
    args = {"person_uid": qa.PERSON}
    assert not qa._call(server(KnowledgeDataset.from_sharded_dir(external)), qa.EVENTS, args)["events"]

    published = tmp_path / "published"
    refresh(source, published)
    shard_dir = published / "shards"
    assert qa._event_ids(qa._call(server(KnowledgeDataset.from_sharded_dir(shard_dir)), qa.EVENTS, args)) == {"event-01"}
    manifest_path = shard_dir / "shard_manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    assert "engine_attestation" in manifest
    wrong_signature = {**manifest, "engine_attestation": "0" * 64}
    del manifest["engine_attestation"]
    for invalid in (wrong_signature, manifest):
        qa._json(manifest_path, invalid)
        with pytest.raises(ValueError, match="INVALID_ENGINE_SHARD_ATTESTATION"):
            KnowledgeDataset.from_sharded_dir(shard_dir)


def test_rotating_remote_manifest_leaves_committed_cache_untouched(tmp_path):
    source = qa._base(tmp_path / "source")
    remote_files = tmp_path / "remote"
    qa._build_shards(source, remote_files)
    manifest_path = remote_files / "shard_manifest.json"

    class Store:
        rotate = False

        def get_bytes(self, key, *, expected_sha256=None):
            name = key.removeprefix("cloud_shards/")
            data = (remote_files / name).read_bytes()
            if name.endswith(".tar.gz") and self.rotate:
                self.rotate = False
                manifest_path.write_bytes(manifest_path.read_bytes() + b"\n")
            return data

    store = Store()
    cache = tmp_path / "cache"
    manager = ShardedHotReloadManager(r2_store=store, cache_dir=cache)
    live = server(manager.initial_load())
    before = {p.relative_to(cache): p.read_bytes() for p in cache.rglob("*") if p.is_file()}
    qa._build_shards(source, remote_files, release="req253-new")
    store.rotate = True
    result = manager.maybe_reload(live, force=True)
    assert "SHARD_MANIFEST_CHANGED_DURING_LOAD" in result["error"]
    assert {p.relative_to(cache): p.read_bytes() for p in cache.rglob("*") if p.is_file()} == before
    assert live.dataset.release_id == "req253-a"
    assert manager.maybe_reload(live, force=True)["reloaded"]
    assert live.dataset.release_id == "req253-new"


def test_symlink_manifest_rejected_at_load(tmp_path):
    source = qa._base(tmp_path / "source")
    bundle = tmp_path / "bundle"
    build_sharded_bundle(source, bundle)
    original = bundle / "shard_manifest.json"
    real = original.rename(bundle / "shadow-manifest.json")
    original.symlink_to(real.name)
    manager = ShardedHotReloadManager(shard_dir=bundle)
    with pytest.raises(ValueError, match="SHARD_MANIFEST_NOT_FOUND"):
        manager.initial_load()


def test_publish_keeps_portal_readable_and_rebuilds_previously_published_person(tmp_path, monkeypatch):
    source = qa._base(tmp_path / "source")
    out = tmp_path / "out"
    refresh(source, out)
    page = out / "public_site" / "persons" / f"{qa.PERSON.lower()}.html"
    assert page.is_file()
    registry = source / "person_registry.json"
    value = json.loads(registry.read_bytes())
    for person in value["persons"]:
        if person["person_uid"] == qa.PERSON:
            for tenure in person["role_tenures"]:
                tenure["season_start"] = tenure["season_end"] = "2018-2019"
    qa._json(registry, value)
    manifest = out / "shards" / "shard_manifest.json"
    ready, finished = Event(), Event()
    observed = [0]

    def read_while_refreshing():
        while not finished.is_set():
            assert page.read_bytes()
            assert json.loads(manifest.read_bytes())["schema"] == "cba-kb.shard-manifest.v1"
            observed[0] += 1
            ready.set()

    original_rename = Path.rename

    def checking_rename(path, target):
        result = original_rename(path, target)
        if path == out:
            assert manifest.is_file(), "refresh removed its live path between publication operations"
        return result

    monkeypatch.setattr(Path, "rename", checking_rename)
    with ThreadPoolExecutor(max_workers=1) as threads:
        reader = threads.submit(read_while_refreshing)
        try:
            assert ready.wait(timeout=5)
            refresh(source, out)
        finally:
            finished.set()
        reader.result(timeout=5)
    assert observed[0] > 0 and page.is_file()
    assert not (out / "public_site" / "persons" / f"{qa.RETIRED.lower()}.html").exists()


def test_revocation_prevents_activating_older_prepared_shards(tmp_path):
    source = qa._base(tmp_path / "source")
    link = qa._link(source, "CBA_PLAYER_ID", "000253")
    qa._jsonl(source / "identity_links.jsonl", [link])
    old = tmp_path / "pre-unmerge"
    refresh(source, old)
    qa._jsonl(source / "identity_unmerge_ledger.jsonl", [{**link, "status": "UNMERGED"}])
    new = tmp_path / "post-unmerge"
    refresh(source, new)
    manager = ShardedHotReloadManager(shard_dir=new / "shards")
    live = server(manager.initial_load())
    manager.shard_dir = old / "shards"
    candidate = manager.prepare_candidate()
    with pytest.raises(ValueError, match="IDENTITY_REVOCATIONS_REGRESSED"):
        manager.activate_candidate(live, candidate)
    assert qa._call(live, "resolve_entity", {"query": "CBA_PLAYER_ID:000253"})["status"] == "NOT_FOUND"


def test_demand_load_then_real_hit_and_separate_social_signal(tmp_path):
    source = qa._base(tmp_path / "source")
    ledger = tmp_path / "handoff" / "demand_ledger.jsonl"
    args = {"query": "CBA_PLAYER_ID:000253", "entity_kind": "person"}
    assert qa._call(qa._server(source, ledger=ledger), "resolve_entity", args)["status"] == "NOT_FOUND"
    demand, = jsonl_rows(ledger.read_bytes())
    signal = {"schema": "cba-kb.demand-signal.v1", "demand_id": "demand-social-only", "subject_ref": qa.PERSON}
    qa._jsonl(ledger, [demand, signal])
    qa._jsonl(source / "identity_links.jsonl", [qa._link(source, "CBA_PLAYER_ID", "000253")])
    qa._jsonl(source / "demand_receipts.jsonl", [
        {"demand_id": item["demand_id"], "attempt_id": 1, "stage": "PUBLISHED",
         "producer": "collector", "status": "SUCCEEDED", "result_ref": "synthetic-publish-1"}
        for item in (demand, signal)
    ])
    out = tmp_path / "out"
    refresh(source, out)
    shards = out / "shards"
    dataset = KnowledgeDataset.from_sharded_dir(shards, demand_ledger_path=ledger)
    receipts = ledger.with_name("engine_demand_receipts.jsonl")
    loaded, = jsonl_rows(receipts.read_bytes())
    assert loaded["stage"] == "LOADED"
    assert loaded["demand_id"] == demand["demand_id"]
    assert loaded["shard_manifest_sha256"] == hashlib.sha256((shards / "shard_manifest.json").read_bytes()).hexdigest()
    assert qa._call(server(dataset), "resolve_entity", args)["status"] == "RESOLVED"
    first, hit = jsonl_rows(receipts.read_bytes())
    assert first == loaded and hit["stage"] == "HIT" and hit["demand_id"] == first["demand_id"]
    before = receipts.read_bytes()
    assert qa._call(server(dataset), "resolve_entity", args)["status"] == "RESOLVED"
    assert receipts.read_bytes() == before


def test_ruleset_rejects_wrong_original_and_legacy_event_gate_agrees(tmp_path):
    source = qa._base(tmp_path / "source")
    qa._jsonl(source / "ruleset_versions.jsonl", [{
        "season": qa.ACTIVE_SEASON, "ruleset_version": "synthetic-unverified",
        "known_time": qa.EARLY, "evidence_sha256": "1" * 64,
    }])
    live = qa._server(source)
    roster = qa._call(live, "get_club_roster", {"club": qa.CLUB, "season": qa.ACTIVE_SEASON})
    assert roster["ruleset_version"] == "UNKNOWN"
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    live = qa._server(legacy)
    assert qa.EVENTS not in {tool["name"] for tool in qa._http(live, qa._message("tools/list"))["result"]["tools"]}
    assert qa._error(qa._rpc(live, qa.EVENTS, {"person_uid": qa.PERSON}))


def test_verification_recognizes_club_notice_and_conflicting_summary(tmp_path):
    source = qa._base(tmp_path / "source")
    event = qa._event(source, qa.DOMAINS[1], person_uids=[])
    args = {"statement": event["summary"], "club_hint": qa.CLUB_TWO}
    qa._jsonl(source / "official_events.jsonl", [event])
    assert qa._call(qa._server(source), "verify_statement", args)["verdict"] == "VERIFIED_MATCH"
    other = qa._event(source, qa.DOMAINS[1], number=2, person_uids=[])
    qa._jsonl(source / "official_events.jsonl", [event, other])
    assert qa._call(qa._server(source), "verify_statement", args)["verdict"] == "MULTI_SOURCE_DISCREPANCY"


def test_cli_role_and_inline_revocations_are_enforced(tmp_path):
    source = qa._base(tmp_path / "source")
    original = qa._link(source, "CBA_PLAYER_ID", "000253")
    links = source / "identity_links.jsonl"
    qa._jsonl(links, [{**original, "status": "UNMERGED"}])
    incoming = tmp_path / "incoming.json"
    qa._json(incoming, {**original, "link_id": "synthetic-replacement"})
    acl = tmp_path / "operator-acl.json"
    owner, editor = "synthetic-local-owner", "synthetic-local-editor"
    qa._json(acl, {"bearer_tokens": {
        owner: {"role": "owner", "actor_ref": "synthetic-owner"},
        editor: {"role": "editor", "actor_ref": "synthetic-editor"},
    }})
    acl.chmod(0o600)
    alternate = tmp_path / "alternate-acl.json"
    alternate.write_bytes(acl.read_bytes())
    alternate.chmod(0o600)
    base = ("--instance-dir", source)
    request = ("--link-file", incoming)
    undo = ("--link-id", original["link_id"], "--reason", "WRONG_PERSON")
    before = links.read_bytes()

    rejected = qa._cli("identity-link", *base, *request, "--operator-acl", alternate, operator_token=owner)
    assert rejected.returncode == 1 and "IDENTITY_ADMIN_REQUIRED" in rejected.stderr
    for command, args in (("identity-link", request), ("identity-unmerge", undo)):
        rejected = qa._cli(command, *base, *args, "--operator-acl", acl, operator_token=editor)
        assert rejected.returncode == 1 and "IDENTITY_ADMIN_REQUIRED" in rejected.stderr
    rejected = qa._cli("identity-link", *base, *request, "--operator-acl", acl, operator_token=owner)
    assert rejected.returncode == 1 and "IDENTITY_LINK_REVOKED" in rejected.stderr
    assert links.read_bytes() == before
    assert not (source / "identity_unmerge_ledger.jsonl").exists()


def test_demand_lock_rejection_preserves_ledger(tmp_path):
    from cba_kb.demand_ledger import load_demand_ledger, record_demand_miss, record_supply_stage

    ledger = tmp_path / "demand_ledger.jsonl"
    assert load_demand_ledger(ledger) == []
    record_demand_miss(
        ledger, query_key=qa.PERSON, miss_reason="ENTITY_NOT_FOUND", query_type="resolve_entity",
    )
    before = ledger.read_bytes()
    demand, = load_demand_ledger(ledger)
    assert demand["subject_ref"] == qa.PERSON
    destination = tmp_path / "protected-local-file"
    destination.write_text("synthetic")
    lock = ledger.with_suffix(".jsonl.lock")
    lock.unlink()
    lock.symlink_to(destination)
    with pytest.raises(OSError):
        record_demand_miss(ledger, query_key=qa.PERSON, miss_reason="ENTITY_NOT_FOUND", query_type="resolve_entity")
    supply_lock = tmp_path / "engine_demand_receipts.lock"
    supply_lock.symlink_to(destination)
    with pytest.raises(OSError):
        record_supply_stage(
            ledger, demand_ids={demand["demand_id"]}, published=[{**demand, "attempt_id": 1}],
            snapshot_digest="1" * 64, stage="LOADED",
        )
    assert ledger.read_bytes() == before and destination.read_text() == "synthetic"


def test_loaded_stage_is_written_on_activation_and_hit_requires_matching_snapshot(tmp_path):
    source = qa._base(tmp_path / "source")
    ledger = tmp_path / "demand_ledger.jsonl"
    args = {"query": "CBA_PLAYER_ID:000253"}
    assert qa._call(qa._server(source, ledger=ledger), "resolve_entity", args)["status"] == "NOT_FOUND"
    demand, = jsonl_rows(ledger.read_bytes())
    out = tmp_path / "out"
    refresh(source, out)
    manager = ShardedHotReloadManager(shard_dir=out / "shards", demand_ledger_path=ledger)
    live = server(manager.initial_load())

    qa._jsonl(source / "identity_links.jsonl", [qa._link(source, "CBA_PLAYER_ID", "000253")])
    qa._jsonl(source / "demand_receipts.jsonl", [{
        "demand_id": demand["demand_id"], "attempt_id": 1, "stage": "PUBLISHED",
        "producer": "collector", "status": "SUCCEEDED", "result_ref": "synthetic-publish-activation",
    }])
    refresh(source, out)
    receipts = ledger.with_name("engine_demand_receipts.jsonl")
    candidate = manager.prepare_candidate()
    assert not receipts.exists()
    assert manager.activate_candidate(live, candidate)["reloaded"]
    loaded, = jsonl_rows(receipts.read_bytes())
    assert loaded["stage"] == "LOADED"

    qa._json(source / "operational_checkpoint.json", {
        "release_id": "req253-different", "target_season": qa.ACTIVE_SEASON, "observed_until": qa.CUTOFF,
    })
    refresh(source, out)
    assert manager.maybe_reload(live, force=True)["reloaded"]
    assert qa._call(live, "resolve_entity", args)["status"] == "RESOLVED"
    assert jsonl_rows(receipts.read_bytes()) == [loaded]


def test_historical_aliases_and_bio_gaps_follow_subject_and_cutoff(tmp_path):
    source = qa._base(tmp_path / "source")
    registry = source / "person_registry.json"
    doc = json.loads(registry.read_bytes())
    doc["persons"][0]["aliases"] = [
        "岑中卫", {"alias": "岑资深", "known_time": qa.EARLY},
        {"alias": "岑后卫", "known_time": qa.LATE},
    ]
    qa._json(registry, doc)
    bio = source / "person_bio_profiles.json"
    qa._json(bio, {"profiles": {
        qa.PERSON: {"biography": "Synthetic unknown date"},
        qa.HOMONYM: {"biography": "Synthetic unrelated unknown date"},
    }})
    args = {"person_uid": qa.PERSON, "sections": ["summary", "bio"], "as_of": qa.CUTOFF}
    result = qa._call(qa._server(source), "get_person_dossier", args)
    assert result["summary"]["aliases"] == ["岑中卫", "岑资深"]
    assert result["bio"] == {} and result["gap_count"] == 1


def test_shard_builder_excludes_attestation_keys(tmp_path, monkeypatch):
    source = qa._base(tmp_path / "source")
    default = source / ".local-output.shard-attestation-key"
    configured = source / "deployment-authority"
    default.write_bytes(b"a" * 32)
    configured.write_bytes(b"b" * 32)
    monkeypatch.setenv("CBA_KB_SHARD_ATTESTATION_KEY_FILE", str(configured))
    bundle = tmp_path / "bundle"
    build_sharded_bundle(source, bundle)
    files = load_sharded_file_map(bundle)
    assert default.name not in files and configured.name not in files
