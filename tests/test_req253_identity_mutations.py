"""Regression coverage for the identity mutation CLI and its write boundaries."""

import hashlib
import json
import sys

import pytest

from cba_kb.cli import main


@pytest.fixture
def identity_cli(tmp_path, monkeypatch):
    instance = tmp_path / "synthetic-store"
    instance.mkdir(mode=0o700)
    acl = tmp_path / "owner.json"
    acl.write_text(json.dumps({
        "bearer_tokens": {"synthetic-owner-fixture": {"actor_ref": "test-operator", "role": "owner"}},
    }))
    acl.chmod(0o600)
    monkeypatch.setenv("CBA_KB_IDENTITY_ADMIN_ACL", str(acl))
    monkeypatch.setenv("CBA_KB_IDENTITY_ADMIN_TOKEN", "synthetic-owner-fixture")

    def call(command, *args, operator_acl=acl):
        monkeypatch.setattr(sys, "argv", [
            "cba-kb", "--root", str(tmp_path), command, "--instance-dir", str(instance),
            "--operator-acl", str(operator_acl), *map(str, args),
        ])
        try:
            main()
        except SystemExit as exc:
            return exc.code
        return 0

    return instance, acl, call


def test_cli_identity_mutation_is_idempotent_and_revocation_survives_changed_link_id(
    identity_cli, tmp_path, capsys,
):
    instance, _, call = identity_cli
    source = b"Synthetic identity evidence."
    digest = hashlib.sha256(source).hexdigest()
    evidence = instance / "evidence"
    evidence.mkdir()
    (evidence / f"{digest}.txt").write_bytes(source)
    link = {
        "schema": "cba-kb.identity-link.v1",
        "link_id": "synthetic-first-link",
        "external_system": "WIKIDATA_QID",
        "external_id": "Q253",
        "person_uid": "PERS-SYNTHETIC-253",
        "confidence_tier": "AUTHORITATIVE_ID",
        "evidence_sha256": digest,
        "known_time": "2026-10-10T00:00:00Z",
        "status": "ACTIVE",
    }
    incoming = tmp_path / "incoming.json"
    incoming.write_text(json.dumps(link))
    stored = instance / "identity_links.jsonl"
    ledger = instance / "identity_unmerge_ledger.jsonl"

    assert call("identity-link", "--link-file", incoming) == 0
    original = stored.read_bytes()
    assert json.loads(original) == link
    assert call("identity-link", "--link-file", incoming) == 0
    assert stored.read_bytes() == original

    incoming.write_text(json.dumps(dict(link, person_uid="PERS-SYNTHETIC-254")))
    assert call("identity-link", "--link-file", incoming) == 1
    assert "IDENTITY_LINK_ID_CONFLICT" in capsys.readouterr().err
    assert stored.read_bytes() == original

    assert call("identity-unmerge", "--link-id", link["link_id"], "--reason", "WRONG_PERSON") == 0
    audit = ledger.read_bytes()
    assert json.loads(audit)["actor_ref"] == "test-operator"
    assert call("identity-unmerge", "--link-id", link["link_id"], "--reason", "WRONG_PERSON") == 0
    assert ledger.read_bytes() == audit

    incoming.write_text(json.dumps(dict(link, link_id="synthetic-replayed-link")))
    assert call("identity-link", "--link-file", incoming) == 1
    assert "IDENTITY_LINK_REVOKED" in capsys.readouterr().err
    assert stored.read_bytes() == original
    assert ledger.read_bytes() == audit


def test_cli_rejects_alternate_or_readable_acl_before_mutation(identity_cli, tmp_path, capsys):
    instance, acl, call = identity_cli
    alternate = tmp_path / "alternate.json"
    alternate.write_bytes(acl.read_bytes())
    alternate.chmod(0o600)
    args = ("--link-id", "synthetic-id", "--reason", "WRONG_PERSON")
    assert call("identity-unmerge", *args, operator_acl=alternate) == 1
    assert "IDENTITY_ADMIN_REQUIRED" in capsys.readouterr().err
    acl.chmod(0o644)
    assert call("identity-unmerge", *args) == 1
    assert "IDENTITY_ADMIN_REQUIRED" in capsys.readouterr().err
    assert list(instance.iterdir()) == []
