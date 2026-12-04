"""REQ-253 acceptance candidate authored by Codex with synthetic inputs only."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from cba_kb.b5_blind_eval import evaluate_b5_responses
from cba_kb.club_sharding import ShardedHotReloadManager, build_sharded_bundle
from cba_kb.mcp_auth import MCPACLConfig
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset

BASE_SEASON = "2025-2026"
ACTIVE_SEASON = "2026-2027"
CUTOFF = "2026-11-12"
EARLY = "2026-11-12T09:30:00Z"
LATE = "2026-11-13T00:00:00Z"
PERSON = "PERS-a253f1e002530253"
HOMONYM = "PERS-a253f1e002530254"
RETIRED = "PERS-a253f1e002530255"
CLUB = "ORG-CBA-QA-A01"
CLUB_TWO = "ORG-CBA-QA-A02"
PERSON_NAME = "岑南川"
PUBLIC_URL = "https://records.req253.test/notice/req253"
RESTRICTED_MARKER = "Restricted attachment for case 253"
STATS = "query_stats_and_games"
EVENTS = "query_official_events"
EXISTING_TOOLS = {
    "kb_status", "resolve_entity", "get_person_dossier", "get_club_roster",
    STATS, "verify_statement",
}
DOMAINS = (
    "DISCIPLINARY_SUSPENSION", "OFFICIAL_INJURY_REPORT",
    "MID_SEASON_ROSTER_CHANGE", "TOURNAMENT_ROSTER_RESULT",
)
EXTERNAL_IDS = (
    ("CBA_PLAYER_ID", "000253"), ("FIBA_ID", "900253"),
    ("NCAA_ID", "800253"), ("WIKIDATA_QID", "Q9000253"),
    ("DOUYIN_SEC_UID", "MS4wLjABAAAA_QAEngineAcceptance253"),
    ("XHS_USER_ID", "e253b774ca56211f77aa6605"),
)
TIERS = ("public", "club_media", "club_scout", "owner")
BEARER_SCHEME = "Bearer"


def _json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


def _jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def _evidence(root: Path, text: str) -> str:
    data = text.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    path = root / "evidence" / f"{digest}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return digest


def _org(number: int) -> dict:
    return {
        "organization_id": f"ORG-CBA-QA-A{number:02}",
        "canonical_name": f"桐湾第{number:02}篮球俱乐部",
        "short_name": f"桐湾{number:02}", "aliases": [],
        "external_ids": {"cba_team_id": f"{70000 + number}"},
    }


def _person(uid: str, name: str, org: dict, role: str = "PLAYER", season: str = ACTIVE_SEASON) -> dict:
    return {
        "person_uid": uid, "canonical_name": name, "primary_role": role, "roles": [role],
        "current_club": org["short_name"], "primary_club": org["short_name"], "aliases": [],
        "known_time": EARLY,
        "role_tenures": [{
            "role": role, "organization_id": org["organization_id"],
            "organization_name": org["short_name"], "season_start": season,
            "season_end": season, "known_time": EARLY,
        }],
    }


def _base(root: Path, *, release: str = "req253-a", count: int = 2, per_club: int = 0) -> Path:
    orgs = [_org(i) for i in range(1, count + 1)]
    primary = _person(PERSON, PERSON_NAME, orgs[1])
    primary["role_tenures"].insert(0, _person(PERSON, PERSON_NAME, orgs[0], season=BASE_SEASON)["role_tenures"][0])
    persons = [primary, _person(HOMONYM, PERSON_NAME, orgs[0])]
    rosters = []
    if per_club:
        persons.append(_person(RETIRED, "柳北舟", orgs[0], season="2018-2019"))
        for i, org in enumerate(orgs, 1):
            for j in range(per_club):
                person = _person(f"PERS-b253e1a0{(i * 10000 + j):08x}", f"桐湾队员{i:02}号{j:02}", org,
                                 role="COACH" if j == 0 else "PLAYER")
                persons.append(person)
    for person in persons:
        for tenure in person["role_tenures"]:
            rosters.append({
                "person_uid": person["person_uid"], "player_name": person["canonical_name"],
                "organization_id": tenure["organization_id"], "organization_name": tenure["organization_name"],
                "season": tenure["season_start"], "role": tenure["role"], "status": "ACTIVE", "known_time": EARLY,
            })
    for org in orgs:
        _json(root / "clubs" / org["organization_id"] / "club_pack.json", {
            **org, "schema": "cba-kb.club-pack.v1", "club_id": org["short_name"],
            "cba_team_id": org["external_ids"]["cba_team_id"], "seasons": [BASE_SEASON, ACTIVE_SEASON],
        })
    _json(root / "organization_profiles.json", {"schema": "cba-kb.organization.v1", "organizations": orgs})
    _json(root / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    _json(root / "operational_checkpoint.json", {
        "release_id": release, "target_season": ACTIVE_SEASON, "observed_until": "2026-11-14",
    })
    _jsonl(root / "club_season_roster_ledger.jsonl", rosters)
    return root


def _event(root: Path, domain: str = DOMAINS[0], number: int = 1, **overrides) -> dict:
    summary = f"{PERSON_NAME}停赛两场" if domain == DOMAINS[0] else f"桐湾俱乐部公告第{number}条"
    return {
        "schema": "cba-kb.official-event.v1", "event_id": f"event-{number:02}", "revision_id": "1",
        "event_domain": domain, "season": ACTIVE_SEASON, "person_uids": [PERSON], "organization_ids": [CLUB_TWO],
        "occurred_date": "2026-11-11", "known_time": EARLY, "published_at": "2026-11-11T03:00:00Z",
        "captured_at": "2026-11-12T09:00:00Z", "title": f"赛事通告第{number}条", "summary": summary,
        "details": {"games_suspended": 2} if domain == DOMAINS[0] else {},
        "source_url": PUBLIC_URL, "raw_sha256": _evidence(root, summary), "visibility": "public_safe",
        "rights": {"public_export_allowed": True}, **overrides,
    }


def _link(root: Path, system: str, external_id: str, **overrides) -> dict:
    return {
        "schema": "cba-kb.identity-link.v1", "link_id": f"link-{system}", "external_system": system,
        "external_id": external_id, "person_uid": PERSON, "canonical_name": PERSON_NAME,
        "status": "ACTIVE", "confidence_tier": "AUTHORITATIVE_ID", "known_time": EARLY,
        "evidence_sha256": _evidence(root, f"Official cross-reference {system} {external_id} identifies {PERSON}"),
        **overrides,
    }


def _acl() -> MCPACLConfig:
    return MCPACLConfig(anonymous_tier="public", bearer_tokens={f"qa-credential-{tier}": tier for tier in TIERS[1:]})


def _message(method: str, params: dict | None = None, *, ident: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}


def _server(root: Path, *, ledger: Path | None = None) -> TieredKnowledgeMCPServer:
    return TieredKnowledgeMCPServer(KnowledgeDataset.from_data_dir(root, demand_ledger_path=ledger), acl=_acl())


def _http(server, message: dict, tier: str = "public") -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if tier != "public":
        headers["Authorization"] = f"{BEARER_SCHEME} qa-credential-{tier}"
    status, _, body = handle_mcp_http_request("POST", "/mcp", headers, json.dumps(message), server=server, acl=_acl())
    assert status == 200, f"Existing MCP HTTP transport rejected request: {status} {body!r}"
    return json.loads(body)


def _unwrap(response: dict, expectation: str) -> dict:
    assert "error" not in response, f"{expectation}: {response.get('error')}"
    result = response["result"]
    assert not result["isError"], f"{expectation}: {result.get('content')}"
    return json.loads(result["content"][0]["text"])


def _rpc(server, name: str, arguments: dict, tier: str = "public") -> dict:
    return _http(server, _message("tools/call", {"name": name, "arguments": arguments}), tier)


def _call(server, name: str, arguments: dict, tier: str = "public") -> dict:
    return _unwrap(_rpc(server, name, arguments, tier), f"REQ-253 requires {name} with {arguments}")


def _error(response: dict) -> bool:
    return "error" in response or response.get("result", {}).get("isError", False)


def _cli(*args, input_text: str | None = None, operator_token: str | None = None) -> subprocess.CompletedProcess[str]:
    src = Path(__file__).resolve().parents[2] / "src"
    env = {"PATH": os.defpath, "PYTHONPATH": str(src), "PYTHONUTF8": "1", "CBA_KB_MCP_ROLE": "public"}
    if operator_token is not None:
        env["CBA_KB_IDENTITY_ADMIN_TOKEN"] = operator_token
    return subprocess.run([sys.executable, "-m", "cba_kb.cli", *map(str, args)],
                          input=input_text, capture_output=True, text=True, env=env, timeout=40, check=False)


def _ok(result: subprocess.CompletedProcess, expectation: str) -> None:
    assert result.returncode == 0, f"{expectation}: {result.stderr[-1200:]}"


def _season_stat(uid: str | None, season: str, games: int, points: float, **overrides) -> dict:
    return {
        "person_uid": uid, "player_name": PERSON_NAME, "season": season, "club": "桐湾02",
        "match_type": "常规赛", "games_played": games, "points_per_game": points,
        "rebounds_per_game": 0.0, "assists_per_game": 0.0, **overrides,
    }


def _event_ids(payload: dict) -> set[str]:
    return {event["event_id"] for event in payload["events"]}


@pytest.fixture
def source(tmp_path):
    return _base(tmp_path / "incoming")


def test_e01_weak_name_remains_ambiguous(source):
    server = _server(source)
    result = _call(server, "resolve_entity", {"query": PERSON_NAME, "entity_kind": "person"})
    assert result["status"] == "AMBIGUOUS"
    assert {PERSON, HOMONYM} <= {match["entity_id"] for match in result["matches"]}


@pytest.mark.parametrize("system,external_id", EXTERNAL_IDS)
def test_e01_confirmed_external_id_resolves_in_its_namespace(source, system, external_id):
    _jsonl(source / "identity_links.jsonl", [_link(source, system, external_id)])
    result = _call(_server(source), "resolve_entity", {"query": f"{system}:{external_id}", "entity_kind": "person"})
    assert result["status"] == "RESOLVED", "Authoritative link must be usable through the existing resolver"
    assert result["matches"][0]["entity_id"] == PERSON


def test_e01_unconfirmed_external_identity_does_not_join_same_name_stats(source):
    _jsonl(source / "identity_links.jsonl", [_link(source, "CBA_PLAYER_ID", "000253", confidence_tier="UNDECIDED_HOMONYM")])
    _jsonl(source / "season_stats.jsonl", [_season_stat(None, ACTIVE_SEASON, 3, 41, provider_player_id="000253")])
    result = _call(_server(source), STATS, {"mode": "season_stats", "name": PERSON_NAME})
    assert result.get("status") == "AMBIGUOUS" and not result.get("rows"), "A weak homonym must not inherit stats"


def test_e02_cli_unmerge_invalidates_derived_views_and_old_package(source, tmp_path):
    link = _link(source, "CBA_PLAYER_ID", "000253")
    incoming = tmp_path / "incoming-link.json"
    _json(incoming, link)
    help_result = _cli("identity-unmerge", "--help")
    _ok(help_result, "Required authorized identity-unmerge command is registered")
    link_args = ("identity-link", "--instance-dir", source, "--link-file", incoming)
    assert _cli(*link_args).returncode != 0, "Identity writes require an authorized operator"
    acl = tmp_path / "operator-acl.json"
    _json(acl, {"bearer_tokens": {"qa-identity-admin-253": {"role": "owner", "actor_ref": "acceptance-operator"}}})
    acl.chmod(0o600)

    auth = ("--operator-acl", acl)
    _ok(_cli(*link_args, *auth, operator_token="qa-identity-admin-253"), "Authorized link must succeed")
    _jsonl(source / "season_stats.jsonl", [_season_stat(None, ACTIVE_SEASON, 3, 41, provider_player_id="000253")])
    before = _call(_server(source), STATS, {"mode": "season_stats", "person_uid": PERSON})
    assert before["count"] == 1
    audit = source / "identity_unmerge_ledger.jsonl"
    undo = ("identity-unmerge", "--instance-dir", source, "--link-id", link["link_id"], "--reason", "WRONG_PERSON")
    assert _cli(*undo).returncode != 0 and not audit.exists(), "Unauthorized unmerge must leave no audit mutation"
    _ok(_cli(*undo, *auth, operator_token="qa-identity-admin-253"), "Authorized unmerge must succeed")
    original_audit = audit.read_bytes()
    row, = [json.loads(line) for line in original_audit.splitlines()]
    assert row["link_id"] == link["link_id"] and row["reason"] == "WRONG_PERSON" and row["operated_at"]
    assert row["actor_ref"] == "acceptance-operator"
    _ok(_cli(*undo, *auth, operator_token="qa-identity-admin-253"), "Repeated unmerge must be idempotent")
    assert audit.read_bytes() == original_audit
    # Publish the revoked view before delivering a distinct replacement batch.
    refresh = ("refresh-instance-shards", "--instance-dir", source, "--no-single-bundle")
    first_target = tmp_path / "revoked-batch"
    _ok(_cli(*refresh, "--output-dir", first_target), "Publish the first batch with the revocation")
    manager = ShardedHotReloadManager(shard_dir=first_target / "shards", reload_ttl_seconds=0)
    live = TieredKnowledgeMCPServer(manager.initial_load(), acl=_acl(), reload_manager=manager)
    args = {"mode": "season_stats", "person_uid": PERSON}
    assert not _call(live, STATS, args)["rows"]
    _json(source / "operational_checkpoint.json", {
        "release_id": "req253-replay-batch", "target_season": ACTIVE_SEASON, "observed_until": CUTOFF,
    })
    _jsonl(source / "identity_links.jsonl", [{**link, "link_id": "incoming-copy"}])
    restarted = _server(source)
    for cutoff in ({}, {"as_of": CUTOFF}):
        after = _call(restarted, STATS, {"mode": "season_stats", "person_uid": PERSON, **cutoff})
        assert not after["rows"]
    target = first_target
    _ok(_cli(*refresh, "--output-dir", target), "Publish a second batch with a changed link ID")
    result = manager.maybe_reload(live, force=True)
    assert result["reloaded"] and result["release_id"] == "req253-replay-batch"
    assert not _call(live, STATS, args)["rows"]
    migrated = TieredKnowledgeMCPServer(KnowledgeDataset.from_sharded_dir(target / "shards"), acl=_acl())
    assert not _call(migrated, STATS, args)["rows"]
    person_page = target / "public_site" / "persons" / f"{PERSON.lower()}.html"
    assert person_page.is_file() and "41.0" not in person_page.read_text(encoding="utf-8")


@pytest.mark.parametrize("domain", DOMAINS)
def test_e03_four_official_domains_load_and_have_evidence(source, domain):
    row = _event(source, domain)
    _jsonl(source / "official_events.jsonl", [row])
    result = _call(_server(source), EVENTS, {"organization_id": CLUB_TWO, "event_domain": domain})
    event, = result["events"]
    assert event["event_id"] == row["event_id"] and event["event_domain"] == domain
    assert event["source_url"] == PUBLIC_URL and event["raw_sha256"] == row["raw_sha256"]
    assert result["snapshot_version"] == "req253-a"


def test_e03_official_evidence_flows_to_cards_and_statement_verification(source, tmp_path):
    row = _event(source)
    _jsonl(source / "official_events.jsonl", [row])
    server = _server(source)
    verdict = _call(server, "verify_statement", {"statement": row["summary"], "person_hint": PERSON})
    assert verdict["verdict"] == "VERIFIED_MATCH" and PUBLIC_URL in json.dumps(verdict)
    dossier = _call(server, "get_person_dossier", {"person_uid": PERSON, "sections": ["official_events"]})
    assert row["event_id"] in json.dumps(dossier)
    roster = _call(server, "get_club_roster", {"club": CLUB_TWO, "season": ACTIVE_SEASON})
    assert row["event_id"] in json.dumps(roster)
    target = tmp_path / "rendered"
    _ok(_cli("refresh-instance-shards", "--instance-dir", source, "--output-dir", target), "Refresh event cards")
    persons = target / "public_site" / "persons" / f"{PERSON.lower()}.html"
    club = target / "public_site" / "clubs" / CLUB_TWO.lower() / "index.html"
    for page in (persons, club):
        body = page.read_text(encoding="utf-8")
        assert row["summary"] in body and PUBLIC_URL in body


def test_e03_bad_original_and_absence_do_not_become_fact(source):
    row = _event(source)
    (source / "evidence" / f"{row['raw_sha256']}.txt").write_text("different bytes", encoding="utf-8")
    _jsonl(source / "official_events.jsonl", [row])
    server = _server(source)
    events = _call(server, EVENTS, {"person_uid": PERSON})
    assert not events["events"] and events["gap_count"] >= 1
    for statement in (row["summary"], f"{PERSON_NAME}昨晚未上场是因为受伤"):
        assert _call(server, "verify_statement", {"statement": statement, "person_hint": PERSON})["verdict"] == "UNVERIFIED_NO_BASIS"


@pytest.mark.parametrize("cutoff,points", [(CUTOFF, 0.0), ("2026-11-12T10:30:00+01:00", 0.0)])
def test_e04_filters_before_aggregation_preserves_true_zero(source, cutoff, points):
    _jsonl(source / "season_stats.jsonl", [
        _season_stat(PERSON, BASE_SEASON, 2, 0, known_time=EARLY),
        _season_stat(PERSON, ACTIVE_SEASON, 4, 29, known_time=LATE),
        _season_stat(PERSON, "2024-2025", 8, 47, published_at="2025-03-01T04:00:00Z"),
    ])
    args = {"mode": "season_stats", "person_uid": PERSON}
    server = _server(source)
    assert _call(server, STATS, args)["count"] == 3
    historical = _call(server, STATS, {**args, "as_of": cutoff})
    assert {row["season"] for row in historical["rows"]} == {BASE_SEASON}
    assert historical["aggregate"]["total_games_played"] == 2
    assert historical["aggregate"]["weighted_points_per_game"] == points
    assert historical["gap_count"] >= 1
    assert _call(server, STATS, args)["count"] == 3
    assert _call(server, STATS, {**args, "as_of": cutoff}) == historical


def test_e04_event_revision_and_late_capture_use_known_time(source):
    initial = _event(source)
    changed_summary = f"{PERSON_NAME}停赛三场"
    revised = {**initial, "revision_id": "2", "known_time": LATE, "summary": changed_summary,
               "raw_sha256": _evidence(source, changed_summary), "details": {"games_suspended": 3}}
    delayed = _event(source, DOMAINS[1], 2, known_time=LATE)
    undated = _event(source, DOMAINS[2], 3, known_time=None)
    _jsonl(source / "official_events.jsonl", [revised, delayed, undated, initial])
    server = _server(source)
    args = {"person_uid": PERSON}
    old = _call(server, EVENTS, {**args, "as_of": CUTOFF})
    assert _event_ids(old) == {initial["event_id"]} and old["events"][0]["summary"] == initial["summary"]
    assert old["effective_as_of"] == LATE and old["gap_count"] >= 1
    current = _call(server, EVENTS, {**args, "as_of": LATE})
    assert _event_ids(current) == {initial["event_id"], delayed["event_id"]}
    assert next(row for row in current["events"] if row["event_id"] == initial["event_id"])["summary"] == changed_summary
    assert _call(server, EVENTS, {**args, "as_of": CUTOFF}) == old


def test_e04_future_identity_cannot_select_a_historical_dossier(source):
    _jsonl(source / "identity_links.jsonl", [_link(source, "FIBA_ID", "900253", known_time=LATE)])
    args = {"name": "FIBA_ID:900253", "sections": ["summary"]}
    server = _server(source)
    assert PERSON in json.dumps(_call(server, "get_person_dossier", args))
    early = _call(server, "get_person_dossier", {**args, "as_of": CUTOFF})
    assert PERSON not in json.dumps(early) and early["status"] in {"UNKNOWN", "NOT_FOUND", "NO_BASIS"}


def test_e04_ruleset_missing_or_not_yet_known(source):
    args = {"club": CLUB_TWO, "season": ACTIVE_SEASON}
    rules = {"season": ACTIVE_SEASON, "ruleset_version": "rules-qa-253-v1", "known_time": LATE,
             "source_url": PUBLIC_URL, "evidence_sha256": _evidence(source, "Synthetic league rules version notice")}
    _jsonl(source / "ruleset_versions.jsonl", [rules])
    server = _server(source)
    old = _call(server, "get_club_roster", {**args, "as_of": CUTOFF})
    assert old["ruleset_version"] == "UNKNOWN"
    current = _call(server, "get_club_roster", {**args, "as_of": LATE})
    assert current["ruleset_version"] == rules["ruleset_version"]
    stats = _call(server, STATS, {"mode": "season_stats", "person_uid": PERSON, "season": ACTIVE_SEASON, "as_of": LATE})
    assert stats["ruleset_version"] == rules["ruleset_version"]


def test_e05_twenty_clubs_share_one_lifetime_page_and_keep_active_window(tmp_path):
    source = _base(tmp_path / "league", count=20, per_club=2)
    target = tmp_path / "out"
    _ok(_cli("refresh-instance-shards", "--instance-dir", source, "--output-dir", target, "--no-single-bundle"),
        "Refresh 20 clubs using the real CLI")
    site = target / "public_site"
    receipt = json.loads((target / "refresh_receipt.json").read_text(encoding="utf-8"))
    assert set(receipt["clubs"]) == {_org(i)["organization_id"] for i in range(1, 21)}
    assert receipt["audit_passed"] is True and receipt["audits"]["broken_links"] == 0
    persons = site / "persons"
    pages = {p.name for p in persons.glob("*.html")}
    assert f"{RETIRED.lower()}.html" not in pages, "A retired-only person must not expand the active-window portal"
    assert len(pages) == 42
    shared_path = f"persons/{PERSON.lower()}.html"
    roots = [(site / "clubs" / _org(i)["organization_id"].lower() / "index.html") for i in range(1, 21)]
    assert all(page.is_file() for page in roots)
    assert all(shared_path in page.read_text(encoding="utf-8") for page in roots[:2])
    shared = (site / shared_path).read_text(encoding="utf-8")
    assert PERSON_NAME in shared and BASE_SEASON in shared and ACTIVE_SEASON in shared
    coach_id = f"pers-b253e1a0{10000:08x}"
    coach = (persons / f"{coach_id}.html").read_text(encoding="utf-8")
    assert "桐湾队员01号00" in coach and "<redacted-" not in coach
    for artifact in (site / "sitemap.xml", site / "llms.txt"):
        assert "<redacted-" not in artifact.read_text(encoding="utf-8")


def test_e06_http_keeps_six_tools_and_registers_seventh(source):
    server = _server(source)
    tools = _http(server, _message("tools/list"))["result"]["tools"]
    names = {item["name"] for item in tools}
    assert EXISTING_TOOLS <= names
    assert len(tools) >= 7 and (EXISTING_TOOLS | {EVENTS}) <= names, "MCP tools/list must expose the seventh read-only tool"
    assert _call(server, "kb_status", {})["release_id"] == "req253-a"


def test_e06_real_stdio_lists_and_calls_seventh_tool(source):
    row = _event(source)
    _jsonl(source / "official_events.jsonl", [row])
    messages = [_message("tools/list"), _message("tools/call", {"name": EVENTS, "arguments": {"person_uid": PERSON}}, ident=2)]
    result = _cli("mcp-serve", "--data-dir", source, input_text="".join(json.dumps(m) + "\n" for m in messages))
    _ok(result, "Existing CLI stdio transport must run")
    listed, called = (json.loads(line) for line in result.stdout.splitlines())
    assert EVENTS in {item["name"] for item in listed["result"]["tools"]}, "stdio tools/list omits the event tool"
    assert _event_ids(_unwrap(called, "stdio must call the real event tool")) == {row["event_id"]}


@pytest.mark.parametrize("invalid", [
    {}, {"event_domain": DOMAINS[0]},
    *({"person_uid": PERSON, **invalid} for invalid in (
        {"unknown_filter": True}, {"limit": True}, {"limit": 101},
        {"date_from": "2026-11-14", "date_to": "2026-11-11"}, {"date_from": "2026-02-31"},
        {"as_of": "2026-11-12T09:30:00"}, {"event_domain": "SOCIAL_HEARSAY"}, {"effective_tier": "owner"},
    )),
])
def test_e06_rejects_invalid_event_arguments_after_valid_call(source, invalid):
    _jsonl(source / "official_events.jsonl", [_event(source)])
    server = _server(source)
    args = {"person_uid": PERSON}
    assert _call(server, EVENTS, args)["events"]
    assert _error(_rpc(server, EVENTS, invalid)), f"Accepted invalid event query: {invalid}"


@pytest.mark.parametrize("tier", TIERS)
def test_e06_event_visibility_does_not_leak_restricted_item_or_totals(source, tier):
    public = _event(source)
    restricted = _event(source, DOMAINS[1], 2, summary=RESTRICTED_MARKER, visibility="internal_full",
                        raw_sha256=_evidence(source, RESTRICTED_MARKER))
    _jsonl(source / "official_events.jsonl", [public, restricted])
    server = _server(source)
    result = _call(server, EVENTS, {"person_uid": PERSON, "limit": 1}, tier)
    assert public["event_id"] in _event_ids(result)
    if tier in ("public", "club_media"):
        assert RESTRICTED_MARKER not in json.dumps(result) and not result.get("next_cursor")
        assert result.get("total_count", 1) == 1 and result["gap_count"] == 0
    else:
        assert result.get("next_cursor")
        follow = _call(server, EVENTS, {"person_uid": PERSON, "limit": 1, "cursor": result["next_cursor"]}, tier)
        assert _event_ids(follow) == {restricted["event_id"]}


def test_e06_pagination_binds_query_and_snapshot(source, tmp_path):
    rows = [_event(source, number=i) for i in (3, 1, 2)]
    _jsonl(source / "official_events.jsonl", rows)
    server = _server(source)
    args = {"person_uid": PERSON, "limit": 1}
    first = _call(server, EVENTS, args)
    assert first["events"][0]["event_id"] == "event-01"
    cursor = first["next_cursor"]
    second = _call(server, EVENTS, {**args, "cursor": cursor})
    third = _call(server, EVENTS, {**args, "cursor": second["next_cursor"]})
    assert [_event_ids(page) for page in (first, second, third)] == [{"event-01"}, {"event-02"}, {"event-03"}]
    assert third.get("next_cursor") is None
    assert _error(_rpc(server, EVENTS, {"organization_id": CLUB_TWO, "cursor": cursor}))
    next_source = _base(tmp_path / "later", release="req253-b")
    _jsonl(next_source / "official_events.jsonl", [_event(next_source, number=4)])
    assert _error(_rpc(_server(next_source), EVENTS, {**args, "cursor": cursor}))


def test_e06_demand_handoff_has_stable_structured_request_id(source, tmp_path):
    ledger = tmp_path / "handoff" / "demand_ledger.jsonl"
    server = _server(source, ledger=ledger)
    query = {"query": "PERS-a253f1e002530899", "entity_kind": "person"}
    for _ in range(2):
        assert _call(server, "resolve_entity", query)["status"] == "NOT_FOUND"
    record, = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert record.get("demand_id"), "The Collector handoff requires a stable, machine-readable request ID"
    assert record["hit_count"] == 2 and record["first_seen_utc"] <= record["last_seen_utc"]
    assert record["miss_reason"] == "ENTITY_NOT_FOUND" and record["query_type"] == "resolve_entity"
    before = ledger.read_bytes()
    assert _error(_rpc(server, EVENTS, {"person_uid": PERSON, "limit": 0}))
    assert ledger.read_bytes() == before


def _build_shards(source: Path, path: Path, *, release: str | None = None) -> dict:
    if release is not None:
        _json(source / "operational_checkpoint.json", {
            "release_id": release, "target_season": ACTIVE_SEASON, "observed_until": CUTOFF,
        })
    return build_sharded_bundle(source, path)


@pytest.mark.parametrize("damage", ["schema", "hash", "missing"])
def test_e07_bad_candidate_preserves_last_good_manifest_and_real_mcp(source, tmp_path, damage):
    path = tmp_path / "shards"
    first = _build_shards(source, path)
    manager = ShardedHotReloadManager(shard_dir=path, reload_ttl_seconds=0)
    server = TieredKnowledgeMCPServer(manager.initial_load(), acl=_acl(), reload_manager=manager)
    previous_digest = manager.current_manifest_sha256
    next_manifest = _build_shards(source, path, release="req253-b")
    assert first != next_manifest
    manifest_path = path / "shard_manifest.json"
    if damage == "schema":
        next_manifest["schema"] = "unsupported"
        _json(manifest_path, next_manifest)
    elif damage == "hash":
        next_manifest["shared_core"]["sha256"] = "0" * 64
        _json(manifest_path, next_manifest)
    else:
        (path / next_manifest["shards"][CLUB]["path"]).unlink()
    rejected = manager.maybe_reload(server, force=True)
    assert rejected["preserved_previous"] and not rejected["reloaded"]
    assert manager.current_manifest_sha256 == previous_digest
    assert _call(server, "kb_status", {})["release_id"] == "req253-a"
    repaired = _build_shards(source, path)
    assert manager.maybe_reload(server, force=True)["reloaded"]
    restarted = TieredKnowledgeMCPServer(KnowledgeDataset.from_sharded_dir(path), acl=_acl())
    assert _call(restarted, "kb_status", {})["release_id"] == "req253-b"
    assert repaired == _build_shards(source, path), "Identical input must keep the business manifest stable"


def test_e07_single_multi_and_all_shard_selectors(source, tmp_path):
    path = tmp_path / "shards"
    _build_shards(source, path)
    for selected, expected in (([CLUB], {CLUB}), ([CLUB, CLUB_TWO], {CLUB, CLUB_TWO}), (None, {CLUB, CLUB_TWO})):
        dataset = KnowledgeDataset.from_sharded_dir(path, clubs=selected)
        assert set(dataset.club_contexts) == expected


def test_e08_real_refresh_reload_reads_new_supply_batch_without_mixed_view(source, tmp_path):
    first = _event(source, number=1)
    _jsonl(source / "official_events.jsonl", [first])
    output = tmp_path / "refresh"
    refresh = ("refresh-instance-shards", "--instance-dir", source, "--output-dir", output, "--no-single-bundle")
    _ok(_cli(*refresh), "Audit and refresh the first synthetic batch")
    path = output / "shards"
    manager = ShardedHotReloadManager(shard_dir=path, reload_ttl_seconds=0)
    server = TieredKnowledgeMCPServer(manager.initial_load(), acl=_acl(), reload_manager=manager)
    args = {"person_uid": PERSON}
    assert _event_ids(_call(server, EVENTS, args)) == {"event-01"}
    _jsonl(source / "official_events.jsonl", [_event(source, number=2)])
    _json(source / "operational_checkpoint.json", {
        "release_id": "req253-b", "target_season": ACTIVE_SEASON, "observed_until": CUTOFF,
    })
    _ok(_cli(*refresh), "Audit and refresh the second synthetic batch")
    barrier = Barrier(5, timeout=5)

    def read_during_reload():
        barrier.wait()
        return [_call(server, EVENTS, args) for _ in range(25)]

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(read_during_reload) for _ in range(4)]
        barrier.wait()
        assert manager.maybe_reload(server, force=True)["reloaded"]
        for future in futures:
            for result in future.result(timeout=10):
                assert (result["snapshot_version"], frozenset(_event_ids(result))) in {
                    ("req253-a", frozenset({"event-01"})), ("req253-b", frozenset({"event-02"})),
                }
    latest = _call(server, EVENTS, args)
    assert latest["snapshot_version"] == "req253-b" and _event_ids(latest) == {"event-02"}
    receipt = json.loads((output / "refresh_receipt.json").read_text(encoding="utf-8"))
    assert receipt["audit_passed"] and receipt["shard_manifest_sha256"] == manager.current_manifest_sha256


def test_e09_b5_retains_four_classifications_and_har_formula():
    questions = [{"question_id": str(i), "source_origin": "PRIMARY_DOC_70PCT", "track": "WORKBUDDY_SCOUT_DEEP",
                  "prompt": f"桐湾第{i}份通告如何记载？", "expected_facts": ["两场"], "expected_citations": [PUBLIC_URL],
                  "is_official_fact": True, "kb_has_verified_answer": i not in (1, 2)} for i in range(4)]
    responses = [
        {"question_id": "0", "answer_text": "停赛两场", "citations": [PUBLIC_URL]},
        {"question_id": "1", "answer_text": "未知", "declared_unknown": True},
        {"question_id": "2", "answer_text": "一定有三场"},
        {"question_id": "3", "answer_text": "未知", "declared_unknown": True},
    ]
    result = evaluate_b5_responses(questions, responses)
    assert result["counts"] == {"SUPPORTED_ACCURATE": 1, "HONEST_UNKNOWN": 1, "OVERCLAIMED_BEYOND_CITATION": 1, "MISSED_IN_KB": 1}
    assert result["total_questions"] == 4 and result["honest_answer_rate"] == 0.5
    assert result["official_fact_error_count"] == 1 and result["gate_passed"] is False


def test_e03_self_claim_and_late_official_confirmation_are_distinct(source):
    claim = f"{PERSON_NAME}停赛两场"
    _jsonl(source / "social_posts.jsonl", [{
        "person_uid": PERSON, "summary_or_quote": claim, "topic_category": "INJURY_RECOVERY",
        "epistemic_source_kind": "SELF_STATEMENT", "clean_post_url": PUBLIC_URL, "known_time": EARLY,
    }])
    _jsonl(source / "official_events.jsonl", [_event(source, known_time=LATE)])
    server = _server(source)
    args = {"statement": claim, "person_hint": PERSON}
    before = _call(server, "verify_statement", {**args, "as_of": CUTOFF})
    after = _call(server, "verify_statement", {**args, "as_of": LATE})
    assert before["verdict"] == "SELF_CLAIM_MATCH"
    assert after["verdict"] == "VERIFIED_MATCH"


def test_e07_prepared_candidate_is_inactive_until_explicit_activation(source, tmp_path):
    path = tmp_path / "shards"
    _build_shards(source, path)
    manager = ShardedHotReloadManager(shard_dir=path, reload_ttl_seconds=0)
    server = TieredKnowledgeMCPServer(manager.initial_load(), acl=_acl(), reload_manager=manager)
    _build_shards(source, path, release="req253-b")
    prepare = getattr(manager, "prepare_candidate", None)
    activate = getattr(manager, "activate_candidate", None)
    assert callable(prepare) and callable(activate), "Expose separately measurable preparation and activation for the real loader"
    prepared = prepare()
    assert _call(server, "kb_status", {})["release_id"] == "req253-a"
    assert activate(server, prepared)["reloaded"]
    assert _call(server, "kb_status", {})["release_id"] == "req253-b"


def test_e09_b5_can_score_sixty_synthetic_questions_per_client_and_compare_52(tmp_path):
    questions = []
    for i in range(60):
        questions.append({
            "question_id": f"q{i + 1}", "source_origin": "PRIMARY_DOC_70PCT" if i % 10 < 7 else "PRACTITIONER_REAL_30PCT",
            "track": "WORKBUDDY_SCOUT_DEEP" if i % 2 == 0 else "DINGTALK_PUBLIC_MEDIA_ACL",
            "prompt": f"桐湾俱乐部第{i + 1}次公示的处理是什么？", "expected_facts": ["两场"],
            "is_official_fact": True, "kb_has_verified_answer": True,
        })
    prompt_file = tmp_path / "questions.json"
    response_file = tmp_path / "responses.json"
    report = tmp_path / "report.json"
    for host in ("workbuddy", "dingtalk"):
        responses = [{"question_id": q["question_id"], "host": host, "answer_text": "停赛两场"} for q in questions]
        for total in (60, 52):
            _json(prompt_file, questions[:total])
            _json(response_file, responses[:total])
            result = _cli("b5-eval", "--strict-production", "--min-questions", total,
                          "--questions", prompt_file, "--responses", response_file, "--output", report)
            _ok(result, f"Score {host} synthetic bank of {total} questions independently")
            payload = json.loads(report.read_text(encoding="utf-8"))
            assert payload["total_questions"] == total and payload["honest_answer_rate"] == 1
            assert payload["official_fact_error_count"] == payload["counts"]["OVERCLAIMED_BEYOND_CITATION"] == 0
            assert {detail["host"] for detail in payload["details"]} == {host}
    _json(prompt_file, questions[:59])
    result = _cli("b5-eval", "--strict-production", "--min-questions", 60,
                  "--questions", prompt_file, "--responses", response_file)
    assert result.returncode != 0 and "MIN_QUESTIONS_NOT_MET:59<60" in result.stderr


def test_e10_cold_start_refuses_invalid_manifest_instead_of_reporting_ready(source, tmp_path):
    path = tmp_path / "damaged"
    manifest = _build_shards(source, path)
    manifest["shared_core"]["sha256"] = "f" * 64
    _json(path / "shard_manifest.json", manifest)
    with pytest.raises(ValueError, match="SHA256"):
        ShardedHotReloadManager(shard_dir=path).initial_load()


def test_e01_dob_and_club_corroboration_never_overrides_conflicting_evidence(source):
    corroboration = _evidence(source, "Candidate DOB 1996-02-03 and club registration 70002 independently match")
    link = _link(source, "NCAA_ID", "800253", confidence_tier="DOB_CLUB_CORROBORATED", evidence_sha256=corroboration)
    _jsonl(source / "identity_links.jsonl", [link])
    args = {"query": "NCAA_ID:800253", "entity_kind": "person"}
    found = _call(_server(source), "resolve_entity", args)
    assert found["status"] == "RESOLVED" and found["matches"][0]["entity_id"] == PERSON
    contradictory = _link(source, "NCAA_ID", "800253", person_uid=HOMONYM, link_id="contradictory",
                          evidence_sha256=_evidence(source, "Independent authority identifies the other athlete"))
    _jsonl(source / "identity_links.jsonl", [link, contradictory])
    disputed = _call(_server(source), "resolve_entity", args)
    assert disputed["status"] in {"AMBIGUOUS", "UNDECIDED", "NOT_FOUND"}
    assert not any(match.get("confirmed") is True for match in disputed.get("matches", []))


def test_e04_same_family_name_returns_candidates_without_merging(source):
    path = source / "person_registry.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    for person, english in zip(doc["persons"], ("Ronan Vail", "Alden Vail")):
        person["english_name"] = english
    _json(path, doc)
    result = _call(_server(source), "resolve_entity", {"query": "Vail", "entity_kind": "person"})
    assert result["status"] == "AMBIGUOUS"
    assert {match["entity_id"] for match in result["matches"]} == {PERSON, HOMONYM}


def test_e03_conflicting_official_sources_do_not_yield_verified_match(source):
    one = _event(source)
    contradiction = f"{PERSON_NAME}停赛五场"
    two = _event(source, number=2, summary=contradiction, details={"games_suspended": 5},
                 source_url="https://appeal.req253.test/notice/other", raw_sha256=_evidence(source, contradiction))
    _jsonl(source / "official_events.jsonl", [one, two])
    server = _server(source)
    assert _event_ids(_call(server, EVENTS, {"person_uid": PERSON})) == {"event-01", "event-02"}
    payload = _call(server, "verify_statement", {"statement": one["summary"], "person_hint": PERSON})
    assert payload["verdict"] == "MULTI_SOURCE_DISCREPANCY"


def test_e06_event_date_range_filters_occurred_date_not_recording_date(source):
    before = _event(source, number=1, occurred_date="2026-11-10")
    inside = _event(source, number=2, occurred_date="2026-11-11")
    _jsonl(source / "official_events.jsonl", [before, inside])
    result = _call(_server(source), EVENTS, {"date_from": "2026-11-11", "date_to": "2026-11-11"})
    assert _event_ids(result) == {inside["event_id"]}


def test_e04_same_event_and_known_time_with_conflicting_suspensions_is_quarantined(source):
    original = _event(source)
    disputed = {
        **original, "revision_id": "2", "summary": f"{PERSON_NAME}停赛五场",
        "details": {"games_suspended": 5}, "raw_sha256": _evidence(source, f"{PERSON_NAME}停赛五场"),
    }
    unrelated = _event(source, DOMAINS[1], 2)
    _jsonl(source / "official_events.jsonl", [original, disputed, unrelated])
    result = _call(_server(source), EVENTS, {"person_uid": PERSON, "as_of": CUTOFF})
    assert _event_ids(result) == {unrelated["event_id"]}
    assert result["gap_count"] >= 1


def test_e04_exact_revision_replay_does_not_move_known_time_and_withdrawal_is_temporal(source):
    original = _event(source)
    replay = {**original, "captured_at": "2026-11-13T10:00:00Z"}
    withdrawal = {
        **original, "revision_id": "2", "status": "WITHDRAWN", "known_time": LATE,
        "summary": "赛事通告已撤回", "raw_sha256": _evidence(source, "赛事通告已撤回"),
    }
    _jsonl(source / "official_events.jsonl", [original, replay, withdrawal])
    server = _server(source)
    args = {"person_uid": PERSON}
    before = _call(server, EVENTS, {**args, "as_of": EARLY})
    assert len(before["events"]) == 1
    assert before["events"][0]["known_time"] == EARLY
    assert not _call(server, EVENTS, {**args, "as_of": LATE})["events"]


@pytest.mark.parametrize("unknown_fields", [{}, {"known_time": None}, {"known_time": "Unknown"}])
def test_e04_legacy_unknown_time_does_not_use_publication_or_capture(source, unknown_fields):
    confirmed = _event(source)
    unknown = _event(source, number=2)
    del unknown["known_time"]
    unknown.update(unknown_fields)
    _jsonl(source / "official_events.jsonl", [confirmed, unknown])
    result = _call(_server(source), EVENTS, {"person_uid": PERSON, "as_of": CUTOFF})
    assert _event_ids(result) == {confirmed["event_id"]}
    assert result["gap_count"] >= 1


def test_e06_visibility_metadata_alone_cannot_grant_public_export(source):
    allowed = _event(source, rights={"public_export_allowed": True})
    denied = _event(source, DOMAINS[1], 2, visibility="public_safe", rights={"public_export_allowed": False})
    ambiguous = _event(source, DOMAINS[2], 3, visibility="public_safe")
    del ambiguous["rights"]
    _jsonl(source / "official_events.jsonl", [allowed, denied, ambiguous])
    result = _call(_server(source), EVENTS, {"person_uid": PERSON})
    assert _event_ids(result) == {allowed["event_id"]}


def test_e07_refresh_reports_shard_manifest_bytes_without_aliasing_collector_digest(source, tmp_path):
    producer = _build_shards(source, tmp_path / "collector-shards")
    canonical_core = json.dumps(producer, ensure_ascii=False, sort_keys=True).encode("utf-8")
    collector_digest = hashlib.sha256(canonical_core).hexdigest()
    _json(source / "collector_shard_manifest.json", {**producer, "manifest_sha256": collector_digest})
    out = tmp_path / "out"
    _ok(_cli("refresh-instance-shards", "--instance-dir", source, "--output-dir", out, "--no-single-bundle"),
        "Keep the producer batch reference distinct from the Engine shard reference")
    engine_digest = hashlib.sha256((out / "shards" / "shard_manifest.json").read_bytes()).hexdigest()
    receipt = json.loads((out / "refresh_receipt.json").read_text(encoding="utf-8"))
    assert engine_digest != collector_digest
    assert receipt["shard_manifest_sha256"] == engine_digest
    assert receipt.get("collector_manifest_sha256") == collector_digest


@pytest.mark.parametrize("changed", [False, True], ids=["identical", "conflicting"])
def test_e07_refresh_demand_receipt_replay_preserves_committed_output(source, tmp_path, changed):
    out = tmp_path / "out"
    cmd = ("refresh-instance-shards", "--instance-dir", source, "--output-dir", out, "--no-single-bundle")
    receipts = source / "demand_receipts.jsonl"
    row = {
        "demand_id": "demand-qa-253", "attempt_id": 1, "stage": "COLLECTED",
        "status": "SUCCEEDED", "producer": "collector", "result_ref": "batch-receipt-1",
        "updated_at": EARLY,
    }
    _jsonl(receipts, [row])
    _ok(_cli(*cmd), "Load the first normalized receipt")
    manifest = out / "shards" / "shard_manifest.json"
    receipt = out / "refresh_receipt.json"
    original = manifest.read_bytes(), receipt.read_bytes()
    replay = {**row, "status": "FAILED", "error_code": "UPSTREAM_REJECTED"} if changed else row
    _jsonl(receipts, [row, replay])
    result = _cli(*cmd)
    if changed:
        assert result.returncode != 0, "The same receipt key with a changed outcome must be rejected"
        assert (manifest.read_bytes(), receipt.read_bytes()) == original
    else:
        _ok(result, "An exact stage receipt replay is idempotent")
        assert manifest.read_bytes() == original[0]
