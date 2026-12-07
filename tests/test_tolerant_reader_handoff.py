"""Synthetic acceptance for the REQ-254 file handoff."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from threading import Event

import pytest

from acceptance import test_req253_league_wide_identity_events_known_time_and_portal as qa
from cba_kb import instance_refresh
from cba_kb.identity_links import mutate_identity
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset


def refresh(source, out):
    return instance_refresh.refresh_instance_shards(source, out, build_single_bundle=False)


def events(server, tier="owner"):
    return qa._event_ids(qa._call(server, qa.EVENTS, {"person_uid": qa.PERSON}, tier))


def sharded(out, ledger=None):
    return TieredKnowledgeMCPServer(
        KnowledgeDataset.from_sharded_dir(out / "shards", demand_ledger_path=ledger), acl=qa._acl()
    )


def rename_original(source, digest, suffix):
    old = source / "evidence" / f"{digest}.txt"
    return old.rename(old.with_suffix(f".{suffix}"))


def manifest(source, collector=True):
    hashes = {
        path.relative_to(source).as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in source.rglob("*") if path.is_file() and path.name != "manifest.json"
    }
    if collector:
        value = {"contract_version": "0.2.0", "batch_id": source.name, "files_sha256": hashes}
    else:
        value = {"schema_version": "1", "files": hashes}
    path = source / "manifest.json"
    qa._json(path, {**value, "extra_metadata": True})
    return path


@pytest.mark.parametrize("suffix", ["txt", "json", "PDF", "html", "md", "xml", "csv", "bin"])
def test_a01_originals_through_mutation_refresh_and_mcp(tmp_path, monkeypatch, suffix):
    source = qa._base(tmp_path / "source")
    row, link = qa._event(source), qa._link(source, "FIBA_ID", "qa254")
    qa._jsonl(source / "official_events.jsonl", [row])
    for digest in (row["raw_sha256"], link["evidence_sha256"]):
        rename_original(source, digest, suffix)
    acl, payload = tmp_path / "operator-acl.json", tmp_path / "link.json"
    qa._json(acl, {"bearer_tokens": {"synthetic-owner": {"role": "owner", "actor_ref": "qa"}}})
    acl.chmod(0o600)
    qa._json(payload, link)
    monkeypatch.setenv("CBA_KB_IDENTITY_ADMIN_TOKEN", "synthetic-owner")
    monkeypatch.setenv("CBA_KB_IDENTITY_ADMIN_ACL", str(acl))
    assert mutate_identity(source, acl, link_file=payload)["status"] == "ACTIVE"
    assert KnowledgeDataset.from_data_dir(source).identity_links.lookup("FIBA_ID", "qa254") == {qa.PERSON}
    assert events(qa._server(source)) == {"event-01"}
    out = tmp_path / "out"
    refresh(source, out)
    assert events(sharded(out)) == {"event-01"}
    assert not list(out.rglob("evidence"))
    assert not list(out.rglob(f'{row["raw_sha256"]}.{suffix}'))


@pytest.mark.parametrize("damage", ["symlink-file", "symlink-directory", "duplicate-bad"])
def test_a02_unsafe_original_is_rejected_by_load_and_refresh(tmp_path, damage):
    source = qa._base(tmp_path / "source")
    row = qa._event(source)
    qa._jsonl(source / "official_events.jsonl", [row])
    out = tmp_path / "out"
    refresh(source, out)
    receipt = (out / "refresh_receipt.json").read_bytes()
    original = source / "evidence" / f'{row["raw_sha256"]}.txt'
    if damage == "symlink-file":
        target = original.rename(tmp_path / "original")
        original.symlink_to(target)
    elif damage == "symlink-directory":
        target = original.parent.rename(tmp_path / "originals")
        original.parent.symlink_to(target, target_is_directory=True)
    else:
        original.with_suffix(".pdf").write_bytes(b"wrong synthetic bytes")
    with pytest.raises(ValueError, match="SYMLINK|EVIDENCE"):
        KnowledgeDataset.from_data_dir(source)
    with pytest.raises(ValueError, match="SYMLINK|EVIDENCE"):
        refresh(source, out)
    assert (out / "refresh_receipt.json").read_bytes() == receipt


@pytest.mark.parametrize("tier", qa.TIERS)
@pytest.mark.parametrize("rights", [True, False, None])
def test_a03_visibility_defaults_and_strict_values(tmp_path, tier, rights):
    source = qa._base(tmp_path / "source")
    rows = []
    choices = [None, None, "public_safe", "club_media", "internal_full", "", "unknown", []]
    for number, visibility in enumerate(choices, 1):
        row = qa._event(source, number=number, visibility=visibility)
        if number == 1:
            del row["visibility"]
        if rights is None:
            del row["rights"]
        else:
            row["rights"] = {"public_export_allowed": rights}
        rows.append(row)
    qa._jsonl(source / "official_events.jsonl", rows)
    expected = {"event-01", "event-02", "event-03", "event-04", "event-05"} if tier in (
        "owner", "club_scout"
    ) else set()
    if rights is True and tier in ("public", "club_media"):
        expected.add("event-03")
        if tier == "club_media":
            expected.add("event-04")
    assert events(qa._server(source), tier) == expected


def test_a04_external_receipts_are_diagnostic_and_conflict_keeps_old(tmp_path):
    source, out = qa._base(tmp_path / "source"), tmp_path / "out"
    refresh(source, out)
    path = source / "demand_receipts.jsonl"
    row = {"demand_id": "demand-qa254", "attempt_id": 1, "stage": "COLLECTED",
           "status": "SUCCEEDED", "producer": "collector", "result_ref": "batch-qa254"}
    qa._jsonl(path, [
        {"status": "COLLECTED"}, {"status": "PUBLISHED"}, {"unknown": True},
        row, {**row, "extension": "ignored"},
    ])
    with path.open("ab") as handle:
        handle.write(b"{broken json\n")
    receipt = refresh(source, out)
    assert receipt["demand_receipts_quarantined"] == {
        "EXTERNAL_COLLECTED": 1, "EXTERNAL_PUBLISHED": 1, "UNKNOWN_FORMAT": 1, "INVALID_JSON": 1,
    }
    assert json.loads((out / "staging" / path.name).read_bytes()) == row
    sharded(out)
    old = (out / "refresh_receipt.json").read_bytes()
    qa._jsonl(path, [{**row, "result_ref": "conflicting-batch"}])
    with pytest.raises(ValueError, match="CONFLICTING_DEMAND_RECEIPT"):
        refresh(source, out)
    assert (out / "refresh_receipt.json").read_bytes() == old
    qa._jsonl(path, [{"stage": "PUBLISHED", "status": "PUBLISHED"}])
    with pytest.raises(ValueError, match="INVALID_DEMAND_RECEIPT"):
        refresh(source, out)


@pytest.mark.parametrize("collector", [True, False])
@pytest.mark.parametrize("damage", ["hash", "missing", "unlisted", "../outside", "/absolute", "version"])
def test_a05_declarations_are_verified_before_refresh_and_load(tmp_path, collector, damage):
    source, out = qa._base(tmp_path / "source"), tmp_path / "out"
    path = manifest(source, collector)
    first = refresh(source, out)
    assert first["source_manifest_sha256"] == sha256(path.read_bytes()).hexdigest()
    content = json.loads(path.read_bytes())
    files = content["files_sha256" if collector else "files"]
    member = "organization_profiles.json"
    if damage == "hash":
        files[member] = "0" * 64
    elif damage == "missing":
        (source / member).unlink()
    elif damage == "unlisted":
        del files[member]
    elif damage == "version":
        content["contract_version" if collector else "schema_version"] = "999"
    else:
        files[damage] = "0" * 64
    qa._json(path, content)
    old = (out / "refresh_receipt.json").read_bytes()
    with pytest.raises(ValueError, match="MANIFEST|SNAPSHOT"):
        refresh(source, out)
    with pytest.raises(ValueError, match="MANIFEST|SNAPSHOT"):
        KnowledgeDataset.from_data_dir(source)
    assert (out / "refresh_receipt.json").read_bytes() == old


def test_a06_current_is_pinned_and_source_digests_are_distinct(tmp_path, monkeypatch):
    root, out = tmp_path / "batches", tmp_path / "out"
    a, b = (qa._base(root / item, release=item) for item in ("batch-a", "batch-b"))
    core = {"schema": "qa-legacy", "shards": {}, "shared_core": {}}
    digest = sha256(json.dumps(core, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    qa._json(a / "collector_shard_manifest.json", {**core, "manifest_sha256": digest})
    qa._json(a / "shard_manifest.json", {"source_only": True})
    path = manifest(a)
    manifest(b)
    current = root / "current"
    current.symlink_to(a.name, target_is_directory=True)
    original = instance_refresh._build_refresh_output
    entered, proceed = Event(), Event()

    def pause(*args, **kwargs):
        entered.set()
        assert proceed.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(instance_refresh, "_build_refresh_output", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(refresh, root, out)
        try:
            assert entered.wait(10)
            next_link = root / ".next"
            next_link.symlink_to(b.name, target_is_directory=True)
            next_link.replace(current)
        finally:
            proceed.set()
        receipt = future.result(timeout=20)
    assert receipt["source_manifest_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert receipt["collector_manifest_sha256"] == digest
    engine = sha256((out / "shards" / "shard_manifest.json").read_bytes()).hexdigest()
    assert receipt["shard_manifest_sha256"] == engine
    assert len({engine, digest, receipt["source_manifest_sha256"]}) == 3
    assert qa._call(sharded(out), "kb_status", {})["release_id"] == "batch-a"


def test_a07_revocation_survives_rollback_and_bad_row_preserves_previous(tmp_path):
    source, out = qa._base(tmp_path / "source"), tmp_path / "out"
    qa._jsonl(source / "identity_links.jsonl", [qa._link(source, "FIBA_ID", "qa254")])
    revocation = {"external_system": "FIBA_ID", "external_id": "qa254", "person_uid": qa.PERSON,
                  "operated_at": qa.EARLY}
    path = source / "identity_unmerge_ledger.jsonl"
    qa._jsonl(path, [revocation, revocation])
    refresh(source, out)
    path.unlink()
    refresh(source, out)
    dataset = KnowledgeDataset.from_sharded_dir(out / "shards")
    assert not dataset.identity_links.lookup("FIBA_ID", "qa254")
    old = (out / "refresh_receipt.json").read_bytes()
    qa._jsonl(path, [{**revocation, "operated_at": "yesterday"}])
    with pytest.raises(ValueError, match="REVOCATION"):
        refresh(source, out)
    assert (out / "refresh_receipt.json").read_bytes() == old


def test_a08_mcp_demand_export_is_separate_append_only(tmp_path):
    source = qa._base(tmp_path / "source")
    ledger = tmp_path / "local" / "demand_ledger.jsonl"
    exported = ledger.parent / "handoff" / ledger.name
    query = {"query": "PERS-a253f1e002530899", "entity_kind": "person"}
    assert qa._call(qa._server(source, ledger=ledger), "resolve_entity", query)["status"] == "NOT_FOUND"
    assert exported.is_file(), "A real MCP miss must reach the separate Collector handoff"
    first = exported.read_bytes()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(qa._call, qa._server(source, ledger=ledger), "resolve_entity", query)
                   for _ in range(2)]
        assert all(future.result()["status"] == "NOT_FOUND" for future in futures)
    rows = [json.loads(line) for line in exported.read_bytes().splitlines()]
    assert exported.read_bytes().startswith(first)
    assert [row["hit_count"] for row in rows] == [1, 2, 3]
    assert len({row["demand_id"] for row in rows}) == 1
    assert set(rows[0]) == {"schema", "demand_id", "query_type", "subject_ref", "miss_reason",
                            "season_hint", "first_seen_utc", "last_seen_utc", "hit_count"}
    assert json.loads(ledger.read_bytes())["hit_count"] == 3


def test_a09_agents_original_prefix_is_preserved():
    root = Path(__file__).resolve().parents[1]
    actual = (root / "AGENTS.md").read_bytes()
    prefix = actual[:4770]
    assert sha256(prefix).hexdigest() == "e0ed981205e080793a0c3d79f23a5446268e4160e8b78897b3466e3279303da9"
    assert 1 <= len(actual[len(prefix):].splitlines()) <= 10


def test_a10_collector_versioned_package_through_engine_only_cli(tmp_path):
    source, out = qa._base(tmp_path / "batch-qa"), tmp_path / "out"
    qa._jsonl(source / "official_events.jsonl", [qa._event(source)])
    path = manifest(source)
    result = qa._cli("refresh-instance-shards", "--instance-dir", source, "--output-dir", out,
                     "--no-single-bundle")
    qa._ok(result, "Versioned synthetic package refreshes with Engine alone")
    receipt = json.loads((out / "refresh_receipt.json").read_bytes())
    assert receipt["source_manifest_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert events(sharded(out)) == {"event-01"}
