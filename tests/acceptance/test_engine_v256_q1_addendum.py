"""Q1 re-freeze acceptance using the original synthetic fixture helpers."""
from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
from html.parser import HTMLParser
import json
from pathlib import Path
import subprocess
from urllib.parse import unquote, urlsplit

import pytest

from test_engine_v256_stage_a import (
    DOMESTIC, GD, SEASON, STORY_TITLE, STORY_URL, _call, _club, _evidence,
    _manifest, _ok, _person, _run, _source, _story, _tree, _wire, _write,
)

OUTCOMES = {
    "engineering", "file_contract", "real_import", "content_fidelity",
    "production_deployment", "data_coverage", "joint_e2e",
}
TIERS = {"public", "club_media", "club_scout", "owner"}


def _digest(root, exclude_receipt=False):
    index = _tree(root)
    if exclude_receipt:
        index.pop("refresh_receipt.json", None)
    encoded = json.dumps(index, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return sha256(encoded).hexdigest()


def _date(value):
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert timestamp.utcoffset() == timedelta(0)
    return timestamp


def _history(root):
    _source(root)
    story = _story(root)
    _write(root, "story_records.jsonl", [story])
    return story


def _dossier(out):
    return _call(out, "get_person_dossier", {"person_uid": DOMESTIC, "sections": ["stories"]})


def _assert_redacted(text, *values):
    for value in values:
        assert str(value) not in text


def test_q1_01_receipt_binds_committed_tree_exact_head_and_independent_outcomes(tmp_path):
    wire, out = tmp_path / "latest-synthetic-private-root", tmp_path / "protected-output"
    batch = _wire(wire)
    _ok(_run(wire, out))
    prior_digest = _digest(out, exclude_receipt=True)
    source_digest = _digest(batch)
    result = _run(wire, out)
    receipt = _ok(result)
    persisted = (out / "refresh_receipt.json").read_text()
    assert json.loads(persisted) == receipt
    repo = Path(__file__).resolve().parents[2]
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    assert receipt.get("engine_sha") == head, "Published refresh receipt does not bind the Engine HEAD"
    assert receipt["schema"] == "cba-kb.instance-refresh-receipt.v2"
    assert receipt["contract_versions"]["collector_snapshot"] == "0.2.0"
    assert isinstance(receipt["run_id"], str) and receipt["run_id"]
    assert _date(receipt["utc_started"]) <= _date(receipt["utc_finished"])
    assert receipt["scope"]["kind"] == "LOCAL_REFRESH"
    inputs = receipt["inputs"]
    assert inputs["batch_id"] == batch.name
    assert inputs["source_manifest_sha256"] == sha256((batch / "manifest.json").read_bytes()).hexdigest()
    assert inputs["source_tree_before_sha256"] == inputs["source_tree_after_sha256"] == source_digest
    assert _digest(batch) == source_digest
    assert inputs["prior_output_tree_sha256"] == prior_digest
    assert inputs["history_tree_sha256"] is None
    assert inputs["history_reason"] == "NOT_PROVIDED"
    outputs = receipt["outputs"]
    assert outputs["candidate_tree_sha256"] == outputs["readback_tree_sha256"] == _digest(out, exclude_receipt=True)
    assert outputs["public_site_tree_sha256"] == _digest(out / "public_site")
    assert outputs["cards_tree_sha256"] == _digest(out / "cards")
    assert outputs["shard_manifest_sha256"] == sha256((out / "shards" / "shard_manifest.json").read_bytes()).hexdigest()
    assert outputs["single_bundle_sha256"] is None
    security = receipt["security"]
    assert security["source_integrity"] == security["public_redaction"] == "PASS"
    assert set(security["tier_checks"]) == TIERS
    assert set(security["tier_checks"].values()) == {"PASS"}
    assert receipt["content"]["broken_links"] == 0
    assert receipt["content"]["critical_gaps"] == 0
    assert receipt["replacement"]["entered_publish"] is True
    assert receipt["replacement"]["stage"] == "CONFIRMED"
    assert set(receipt["outcomes"]) == OUTCOMES
    for row in receipt["outcomes"].values():
        assert row["status"] in {"PASS", "FAIL", "PENDING", "NOT_APPLICABLE"}
        assert row["scope"]
        assert row.get("reason") or row.get("evidence")
    for key in ("real_import", "production_deployment", "data_coverage", "joint_e2e"):
        assert receipt["outcomes"][key]["status"] != "PASS"
    evidence = next((batch / "evidence").glob("*.txt")).read_text()
    _assert_redacted(persisted + result.stdout + result.stderr, tmp_path, evidence, "source_keys", "target_key")


def test_q1_01_history_receipt_hashes_separate_read_only_inputs(tmp_path):
    history, wire, out = tmp_path / "history", tmp_path / "latest", tmp_path / "portal"
    _history(history)
    batch = _wire(wire)
    original_history, original_source = _digest(history), _digest(batch)
    receipt = _ok(_run(wire, out, "--history-dir", history))
    inputs = receipt["inputs"]
    assert inputs["history_tree_sha256"] == original_history
    assert inputs["history_tree_before_sha256"] == inputs["history_tree_after_sha256"] == original_history
    assert inputs["source_tree_before_sha256"] == inputs["source_tree_after_sha256"] == original_source
    assert _digest(history) == original_history and _digest(batch) == original_source
    assert STORY_TITLE in _club(out, GD)
    _assert_redacted((out / "refresh_receipt.json").read_text(), history, wire)


def test_q1_01_failure_diagnostic_omits_private_values(tmp_path):
    good, bad, out = tmp_path / "good", tmp_path / "bad", tmp_path / "portal"
    _wire(good)
    bad_batch = _wire(bad)
    _ok(_run(good, out))
    before = _tree(out)
    sentinel = "private_fixture_attachment_do_not_emit"
    _write(bad_batch, f"{sentinel}.json", {"marker": "not_for_public_output"})
    failed = _run(bad, out)
    assert failed.returncode == 1
    assert _tree(out) == before
    _assert_redacted(failed.stderr + failed.stdout, bad_batch, sentinel, "not_for_public_output")


def _assert_revoked(out):
    for path in (
        out / "public_site" / "clubs" / GD.lower() / "index.html",
        out / "public_site" / "persons" / f"{DOMESTIC.lower()}.html",
    ):
        if path.is_file():
            _assert_redacted(path.read_text(), STORY_TITLE, STORY_URL)
    if (out / "shards" / "shard_manifest.json").is_file():
        public = json.dumps(_dossier(out), ensure_ascii=False)
        _assert_redacted(public, STORY_TITLE, STORY_URL)


@pytest.mark.parametrize("rejection", ["malformed-input", "candidate-audit"])
def test_q1_02_old_output_cannot_serve_revoked_web_or_mcp_content_on_failure(tmp_path, rejection):
    old, bad, out = tmp_path / "old", _source(tmp_path / "bad"), tmp_path / "portal"
    story = _history(old)
    _ok(_run(old, out))
    assert STORY_TITLE in _club(out, GD) and STORY_TITLE in _person(out, DOMESTIC)
    assert STORY_TITLE in json.dumps(_dossier(out), ensure_ascii=False)
    details = "fixture private license withdrawal original"
    evidence = _evidence(bad, details)
    _write(bad, "public_rights_revocations.jsonl", [{
        "schema": "cba-kb.public-rights-revocation.v1", "operation_id": "qa256-revoke-round2",
        "domain": "story", "record_id": story["story_id"], "organization_id": GD,
        "channels": ["public_site", "mcp_public"], "operated_at": "2026-11-21T00:00:00Z",
        "source_url": "https://records.engine256.test/revocation", "raw_sha256": evidence,
    }])
    injection = None
    if rejection == "malformed-input":
        _write(bad, "registration_roster.jsonl", [[]])
    else:
        injection = """
from cba_kb import cli, instance_refresh

def fail_audit(**kwargs):
    raise ValueError("AUDIT_BROKEN_INTERNAL_LINKS:1")

instance_refresh._run_deterministic_audits = fail_audit
cli.main()
"""
    _manifest(bad)
    failed = _run(bad, out, injection=injection)
    assert failed.returncode == 1, "Unsafe candidate was reported as successful"
    _assert_revoked(out)
    assert "PUBLIC_SCOPE_BLOCKED" in failed.stderr
    _assert_redacted(failed.stderr + failed.stdout, tmp_path, details, story["story_id"])
    _ok(_run(old, out))
    assert _club(out, GD) and _person(out, DOMESTIC)
    assert "stories" in _dossier(out)
    _assert_revoked(out)


class _Links(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.hrefs = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href")
        if tag == "a" and href:
            self.hrefs.append(href)


def _links(page, target):
    for href in _Links(page.read_text()).hrefs:
        parsed = urlsplit(href)
        if not parsed.scheme and not parsed.netloc and (page.parent / unquote(parsed.path)).resolve() == target.resolve():
            return True
    return False


def _candidate_fault(marker, fault):
    # Run the real renderer first; alter only the private candidate, then observe the real publish boundary.
    return f"""
from pathlib import Path
from cba_kb import cli, instance_refresh
render = instance_refresh.build_multi_club_public_site
publish = instance_refresh.publish_directory

def render_with_fault(*args, **kwargs):
    receipt = render(*args, **kwargs)
    site = Path(kwargs["output_dir"])
    {fault}
    return receipt

def watch(candidate, target):
    Path({str(marker)!r}).touch()
    publish(candidate, target)

instance_refresh.build_multi_club_public_site = render_with_fault
instance_refresh.publish_directory = watch
cli.main()
"""


def test_q1_03_protected_navigation_and_broken_candidate_never_reach_publish(tmp_path):
    old, out = tmp_path / "source", tmp_path / "portal"
    _history(old)
    _ok(_run(old, out))
    site = out / "public_site"
    home = site / "index.html"
    club = site / "clubs" / GD.lower() / "index.html"
    person = site / "persons" / f"{DOMESTIC.lower()}.html"
    assert _links(home, club) and _links(club, person) and person.is_file()
    before = _tree(out)
    marker = tmp_path / "publish-called"
    fault = """page = site / "index.html"
    page.write_text(page.read_text().replace("</body>", '<a href="missing-synthetic-page.html">missing</a></body>'))"""
    failed = _run(old, out, injection=_candidate_fault(marker, fault))
    assert not marker.exists(), "Rendered candidate with a broken internal link reached publish_directory"
    assert failed.returncode == 1 and "AUDIT_BROKEN_INTERNAL_LINKS" in failed.stderr
    assert _tree(out) == before
    _assert_redacted(failed.stderr, tmp_path, "missing-synthetic-page.html")


def test_q1_03_public_record_gap_never_reaches_publish(tmp_path):
    source, out = tmp_path / "source", tmp_path / "portal"
    _history(source)
    _ok(_run(source, out))
    assert STORY_TITLE in _club(out, GD) and STORY_TITLE in _person(out, DOMESTIC)
    before = _tree(out)
    marker = tmp_path / "publish-called"
    fault = f"""for page in (site / "clubs" / {GD.lower()!r} / "index.html", site / "persons" / {f'{DOMESTIC.lower()}.html'!r}):
        page.write_text(page.read_text().replace({STORY_TITLE!r}, "").replace({STORY_URL!r}, "https://records.engine256.test/other"))"""
    failed = _run(source, out, injection=_candidate_fault(marker, fault))
    assert not marker.exists(), "Candidate lost a protected record in the rendered site and reached publish_directory"
    assert failed.returncode == 1 and "PROTECTED_CONTENT_GAP" in failed.stderr
    assert _tree(out) == before
    _assert_redacted(failed.stderr, tmp_path, STORY_TITLE, STORY_URL)


def test_q1_03_dedup_disposition_has_reason_and_surviving_key_without_new_cli(tmp_path):
    source, out = tmp_path / "source", tmp_path / "portal"
    first = {**_history(source), "event_cluster_key": "qa256-q1-opening"}
    second = {**first, "story_id": "story_a25600000000000000000002"}
    _write(source, "story_records.jsonl", [first, second])
    receipt = _ok(_run(source, out))
    assert receipt["story_count"] == 1
    diff = out / "content_diff.json"
    assert diff.is_file(), "Deduplicated output has no private attribution register"
    merged, = [row for row in json.loads(diff.read_text())["records"] if row["disposition"] == "DEDUPED"]
    assert merged["reason"] == "SAME_EVENT_CLUSTER"
    assert set(merged["source_keys"]) == {first["story_id"], second["story_id"]}
    assert {row["story_id"] for row in _dossier(out)["stories"]} == {merged["target_key"]}
    assert STORY_URL in _club(out, GD)
    _assert_redacted((out / "refresh_receipt.json").read_text(), first["story_id"], second["story_id"])


def test_q1_04_legacy_roster_missing_rights_has_only_authorized_fields(tmp_path):
    wire, out = tmp_path / "latest", tmp_path / "portal"
    batch = _wire(wire)
    path = batch / "registration_roster.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    birthday = "1997-02-16"
    # This synthetic local-trust batch uses the v0.7.5 registration shape.
    for row in rows:
        row.pop("rights")
        row.pop("visibility")
        row["birth_date"] = birthday
    _write(batch, path.name, rows)
    _manifest(batch)
    _ok(_run(wire, out))
    roster = _call(out, "get_club_roster", {"club": GD, "season": SEASON})
    public = json.dumps(roster, ensure_ascii=False) + _club(out, GD) + _person(out, DOMESTIC)
    _assert_redacted(public, birthday, "birth_date")
    assert DOMESTIC in json.dumps(roster["active_roster"]["domestic"]), "Legacy official roster was dropped"
    dossier = _call(out, "get_person_dossier", {"person_uid": DOMESTIC, "sections": ["summary", "bio"]})
    assert DOMESTIC in json.dumps(dossier)
    _assert_redacted(json.dumps(dossier, ensure_ascii=False), birthday, "birth_date")


def test_q1_04_process_exit_before_exchange_recovers_previous_commit(tmp_path):
    old, new, out = _source(tmp_path / "old"), tmp_path / "new", tmp_path / "portal"
    _history(new)
    _ok(_run(old, out))
    before = _tree(out)
    assert STORY_TITLE not in _club(out, GD)
    injection = """
import os
from cba_kb import cli, instance_refresh

def stop(candidate, target):
    os._exit(74)

instance_refresh.publish_directory = stop
cli.main()
"""
    interrupted = _run(new, out, injection=injection)
    assert interrupted.returncode == 74 and not interrupted.stdout
    assert _tree(out) == before
    retry = _ok(_run(new, out))
    assert retry.get("replacement", {}).get("recovery", {}).get("status") == "CONFIRMED"
    assert retry["replacement"]["recovery"]["outcome"] == "PREVIOUS_RETAINED"
    assert retry["replacement"]["recovery"]["readback_tree_sha256"] == retry["inputs"]["prior_output_tree_sha256"]
    assert STORY_TITLE in _club(out, GD)
