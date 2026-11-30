"""Additional failure and recovery cases for the REQ-254 handoff."""
from hashlib import sha256
import json

import pytest

from acceptance import test_req253_league_wide_identity_events_known_time_and_portal as qa
from test_tolerant_reader_handoff import manifest, refresh, sharded
from cba_kb.mcp_tools import KnowledgeDataset


def test_duplicate_manifest_key_cannot_use_a_valid_legacy_manifest(tmp_path):
    source = qa._base(tmp_path / "source")
    legacy = {"schema": "qa-legacy", "shared_core": {}, "shards": {}}
    digest = sha256(json.dumps(legacy, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    qa._json(source / "collector_shard_manifest.json", {**legacy, "manifest_sha256": digest})
    path = manifest(source)
    duplicate = path.read_text().replace('"contract_version":', '"contract_version": "0.2.0", "contract_version":', 1)
    path.write_text(duplicate)
    with pytest.raises(ValueError, match="DUPLICATE_SNAPSHOT_MANIFEST_KEY"):
        refresh(source, tmp_path / "out")
    with pytest.raises(ValueError, match="DUPLICATE_SNAPSHOT_MANIFEST_KEY"):
        KnowledgeDataset.from_data_dir(source)


def test_current_cannot_select_a_directory_outside_controlled_root(tmp_path):
    external = qa._base(tmp_path / "external")
    manifest(external)
    root = tmp_path / "batches"
    root.mkdir()
    (root / "current").symlink_to("../external", target_is_directory=True)
    with pytest.raises(ValueError, match="INVALID_SNAPSHOT_CURRENT"):
        refresh(root, tmp_path / "out")
    with pytest.raises(ValueError, match="INVALID_SNAPSHOT_CURRENT"):
        KnowledgeDataset.from_data_dir(root)


def test_inline_revocation_is_preserved_when_old_snapshot_replays(tmp_path):
    source, out = qa._base(tmp_path / "source"), tmp_path / "out"
    link = qa._link(source, "FIBA_ID", "qa254inline")
    path = source / "identity_links.jsonl"
    qa._jsonl(path, [{**link, "status": "UNMERGED"}])
    refresh(source, out)
    qa._jsonl(path, [link])
    refresh(source, out)
    restored = KnowledgeDataset.from_sharded_dir(out / "shards")
    assert not restored.identity_links.lookup("FIBA_ID", "qa254inline")


def test_mcp_demand_export_recovers_incomplete_tail(tmp_path):
    source = qa._base(tmp_path / "source")
    local = tmp_path / "local" / "demand_ledger.jsonl"
    export = local.parent / "handoff" / local.name
    query = {"query": qa.PERSON + "-missing", "entity_kind": "person"}
    assert qa._call(qa._server(source, ledger=local), "resolve_entity", query)["status"] == "NOT_FOUND"
    prefix = export.read_bytes()
    with export.open("ab") as stream:
        stream.write(b'{"unfinished":')
    assert qa._call(qa._server(source, ledger=local), "resolve_entity", query)["status"] == "NOT_FOUND"
    assert export.read_bytes().startswith(prefix)
    assert [json.loads(line)["hit_count"] for line in export.read_bytes().splitlines()] == [1, 2]


def test_external_publish_diagnostic_does_not_generate_engine_receipts(tmp_path):
    source, out = qa._base(tmp_path / "source"), tmp_path / "out"
    demand = tmp_path / "local" / "demand_ledger.jsonl"
    subject = qa.PERSON + "-missing"
    args = {"query": subject, "entity_kind": "person"}
    qa._call(qa._server(source, ledger=demand), "resolve_entity", args)
    req = json.loads(demand.read_bytes())
    qa._jsonl(source / "demand_receipts.jsonl", [{
        "status": "PUBLISHED", "demand_id": req["demand_id"], "attempt_id": 1,
        "result_ref": subject, "producer": "collector",
    }])
    assert refresh(source, out)["demand_receipts_quarantined"] == {"EXTERNAL_PUBLISHED": 1}
    assert qa._call(sharded(out, demand), "resolve_entity", args)["status"] == "NOT_FOUND"
    assert not demand.with_name("engine_demand_receipts.jsonl").exists()


def test_current_accepts_collector_v074_snapshot_layout(tmp_path):
    root, out = tmp_path / "runtime", tmp_path / "out"
    batch = qa._base(root / "snapshots" / "batch-qa254", release="batch-qa254")
    path = manifest(batch)
    (root / "current").symlink_to("snapshots/batch-qa254", target_is_directory=True)
    loaded = KnowledgeDataset.from_data_dir(root)
    assert loaded.release_id == "batch-qa254"
    assert refresh(root, out)["source_manifest_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert qa._call(sharded(out), "kb_status", {})["release_id"] == "batch-qa254"


def test_current_rejects_a_symlinked_snapshots_directory(tmp_path):
    root = tmp_path / "runtime"
    batch = qa._base(tmp_path / "external" / "batch-qa254")
    manifest(batch)
    root.mkdir()
    (root / "snapshots").symlink_to(batch.parent, target_is_directory=True)
    (root / "current").symlink_to("snapshots/batch-qa254", target_is_directory=True)
    with pytest.raises(ValueError, match="INVALID_SNAPSHOT_CURRENT"):
        KnowledgeDataset.from_data_dir(root)
