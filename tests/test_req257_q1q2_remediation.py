"""Regression tests for REQ-257 Q1+Q2 remediation items B1-B8."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys

from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import MCPACLConfig
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset, project_public_stat_row, stat_visible_to_tier
from cba_kb.refresh_inputs import resolve_identity_merges
from tests.acceptance.test_req257_stabilization_closure import (
    DEFAULT_STATS_RIGHTS,
    GD_ORG,
    PUBLIC_RIGHTS,
    SEASON_2526,
    SEASON_2627,
    SOURCE_URL,
    STAMP_2526,
    STAMP_2627,
    _init_instance_root,
    _make_batch_source,
    _write_evidence,
    _write_json,
    _write_jsonl,
    _write_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_b1_remapped_registrations_are_not_quarantined(tmp_path: Path) -> None:
    """B1: Incoming 2026-2027 registrations remapped to seed PERS-* must not hit REGISTRATION_IDENTITY_OR_SCOPE."""
    seed_dir = _init_instance_root(tmp_path / "seed", "seed-b1")
    seed_uid = "PERS-b157c1d2e3f4a101"
    incoming_uid = "PERS-b157d9e8f7a6b201"
    _write_json(
        seed_dir / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": seed_uid,
                    "canonical_name": "周启航",
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9701", "link_status": "same"}],
                    "role_tenures": [{"organization_id": GD_ORG, "club": "广东宏远", "season": SEASON_2526, "role": "PLAYER"}],
                }
            ],
        },
    )

    instance_dir = tmp_path / "latest"
    batch = _make_batch_source(instance_dir, "batch-b1")
    ev = _write_evidence(batch, "B1 registration evidence")
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "person_uid": incoming_uid,
                "canonical_name": "周启航",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "provider_player_id": "9701",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            }
        ],
    )
    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": incoming_uid,
                    "canonical_name": "周启航",
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9701", "link_status": "same"}],
                    "role_tenures": [{"organization_id": GD_ORG, "club": "广东东阳光", "season": SEASON_2627, "role": "PLAYER"}],
                }
            ],
        },
    )
    _write_manifest(batch)

    out_dir = tmp_path / "engine_current"
    receipt = refresh_instance_shards(instance_dir, out_dir, history_dirs=[seed_dir], build_single_bundle=False)
    quarantined = receipt.get("input_rows_quarantined") or {}
    assert quarantined.get("REGISTRATION_IDENTITY_OR_SCOPE", 0) == 0

    regs = json.loads((out_dir / "refresh_registration_state.json").read_text(encoding="utf-8"))
    assert any(r.get("person_uid") == seed_uid and r.get("season") == SEASON_2627 for r in regs)


def test_b2_b3_single_value_strong_id_and_revoked_transitive_block() -> None:
    """B2/B3: Single-value cba_player_id merges in P1; revoked links & 3-way transitive merges are blocked."""
    u1 = "PERS-b257c1d2e3f4a101"
    u2 = "PERS-b257c1d2e3f4a102"
    u3 = "PERS-b257c1d2e3f4a103"
    persons = [
        {
            "person_uid": u1,
            "canonical_name": "林致远",
            "status": "ACTIVE",
            "cba_player_id": "8801",
            "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2526, "role": "PLAYER"}],
        },
        {
            "person_uid": u2,
            "canonical_name": "林致远",
            "status": "ACTIVE",
            "provider_player_id": "8801",
            "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
        },
        {
            "person_uid": u3,
            "canonical_name": "林致远",
            "status": "ACTIVE",
            "provider_player_ids": ["8801"],
            "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
        },
    ]
    # Unmerge u1 and u3 -> u3 must NOT merge into u1 even transitively through u2
    unmerge = [{"person_uid": u3, "target_person_uid": u1}]
    _, remap, _, _, _ = resolve_identity_merges(
        persons, [], [{"organization_id": GD_ORG, "canonical_name": "广东东阳光"}], None, unmerge, seed_uids={u1}
    )
    assert remap.get(u2) == u1
    assert remap.get(u3) != u1

    # Revoked external ID on u2 blocks both P1 and P2 merge with u1
    revoked_unmerge = [{"external_system": "CBA_PLAYER_ID", "external_id": "8801", "person_uid": u2}]
    _, remap_rev, _, _, _ = resolve_identity_merges(
        persons[:2], [], [{"organization_id": GD_ORG, "canonical_name": "广东东阳光"}], None, revoked_unmerge, seed_uids={u1}
    )
    assert u2 not in remap_rev


def test_b4_nested_stat_scrubbing_malformed_rights_and_person_revocation(tmp_path: Path) -> None:
    """B4: Nested list/dict internal fields scrubbed, malformed rights fail closed, person-scoped revocation blocks."""
    assert stat_visible_to_tier({"rights": "not-a-dict"}, "public") is False
    assert stat_visible_to_tier({"rights": ["bad"]}, "public") is False

    nested_row = {
        "person_uid": "PERS-b457c1d2e3f4a101",
        "points_per_game": 18.0,
        "details": [
            {"raw_sha256": "abc", "raw_metrics": {"x": 1}, "identity_resolution": {"tier": "P1"}, "ok": 42}
        ],
    }
    scrubbed = project_public_stat_row(nested_row)
    dumped = json.dumps(scrubbed, ensure_ascii=False)
    assert "raw_sha256" not in dumped
    assert "raw_metrics" not in dumped
    assert "identity_resolution" not in dumped
    assert scrubbed["details"][0]["ok"] == 42

    # End-to-end person-scoped revocation (record_id == person_uid)
    instance_dir = tmp_path / "latest"
    batch = _make_batch_source(instance_dir, "batch-b4")
    ev = _write_evidence(batch, "B4 person-scoped revocation evidence")
    uid = "PERS-b457c1d2e3f4a101"
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "person_uid": uid,
                "canonical_name": "沈星河",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "provider_player_id": "9841",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            }
        ],
    )
    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": uid,
                    "canonical_name": "沈星河",
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9841", "link_status": "same"}],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                }
            ],
        },
    )
    _write_jsonl(
        batch / "career_stats.jsonl",
        [
            {
                "record_id": "stat-b4-01",
                "person_uid": uid,
                "player_name": "沈星河",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "match_type": "常规赛",
                "games_played": 20,
                "points_per_game": 13.5,
                "rights": DEFAULT_STATS_RIGHTS,
                "extra_audit": [{"raw_sha256": ev, "raw_metrics": {"secret": 1}}],
            }
        ],
    )
    _write_jsonl(
        batch / "public_rights_revocations.jsonl",
        [
            {
                "schema": "cba-kb.public-rights-revocation.v1",
                "operation_id": "revoke-b4-person-01",
                "domain": "season_stats",
                "record_id": uid,
                "organization_id": GD_ORG,
                "channels": ["public_site", "mcp_public"],
                "operated_at": STAMP_2627,
                "source_url": "https://records.engine257.test/revocation",
                "raw_sha256": ev,
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "engine_current"
    refresh_instance_shards(instance_dir, out_dir, build_single_bundle=False)

    html_text = (out_dir / "public_site" / "persons" / f"{uid.lower()}.html").read_text(encoding="utf-8")
    assert "13.5" not in html_text

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    acl = MCPACLConfig(anonymous_tier="public", bearer_tokens={})
    server = TieredKnowledgeMCPServer(ds, acl=acl)
    status, _, body = handle_mcp_http_request(
        "POST",
        "/mcp",
        {"Content-Type": "application/json", "Accept": "application/json"},
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "query_stats_and_games", "arguments": {"person_uid": uid, "mode": "season_stats"}}}),
        server=server,
        acl=acl,
    )
    assert status == 200
    res = json.loads(json.loads(body)["result"]["content"][0]["text"])
    assert not res.get("records")


def test_b5_b8_repeated_refresh_restricted_stats_and_permissions(tmp_path: Path) -> None:
    """B5/B8: Repeated refresh with RESTRICTED-only stats succeeds; engine_current permissions are 0751/0755/0644/0700."""
    instance_dir = tmp_path / "latest"
    batch = _make_batch_source(instance_dir, "batch-b5")
    ev = _write_evidence(batch, "B5 restricted stats repeated refresh evidence")
    uid = "PERS-b557c1d2e3f4a101"
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "person_uid": uid,
                "canonical_name": "许文博",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "provider_player_id": "9851",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            }
        ],
    )
    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": uid,
                    "canonical_name": "许文博",
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9851", "link_status": "same"}],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                }
            ],
        },
    )
    _write_jsonl(
        batch / "career_stats.jsonl",
        [
            {
                "record_id": "stat-b5-restricted",
                "person_uid": uid,
                "player_name": "许文博",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "match_type": "常规赛",
                "games_played": 12,
                "points_per_game": 8.4,
                "rights": {"classification": "RESTRICTED", "public_export_allowed": False},
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "engine_current"
    refresh_instance_shards(instance_dir, out_dir, build_single_bundle=False)
    # Repeated refresh with same RESTRICTED-only stats must succeed (no false RATCHET_GATE3_STATS_REGRESSION)
    refresh_instance_shards(instance_dir, out_dir, build_single_bundle=False)

    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o751
    assert stat.S_IMODE((out_dir / "public_site").stat().st_mode) == 0o755
    assert stat.S_IMODE((out_dir / "shards").stat().st_mode) == 0o700


def test_b7_b8_oracle_cli_and_caddy_template_contracts() -> None:
    """B7/B8: mcp-serve CLI parses systemd args; Caddyfile puts /internal/* in handle block; README uses CBA_KB_MCP_ACL_PATH."""
    service = (REPO_ROOT / "deploy" / "oracle" / "cba-kb-mcp.service").read_text(encoding="utf-8")
    assert "mcp-serve" in service
    assert "--transport streamable-http" in service
    assert "serve-mcp" not in service

    readme = (REPO_ROOT / "deploy" / "oracle" / "README_ORACLE_DEPLOY.md").read_text(encoding="utf-8")
    assert "CBA_KB_MCP_ACL_PATH" in readme
    assert "CBA_KB_MCP_ACL_FILE" not in readme

    caddy = (REPO_ROOT / "deploy" / "oracle" / "Caddyfile.template").read_text(encoding="utf-8")
    assert "handle /internal/*" in caddy
    assert "respond /internal/* 403" in caddy
    assert caddy.index("handle /internal/*") < caddy.index("file_server")

    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc = subprocess.run(
        [sys.executable, "-m", "cba_kb.cli", "mcp-serve", "--help"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0
    assert "--transport" in proc.stdout and "streamable-http" in proc.stdout


def test_req257_1_gate3_allows_veteran_social_quote_mentioning_young_player(tmp_path: Path) -> None:
    """REQ-257-1: Body/blockquote mentions of '年轻球员' or template phrases must not trigger Gate 3 when lead is normal."""
    from cba_kb.instance_refresh import _run_wiki_ratchet_gates

    uid = "PERS-25710000000001"
    public_site = tmp_path / "public_site"
    persons_dir = public_site / "persons"
    persons_dir.mkdir(parents=True, exist_ok=True)
    (persons_dir / f"{uid.lower()}.html").write_text(
        "<header><p>CBA-KB</p></header>"
        "<article class=\"card-body\"><h1>老将甲</h1><p>2025-26赛季效力于广东东阳光。</p>"
        "<h2>球员生涯数据</h2><table><tr><td>2025-26</td></tr></table>"
        "<section><blockquote>他在采访中介绍队友：小王系球队年轻球员；也有人系CBA注册年轻球员，年轻球员不怕犯错。</blockquote></section>"
        "</article>",
        encoding="utf-8",
    )

    _run_wiki_ratchet_gates(
        previous=tmp_path / "missing_prev",
        public_site_root=public_site,
        persons=[{"person_uid": uid, "canonical_name": "老将甲", "primary_role": "PLAYER"}],
        club_entries=[],
        all_person_cards=[
            {
                "person_uid": uid,
                "lead_plain_text": "老将甲，司职前锋，2025-26赛季效力于广东东阳光。",
                "career_season_stats": {"regular_season_rows": [{"season": "2025-26", "ppg": 10.2}]},
            }
        ],
        public_stats=[],
        public_games=[],
        unmerge_rows=[],
        revocations=[],
        deletions=[],
    )


def test_req257_1_gate3_blocks_veteran_mislabeled_in_lead_or_template(tmp_path: Path) -> None:
    """REQ-257-1: Gate 3 blocks when top-level lead, nested lead_paragraph, or HTML lead <p> mislabels a veteran."""
    import pytest
    from cba_kb.instance_refresh import _run_wiki_ratchet_gates

    uid = "PERS-25710000000002"
    public_site = tmp_path / "public_site"
    persons_dir = public_site / "persons"
    persons_dir.mkdir(parents=True, exist_ok=True)

    # Case 1: mislabeled inside top-level lead_plain_text
    (persons_dir / f"{uid.lower()}.html").write_text(
        "<article class=\"card-body\"><h1>老将乙</h1><p>2025-26赛季效力于广东东阳光。</p>"
        "<h2>球员生涯数据</h2><table><tr><td>2025-26</td></tr></table></article>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=f"RATCHET_GATE3_VETERAN_MISLABELED:{uid}"):
        _run_wiki_ratchet_gates(
            previous=tmp_path / "missing_prev",
            public_site_root=public_site,
            persons=[{"person_uid": uid, "canonical_name": "老将乙", "primary_role": "PLAYER"}],
            club_entries=[],
            all_person_cards=[
                {
                    "person_uid": uid,
                    "lead_plain_text": "老将乙，2025-26赛季注册于广东东阳光一队名单，系球队年轻球员。",
                    "career_season_stats": {"regular_season_rows": [{"season": "2025-26", "ppg": 9.1}]},
                }
            ],
            public_stats=[],
            public_games=[],
            unmerge_rows=[],
            revocations=[],
            deletions=[],
        )

    # Case 2: top-level lead_plain_text empty, nested lead_paragraph uses non-template wording
    with pytest.raises(ValueError, match=f"RATCHET_GATE3_VETERAN_MISLABELED:{uid}"):
        _run_wiki_ratchet_gates(
            previous=tmp_path / "missing_prev",
            public_site_root=public_site,
            persons=[{"person_uid": uid, "canonical_name": "老将乙", "primary_role": "PLAYER"}],
            club_entries=[],
            all_person_cards=[
                {
                    "person_uid": uid,
                    "lead_plain_text": "",
                    "lead_paragraph": {"lead_plain_text": "老将乙是一名年轻球员。"},
                    "career_season_stats": {"regular_season_rows": [{"season": "2025-26", "ppg": 9.1}]},
                }
            ],
            public_stats=[],
            public_games=[],
            unmerge_rows=[],
            revocations=[],
            deletions=[],
        )

    # Case 3: both card lead fields empty, HTML <article> lead <p> mislabels veteran (template & non-template wording)
    for lead_phrase in ("系球队年轻球员", "系CBA注册年轻球员", "他是一名年轻球员"):
        (persons_dir / f"{uid.lower()}.html").write_text(
            "<header><p>CBA-KB</p></header>"
            f"<article class=\"card-body\"><h1>老将乙</h1><p>{lead_phrase}</p>"
            "<h2>球员生涯数据</h2><table><tr><td>2025-26</td></tr></table></article>",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=f"RATCHET_GATE3_VETERAN_MISLABELED:{uid}"):
            _run_wiki_ratchet_gates(
                previous=tmp_path / "missing_prev",
                public_site_root=public_site,
                persons=[{"person_uid": uid, "canonical_name": "老将乙", "primary_role": "PLAYER"}],
                club_entries=[],
                all_person_cards=[
                    {
                        "person_uid": uid,
                        "lead_plain_text": "",
                        "career_season_stats": {"regular_season_rows": [{"season": "2025-26", "ppg": 9.1}]},
                    }
                ],
                public_stats=[],
                public_games=[],
                unmerge_rows=[],
                revocations=[],
                deletions=[],
            )
