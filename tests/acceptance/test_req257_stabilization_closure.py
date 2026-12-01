"""REQ-257 (v2.5.7) Stage A frozen acceptance tests (pure synthetic, cleanroom)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tarfile

import pytest

from cba_kb.club_card_builder import build_club_panorama_card
from cba_kb.club_sharding import ShardedHotReloadManager, build_sharded_bundle
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import MCPACLConfig
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset
from cba_kb.person_card_builder import build_person_card

REPO_ROOT = Path(__file__).resolve().parents[2]

GD_ORG = "ORG-CBA-GUANGDONG"
SZ_ORG = "ORG-CBA-SHENZHEN"
BJ_ORG = "ORG-CBA-BEIJING"

SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"
STAMP_2526 = "2025-11-16T00:00:00Z"
STAMP_2627 = "2026-11-16T00:00:00Z"
SOURCE_URL = "https://records.engine257.test/registration"
DEFAULT_STATS_RIGHTS = {
    "classification": "UNKNOWN_FOR_REDISTRIBUTION",
    "public_export_allowed": False,
}
PUBLIC_RIGHTS = {"public_export_allowed": True}
RESTRICTED_RIGHTS = {
    "classification": "RESTRICTED",
    "public_export_allowed": False,
}
BEARER_SCHEME = "Bearer"

BANNED_HTML_PATTERNS = [
    ("OBSERVED_EMPTY", re.compile(r"OBSERVED_EMPTY")),
    ("ORG-CBA-", re.compile(r"ORG-CBA-")),
    ("UNKNOWN_WORD", re.compile(r"\bUNKNOWN\b")),
    ("overall_verification_status", re.compile(r"overall_verification_status")),
    ("NEEDS_SOURCE", re.compile(r"NEEDS_SOURCE")),
    ("BARE_MD_LINK", re.compile(r"\]\(https?://")),
    ("REDACTED_TAG", re.compile(r"<redacted-")),
]


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    path.write_text(text, encoding="utf-8")


def _tree_hashes(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _read_person_registry(out_dir: Path) -> dict:
    direct = out_dir / "person_registry.json"
    if direct.is_file():
        return json.loads(direct.read_text(encoding="utf-8"))
    core_tar = out_dir / "shards" / "shared_core.tar.gz"
    with tarfile.open(core_tar, "r:gz") as tf:
        member = tf.extractfile("person_registry.json")
        assert member is not None, "person_registry.json missing from shared_core.tar.gz"
        return json.loads(member.read().decode("utf-8"))


def _write_evidence(batch: Path, text: str) -> str:
    blob = text.encode("utf-8")
    digest = hashlib.sha256(blob).hexdigest()
    ev_path = batch / "evidence" / f"{digest}.txt"
    ev_path.parent.mkdir(parents=True, exist_ok=True)
    ev_path.write_bytes(blob)
    return digest


def _write_manifest(batch: Path, contract_version: str = "0.2.0") -> None:
    contents = _tree_hashes(batch)
    contents.pop("manifest.json", None)
    _write_json(
        batch / "manifest.json",
        {
            "contract_version": contract_version,
            "batch_id": batch.name,
            "files_sha256": contents,
        },
    )


def _base_orgs() -> list[dict]:
    return [
        {
            "organization_id": GD_ORG,
            "canonical_name": "广东东阳光",
            "short_name": "广东",
            "aliases": ["广东宏远", "广东华南虎"],
            "cba_team_id": "97101",
            "seasons": [SEASON_2526, SEASON_2627],
        },
        {
            "organization_id": SZ_ORG,
            "canonical_name": "深圳马可波罗",
            "short_name": "深圳",
            "aliases": ["深圳新世纪", "深圳烈豹"],
            "cba_team_id": "97102",
            "seasons": [SEASON_2526, SEASON_2627],
        },
        {
            "organization_id": BJ_ORG,
            "canonical_name": "北京北汽",
            "short_name": "北京",
            "aliases": ["北京首钢"],
            "cba_team_id": "97103",
            "seasons": [SEASON_2526, SEASON_2627],
        },
    ]


def _init_instance_root(root: Path, release_id: str) -> Path:
    _write_json(root / "organization_profiles.json", {"organizations": _base_orgs()})
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "target_season": SEASON_2627,
            "observed_until": "2026-11-28",
        },
    )
    _write_json(
        root / "person_registry.json",
        {"schema": "cba-kb.person-registry.v1", "persons": []},
    )
    return root


def _make_batch_source(instance_root: Path, batch_name: str) -> Path:
    batch = instance_root / "snapshots" / batch_name
    _init_instance_root(batch, batch_name)
    current_link = instance_root / "current"
    if current_link.exists() or current_link.is_symlink():
        current_link.unlink()
    current_link.symlink_to(f"snapshots/{batch_name}", target_is_directory=True)
    return batch


def _mcp_call(shard_dir: Path, tool: str, arguments: dict, tier: str = "public") -> dict:
    acl = MCPACLConfig(
        anonymous_tier="public",
        bearer_tokens={
            "qa257-club-media": "club_media",
            "qa257-club-scout": "club_scout",
            "qa257-owner": "owner",
        },
    )
    dataset = KnowledgeDataset.from_sharded_dir(shard_dir)
    server = TieredKnowledgeMCPServer(dataset, acl=acl)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if tier != "public":
        headers["Authorization"] = f"{BEARER_SCHEME} qa257-{tier.replace('_', '-')}"
    status, _, body = handle_mcp_http_request(
        "POST",
        "/mcp",
        headers,
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        ),
        server=server,
        acl=acl,
    )
    assert status == 200
    payload = json.loads(body)
    assert "result" in payload, payload
    result = payload["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


# ---------------------------------------------------------------------------
# T-E1: Three-tier identity resolution & shard cleanliness
# ---------------------------------------------------------------------------


def test_e1_three_tier_identity_merge_and_mcp_resolution(tmp_path: Path) -> None:
    """P1 strong external ID + P2 same-club alias adjacent-season merge converge to 1 PERS-*."""
    seed_dir = _init_instance_root(tmp_path / "seed_history", "seed-2521")
    seed_ev = _write_evidence(seed_dir, "Seed authoritative profile and social evidence")

    seed_vet_uid = "PERS-a257c1d2e3f4b101"
    seed_pdf_uid = "PERS-a257c1d2e3f4b102"
    incoming_vet_uid = "PERS-a257d9e8f7a6b201"
    incoming_pdf_uid = "PERS-a257d9e8f7a6b202"

    _write_json(
        seed_dir / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": seed_vet_uid,
                    "canonical_name": "周启航",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [
                        {"record_key": "cba_player_id:9701", "link_status": "same"}
                    ],
                    "role_tenures": [
                        {
                            "organization_id": GD_ORG,
                            "club": "广东宏远",
                            "season": SEASON_2526,
                            "role": "PLAYER",
                        }
                    ],
                },
                {
                    "person_uid": seed_pdf_uid,
                    "canonical_name": "林致远",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [],
                    "role_tenures": [
                        {
                            "organization_id": GD_ORG,
                            "club": "广东宏远",
                            "season": SEASON_2526,
                            "role": "PLAYER",
                        }
                    ],
                },
            ],
        },
    )
    _write_jsonl(
        seed_dir / "registration_roster.jsonl",
        [
            {
                "person_uid": seed_pdf_uid,
                "canonical_name": "林致远",
                "organization_id": GD_ORG,
                "club": "广东宏远",
                "season": SEASON_2526,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "published_at": STAMP_2526,
                "source_url": SOURCE_URL,
                "raw_sha256": seed_ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            }
        ],
    )
    _write_jsonl(
        seed_dir / "person_bio_profiles.jsonl",
        [
            {
                "person_uid": seed_vet_uid,
                "canonical_name": "周启航",
                "position": "前锋",
                "height_cm": 206,
                "weight_kg": 102,
                "birth_place": "辽宁丹东",
                "nationality": "中国",
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            }
        ],
    )
    _write_jsonl(
        seed_dir / "social_accounts.jsonl",
        [
            {
                "person_uid": seed_vet_uid,
                "organization_id": GD_ORG,
                "platform": "WEIBO",
                "status": "VERIFIED",
                "platform_uid": "wb-257-001",
                "profile_url": "https://weibo.com/u/2570001",
                "verified_at": STAMP_2526,
                "raw_sha256": seed_ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            }
        ],
    )

    instance_dir = tmp_path / "latest_instance"
    batch = _make_batch_source(instance_dir, "batch-257-e1")
    batch_ev = _write_evidence(batch, "Incoming registration and stats evidence")
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "person_uid": incoming_vet_uid,
                "canonical_name": "周启航",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_type": "D类",
                "provider_player_id": "9701",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": batch_ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            },
            {
                "person_uid": incoming_pdf_uid,
                "canonical_name": "林致远",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "provider_player_id": "9702",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": batch_ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            },
        ],
    )
    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": incoming_vet_uid,
                    "canonical_name": "周启航",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [
                        {"record_key": "cba_player_id:9701", "link_status": "same"}
                    ],
                    "role_tenures": [
                        {
                            "organization_id": GD_ORG,
                            "club": "广东东阳光",
                            "season": SEASON_2627,
                            "role": "PLAYER",
                        }
                    ],
                },
                {
                    "person_uid": incoming_pdf_uid,
                    "canonical_name": "林致远",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [
                        {"record_key": "cba_player_id:9702", "link_status": "same"}
                    ],
                    "role_tenures": [
                        {
                            "organization_id": GD_ORG,
                            "club": "广东东阳光",
                            "season": SEASON_2627,
                            "role": "PLAYER",
                        }
                    ],
                },
            ],
        },
    )
    _write_jsonl(
        batch / "career_stats.jsonl",
        [
            {
                "record_id": "stat-257-vet-2627",
                "person_uid": incoming_vet_uid,
                "player_name": "周启航",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "match_type": "常规赛",
                "games_played": 24,
                "points_per_game": 15.8,
                "rebounds_per_game": 6.4,
                "assists_per_game": 2.9,
                "source_url": "https://records.engine257.test/stats/vet",
                "raw_sha256": batch_ev,
                "rights": DEFAULT_STATS_RIGHTS,
                "provenance": {"internal_collector": "v0.7.6"},
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "engine_current"
    refresh_instance_shards(instance_dir, out_dir, history_dirs=[seed_dir], build_single_bundle=False)

    registry = _read_person_registry(out_dir)
    vet_entries = [p for p in registry["persons"] if p.get("canonical_name") == "周启航"]
    pdf_entries = [p for p in registry["persons"] if p.get("canonical_name") == "林致远"]
    assert len(vet_entries) == 1, f"Expected 1 canonical entry for 周启航, got {len(vet_entries)}"
    assert len(pdf_entries) == 1, f"Expected 1 canonical entry for 林致远, got {len(pdf_entries)}"
    assert vet_entries[0]["person_uid"] == seed_vet_uid
    assert pdf_entries[0]["person_uid"] == seed_pdf_uid

    person_pages = list((out_dir / "public_site" / "persons").glob("*.html"))
    vet_pages = [p for p in person_pages if "<title>周启航" in p.read_text(encoding="utf-8")]
    pdf_pages = [p for p in person_pages if "<title>林致远" in p.read_text(encoding="utf-8")]
    assert len(vet_pages) == 1
    assert len(pdf_pages) == 1

    vet_html = vet_pages[0].read_text(encoding="utf-8")
    assert "辽宁丹东" in vet_html
    assert "https://weibo.com/u/2570001" in vet_html
    assert "15.8" in vet_html

    res_vet = _mcp_call(out_dir / "shards", "resolve_entity", {"query": "周启航"}, tier="public")
    assert res_vet.get("status") == "RESOLVED", res_vet
    assert res_vet.get("entity_id") == seed_vet_uid

    res_pdf = _mcp_call(out_dir / "shards", "resolve_entity", {"query": "林致远"}, tier="public")
    assert res_pdf.get("status") == "RESOLVED", res_pdf
    assert res_pdf.get("entity_id") == seed_pdf_uid

    dossier = _mcp_call(out_dir / "shards", "get_person_dossier", {"person_uid": seed_vet_uid}, tier="public")
    assert dossier.get("status") == "FOUND", dossier

    stats_res = _mcp_call(
        out_dir / "shards",
        "query_stats_and_games",
        {"person_uid": seed_vet_uid, "mode": "season_stats"},
        tier="public",
    )
    assert stats_res.get("status") == "FOUND", stats_res
    assert stats_res.get("records"), stats_res


def test_e1_cross_club_homonym_isolation_and_unmerge_ledger(tmp_path: Path) -> None:
    """P3 cross-club homonyms without strong ID go to unresolved_registrations; unmerge ledger blocks re-merge."""
    instance_dir = tmp_path / "latest_instance"
    batch = _make_batch_source(instance_dir, "batch-257-homonym")
    ev = _write_evidence(batch, "Homonym and unmerge ledger evidence")

    uid_gd = "PERS-a257c1d2e3f4b111"
    uid_bj_homonym = "PERS-a257c1d2e3f4b112"
    uid_unmerge_a = "PERS-a257c1d2e3f4b113"
    uid_unmerge_b = "PERS-a257c1d2e3f4b114"

    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "person_uid": uid_gd,
                "canonical_name": "陈明远",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "provider_player_id": "9711",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            },
            {
                "person_uid": uid_bj_homonym,
                "canonical_name": "陈明远",
                "organization_id": BJ_ORG,
                "club": "北京北汽",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            },
            {
                "person_uid": uid_unmerge_a,
                "canonical_name": "赵志恒",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2526,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "published_at": STAMP_2526,
                "source_url": SOURCE_URL,
                "raw_sha256": ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            },
            {
                "person_uid": uid_unmerge_b,
                "canonical_name": "赵志恒",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            },
        ],
    )
    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": uid_gd,
                    "canonical_name": "陈明远",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9711", "link_status": "same"}],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                },
                {
                    "person_uid": uid_unmerge_a,
                    "canonical_name": "赵志恒",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2526, "role": "PLAYER"}],
                },
                {
                    "person_uid": uid_unmerge_b,
                    "canonical_name": "赵志恒",
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                },
            ],
        },
    )
    _write_jsonl(
        batch / "identity_unmerge_ledger.jsonl",
        [
            {
                "schema": "cba-kb.identity-unmerge.v1",
                "operation_id": "unmerge-257-01",
                "external_system": "CBA_PLAYER_ID",
                "external_id": "9713",
                "person_uid": uid_unmerge_b,
                "target_person_uid": uid_unmerge_a,
                "operated_at": STAMP_2627,
                "reason": "DISTINCT_PERSONS_SAME_NAME",
                "raw_sha256": ev,
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "engine_current"
    refresh_instance_shards(instance_dir, out_dir, build_single_bundle=False)

    unresolved_path = out_dir / "unresolved_registrations.json"
    assert unresolved_path.is_file(), "Cross-club unbridged homonyms must be isolated into unresolved_registrations.json"
    unresolved = json.loads(unresolved_path.read_text(encoding="utf-8"))
    assert any(
        (r.get("person_uid") == uid_bj_homonym or r.get("canonical_name") == "陈明远")
        and r.get("organization_id") == BJ_ORG
        for r in (unresolved if isinstance(unresolved, list) else unresolved.get("registrations", []))
    )

    registry = _read_person_registry(out_dir)
    reg_uids = {p["person_uid"] for p in registry["persons"]}
    assert uid_bj_homonym not in reg_uids
    assert not (out_dir / "public_site" / "persons" / f"{uid_bj_homonym.lower()}.html").exists()

    # Unmerge ledger pair must remain separate
    assert uid_unmerge_a in reg_uids and uid_unmerge_b in reg_uids

    res_homonym = _mcp_call(out_dir / "shards", "resolve_entity", {"query": "陈明远"}, tier="public")
    assert res_homonym.get("status") == "RESOLVED"
    assert res_homonym.get("entity_id") == uid_gd


def test_e1_sharded_bundle_zero_nested_tarballs(tmp_path: Path) -> None:
    """shared_core.tar.gz must never nest shards/*.tar.gz, shared_core.tar.gz, shard_manifest.json, or single_bundle.tar.gz."""
    src_dir = tmp_path / "bundle_src"
    _init_instance_root(src_dir, "bundle-257")
    (src_dir / "clubs" / GD_ORG).mkdir(parents=True, exist_ok=True)
    (src_dir / "clubs" / GD_ORG / "club.json").write_text('{"ok": true}\n', encoding="utf-8")

    # Pre-existing shard artifacts inside source_dir must be excluded when re-bundling
    (src_dir / "shards").mkdir(parents=True, exist_ok=True)
    for tar_path in (
        src_dir / "shards" / f"{GD_ORG}.tar.gz",
        src_dir / "shared_core.tar.gz",
        src_dir / "single_bundle.tar.gz",
    ):
        with tarfile.open(tar_path, "w:gz") as tf:
            pass
    (src_dir / "shard_manifest.json").write_text('{"old": true}\n', encoding="utf-8")

    out_dir = tmp_path / "bundle_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    build_sharded_bundle(src_dir, out_dir, reject_synthetic_stubs=True)

    with tarfile.open(out_dir / "shared_core.tar.gz", "r:gz") as tf:
        names = tf.getnames()
    assert not any(name.endswith(".tar.gz") for name in names), f"Nested tarballs found: {names}"
    assert "shard_manifest.json" not in names
    assert "single_bundle.tar.gz" not in names


# ---------------------------------------------------------------------------
# T-E2: Wiki benchmark regression & 4 monotonic ratchet gates
# ---------------------------------------------------------------------------


def test_e2_public_stats_projection_and_revocation_override(tmp_path: Path) -> None:
    """Default UNKNOWN_FOR_REDISTRIBUTION stats render publicly after sanitization; RESTRICTED & revocations block."""
    instance_dir = tmp_path / "latest_instance"
    batch = _make_batch_source(instance_dir, "batch-257-stats")
    ev = _write_evidence(batch, "Stats projection and revocation evidence")

    uid_public = "PERS-a257c1d2e3f4b121"
    uid_restricted = "PERS-a257c1d2e3f4b122"
    uid_revoked = "PERS-a257c1d2e3f4b123"

    roster_rows = [
        {
            "person_uid": uid_public,
            "canonical_name": "韩天宇",
            "organization_id": GD_ORG,
            "club": "广东东阳光",
            "season": SEASON_2627,
            "role": "PLAYER",
            "registration_type": "DOMESTIC",
            "provider_player_id": "9721",
            "published_at": STAMP_2627,
            "source_url": SOURCE_URL,
            "raw_sha256": ev,
            "rights": PUBLIC_RIGHTS,
            "visibility": "public_safe",
        },
        {
            "person_uid": uid_restricted,
            "canonical_name": "吴泽楷",
            "organization_id": GD_ORG,
            "club": "广东东阳光",
            "season": SEASON_2627,
            "role": "PLAYER",
            "registration_type": "DOMESTIC",
            "provider_player_id": "9722",
            "published_at": STAMP_2627,
            "source_url": SOURCE_URL,
            "raw_sha256": ev,
            "rights": PUBLIC_RIGHTS,
            "visibility": "public_safe",
        },
        {
            "person_uid": uid_revoked,
            "canonical_name": "孙浩然",
            "organization_id": GD_ORG,
            "club": "广东东阳光",
            "season": SEASON_2627,
            "role": "PLAYER",
            "registration_type": "DOMESTIC",
            "provider_player_id": "9723",
            "published_at": STAMP_2627,
            "source_url": SOURCE_URL,
            "raw_sha256": ev,
            "rights": PUBLIC_RIGHTS,
            "visibility": "public_safe",
        },
    ]
    _write_jsonl(batch / "registration_roster.jsonl", roster_rows)
    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": r["person_uid"],
                    "canonical_name": r["canonical_name"],
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": f"cba_player_id:{r['provider_player_id']}", "link_status": "same"}],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                }
                for r in roster_rows
            ],
        },
    )
    _write_jsonl(
        batch / "career_stats.jsonl",
        [
            {
                "record_id": "stat-257-pub-season",
                "person_uid": uid_public,
                "player_name": "韩天宇",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "match_type": "常规赛",
                "games_played": 30,
                "points_per_game": 17.4,
                "rebounds_per_game": 5.2,
                "assists_per_game": 4.1,
                "source_url": "https://records.engine257.test/stats/han",
                "raw_sha256": ev,
                "provenance": {"internal_node": "collector-internal-1"},
                "raw_metrics": {"raw_html_id": "secret-99"},
                "rights": DEFAULT_STATS_RIGHTS,
            },
            {
                "record_id": "stat-257-res-season",
                "person_uid": uid_restricted,
                "player_name": "吴泽楷",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "match_type": "常规赛",
                "games_played": 20,
                "points_per_game": 11.1,
                "rebounds_per_game": 3.0,
                "assists_per_game": 1.5,
                "source_url": "https://records.engine257.test/stats/wu",
                "raw_sha256": ev,
                "rights": RESTRICTED_RIGHTS,
            },
            {
                "record_id": "stat-257-rev-season",
                "person_uid": uid_revoked,
                "player_name": "孙浩然",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "match_type": "常规赛",
                "games_played": 18,
                "points_per_game": 9.8,
                "rebounds_per_game": 2.4,
                "assists_per_game": 1.2,
                "source_url": "https://records.engine257.test/stats/sun",
                "raw_sha256": ev,
                "rights": DEFAULT_STATS_RIGHTS,
            },
        ],
    )
    _write_jsonl(
        batch / "game_logs" / "games_2026_2027.jsonl",
        [
            {
                "game_id": "G-257-01",
                "record_id": "game-257-pub-01",
                "person_uid": uid_public,
                "player_name": "韩天宇",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "opponent": "深圳马可波罗",
                "season": SEASON_2627,
                "match_type": "常规赛",
                "game_date": "2026-11-12",
                "points": 24,
                "rebounds": 7,
                "assists": 5,
                "raw_sha256": ev,
                "provenance": {"internal_node": "collector-internal-1"},
                "rights": DEFAULT_STATS_RIGHTS,
            }
        ],
    )
    _write_jsonl(
        batch / "public_rights_revocations.jsonl",
        [
            {
                "schema": "cba-kb.public-rights-revocation.v1",
                "operation_id": "revoke-257-stats-01",
                "domain": "season_stats",
                "record_id": "stat-257-rev-season",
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

    pub_html = (out_dir / "public_site" / "persons" / f"{uid_public.lower()}.html").read_text(encoding="utf-8")
    assert "球员生涯数据" in pub_html and "<table" in pub_html
    assert "近期单场数据" in pub_html and "<details" in pub_html
    assert "collector-internal-1" not in pub_html
    assert "raw_metrics" not in pub_html

    res_html = (out_dir / "public_site" / "persons" / f"{uid_restricted.lower()}.html").read_text(encoding="utf-8")
    assert "11.1" not in res_html
    rev_html = (out_dir / "public_site" / "persons" / f"{uid_revoked.lower()}.html").read_text(encoding="utf-8")
    assert "9.8" not in rev_html

    mcp_pub = _mcp_call(
        out_dir / "shards",
        "query_stats_and_games",
        {"person_uid": uid_public, "mode": "season_stats"},
        tier="public",
    )
    assert mcp_pub.get("status") == "FOUND" and mcp_pub.get("records")
    dumped = json.dumps(mcp_pub, ensure_ascii=False)
    assert "raw_sha256" not in dumped and "provenance" not in dumped and "raw_metrics" not in dumped

    mcp_restricted = _mcp_call(
        out_dir / "shards",
        "query_stats_and_games",
        {"person_uid": uid_restricted, "mode": "season_stats"},
        tier="public",
    )
    assert not mcp_restricted.get("records")

    mcp_revoked = _mcp_call(
        out_dir / "shards",
        "query_stats_and_games",
        {"person_uid": uid_revoked, "mode": "season_stats"},
        tier="public",
    )
    assert not mcp_revoked.get("records")


def test_e2_veteran_lead_bio_and_club_wiki_fidelity(tmp_path: Path) -> None:
    """Veterans never get '年轻球员'; club rosters >=95% linked, Chinese foreign names, no CHRONICLER, 0 banned HTML tokens."""
    vet_uid = "PERS-a257c1d2e3f4b131"
    foreign_uid = "PERS-a257c1d2e3f4b132"
    chronicler_uid = "PERS-a257c1d2e3f4b133"

    # 1. Direct person card check: veteran with hidden birth date & multi-season / D-class contract
    vet_card = build_person_card(
        vet_uid,
        season=SEASON_2627,
        visibility="public_safe",
        card_style="wiki_v241",
        person_registry={
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": vet_uid,
                    "canonical_name": "周启航",
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "role_tenures": [
                        {"organization_id": SZ_ORG, "club": "深圳马可波罗", "season": "2023-2024", "role": "PLAYER"},
                        {"organization_id": GD_ORG, "club": "广东东阳光", "season": SEASON_2526, "role": "PLAYER"},
                        {"organization_id": GD_ORG, "club": "广东东阳光", "season": SEASON_2627, "role": "PLAYER"},
                    ],
                }
            ]
        },
        master_rows=[
            {
                "person_uid": vet_uid,
                "player_name": "周启航",
                "club": "广东东阳光",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "role": "PLAYER",
                "contract_type": "D类",
                "registration_type": "DOMESTIC",
                "source_url": "https://records.engine257.test/notice",
            }
        ],
        person_bio_profiles={
            vet_uid: {
                "person_uid": vet_uid,
                "canonical_name": "周启航",
                "position": "前锋",
                "height_cm": 206,
                "weight_kg": 102,
                "birth_date": "1989-10-11",
            }
        },
    )
    assert "年轻球员" not in vet_card.get("lead_plain_text", "")
    assert "年轻球员" not in vet_card.get("markdown", "")

    # 2. Direct club panorama card check: CHRONICLER excluded, foreign Chinese name prioritized
    club_card = build_club_panorama_card(
        GD_ORG,
        seasons=[SEASON_2526, SEASON_2627],
        visibility="public_safe",
        card_style="wiki_v241",
        organization_profile=_base_orgs()[0],
        person_registry={
            "persons": [
                {
                    "person_uid": vet_uid,
                    "canonical_name": "周启航",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                },
                {
                    "person_uid": foreign_uid,
                    "canonical_name": "特雷·伯克",
                    "aliases": ["Trey Burke"],
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                },
                {
                    "person_uid": chronicler_uid,
                    "canonical_name": "郑志鹏",
                    "primary_role": "CHRONICLER",
                    "roles": ["CHRONICLER"],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "CHRONICLER"}],
                },
            ]
        },
        master_rows=[
            {
                "person_uid": vet_uid,
                "player_name": "周启航",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
            }
        ],
        foreign_rows=[
            {
                "person_uid": foreign_uid,
                "player_name": "Trey Burke",
                "canonical_name": "特雷·伯克",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "FOREIGN",
            }
        ],
    )
    club_md = club_card.get("markdown", "")
    assert "特雷·伯克" in club_md
    assert "郑志鹏" not in club_md

    # 3. Full end-to-end HTML portal scan through refresh_instance_shards
    instance_dir = tmp_path / "latest_instance"
    batch = _make_batch_source(instance_dir, "batch-257-wiki")
    ev = _write_evidence(batch, "Full portal wiki fidelity evidence")
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "person_uid": vet_uid,
                "canonical_name": "周启航",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "contract_type": "D类",
                "provider_player_id": "9731",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            },
            {
                "person_uid": foreign_uid,
                "canonical_name": "特雷·伯克",
                "english_name": "Trey Burke",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "FOREIGN",
                "provider_player_id": "9732",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            },
        ],
    )
    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": vet_uid,
                    "canonical_name": "周启航",
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9731", "link_status": "same"}],
                    "role_tenures": [
                        {"organization_id": SZ_ORG, "season": SEASON_2526, "role": "PLAYER"},
                        {"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"},
                    ],
                },
                {
                    "person_uid": foreign_uid,
                    "canonical_name": "特雷·伯克",
                    "aliases": ["Trey Burke"],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9732", "link_status": "same"}],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                },
                {
                    "person_uid": chronicler_uid,
                    "canonical_name": "郑志鹏",
                    "status": "ACTIVE",
                    "primary_role": "CHRONICLER",
                    "roles": ["CHRONICLER"],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "CHRONICLER"}],
                },
            ],
        },
    )
    _write_manifest(batch)

    out_dir = tmp_path / "engine_current"
    refresh_instance_shards(instance_dir, out_dir, build_single_bundle=False)

    gd_club_html = (out_dir / "public_site" / "clubs" / GD_ORG.lower() / "index.html").read_text(encoding="utf-8")
    assert f"{vet_uid.lower()}.html" in gd_club_html
    assert f"{foreign_uid.lower()}.html" in gd_club_html
    assert "特雷·伯克" in gd_club_html
    assert "郑志鹏" not in gd_club_html

    for html_file in sorted((out_dir / "public_site").rglob("*.html")):
        content = html_file.read_text(encoding="utf-8")
        for label, pattern in BANNED_HTML_PATTERNS:
            assert not pattern.search(content), f"Banned token {label} leaked in {html_file.name}"


def test_e2_ratchet_gates_block_regression_and_preserve_previous_output(tmp_path: Path) -> None:
    """Any ratchet violation must reject candidate publication and preserve existing engine_current byte-for-byte."""
    instance_good = tmp_path / "good_instance"
    batch_good = _make_batch_source(instance_good, "batch-257-good")
    ev_good = _write_evidence(batch_good, "Good baseline batch")

    uid_player = "PERS-a257c1d2e3f4b141"
    _write_jsonl(
        batch_good / "registration_roster.jsonl",
        [
            {
                "person_uid": uid_player,
                "canonical_name": "周启航",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "provider_player_id": "9741",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev_good,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            }
        ],
    )
    _write_json(
        batch_good / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": uid_player,
                    "canonical_name": "周启航",
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9741", "link_status": "same"}],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                }
            ],
        },
    )
    _write_jsonl(
        batch_good / "career_stats.jsonl",
        [
            {
                "record_id": "stat-257-good-01",
                "person_uid": uid_player,
                "player_name": "周启航",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "match_type": "常规赛",
                "games_played": 25,
                "points_per_game": 14.2,
                "rebounds_per_game": 5.0,
                "assists_per_game": 2.1,
                "source_url": "https://records.engine257.test/stats/good",
                "raw_sha256": ev_good,
                "rights": DEFAULT_STATS_RIGHTS,
            }
        ],
    )
    _write_manifest(batch_good)

    engine_current = tmp_path / "engine_current"
    refresh_instance_shards(instance_good, engine_current, build_single_bundle=False)
    baseline_tree = _tree_hashes(engine_current)

    # Now feed a regressed candidate that splits 周启航 into 2 identities and drops stats
    instance_bad = tmp_path / "bad_instance"
    batch_bad = _make_batch_source(instance_bad, "batch-257-bad")
    ev_bad = _write_evidence(batch_bad, "Regressed candidate batch")
    uid_dup = "PERS-a257c1d2e3f4b142"
    _write_jsonl(
        batch_bad / "registration_roster.jsonl",
        [
            {
                "person_uid": uid_player,
                "canonical_name": "周启航",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "provider_player_id": "9741",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev_bad,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            },
            {
                "person_uid": uid_dup,
                "canonical_name": "周启航",
                "organization_id": SZ_ORG,
                "club": "深圳马可波罗",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "provider_player_id": "9749",
                "published_at": STAMP_2627,
                "source_url": SOURCE_URL,
                "raw_sha256": ev_bad,
                "rights": PUBLIC_RIGHTS,
                "visibility": "public_safe",
            },
        ],
    )
    _write_json(
        batch_bad / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": uid_player,
                    "canonical_name": "周启航",
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9741", "link_status": "same"}],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                },
                {
                    "person_uid": uid_dup,
                    "canonical_name": "周启航",
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9749", "link_status": "same"}],
                    "role_tenures": [{"organization_id": SZ_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                },
            ],
        },
    )
    _write_manifest(batch_bad)

    with pytest.raises(Exception):
        refresh_instance_shards(instance_bad, engine_current, build_single_bundle=False)

    assert _tree_hashes(engine_current) == baseline_tree


# ---------------------------------------------------------------------------
# T-E3: Oracle deployment templates & attested hot-reload contract
# ---------------------------------------------------------------------------


def test_e3_oracle_deploy_templates_security_and_hot_reload_attestation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """deploy/oracle/ templates must exist with /internal/* 403, zero secrets, and audited_shards==True on hot reload."""
    oracle_dir = REPO_ROOT / "deploy" / "oracle"
    expected_files = [
        "Caddyfile.template",
        "cba-kb-mcp.service",
        "cba-kb-engine-refresh.service",
        "cba-kb-engine-refresh.timer",
        "README_ORACLE_DEPLOY.md",
    ]
    for name in expected_files:
        assert (oracle_dir / name).is_file(), f"Missing Oracle deploy template: {name}"

    caddy_text = (oracle_dir / "Caddyfile.template").read_text(encoding="utf-8")
    assert "respond /internal/* 403" in caddy_text
    assert "<ORACLE_PUBLIC_HOST>" in caddy_text
    assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", caddy_text), "Hardcoded IPv4 found in Caddyfile.template"

    refresh_service = (oracle_dir / "cba-kb-engine-refresh.service").read_text(encoding="utf-8")
    assert "/opt/cba-kb/instance/runtime/engine_current" in refresh_service

    mcp_service = (oracle_dir / "cba-kb-mcp.service").read_text(encoding="utf-8")
    assert "CBA_KB_SHARD_ATTESTATION_KEY_FILE" in mcp_service or "/etc/cba-kb/mcp.env" in mcp_service

    # Verify attested hot reload with CBA_KB_SHARD_ATTESTATION_KEY_FILE
    key_file = tmp_path / "shard_attestation.key"
    key_file.write_text("engine257-test-attestation-key-material\n", encoding="utf-8")
    os.chmod(key_file, 0o600)
    monkeypatch.setenv("CBA_KB_SHARD_ATTESTATION_KEY_FILE", str(key_file))

    instance_dir = tmp_path / "latest_instance"
    batch = _make_batch_source(instance_dir, "batch-257-oracle")
    ev = _write_evidence(batch, "Oracle attestation reload evidence")
    uid = "PERS-a257c1d2e3f4b151"
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "person_uid": uid,
                "canonical_name": "陆沉",
                "organization_id": GD_ORG,
                "club": "广东东阳光",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "provider_player_id": "9751",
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
                    "canonical_name": "陆沉",
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": "cba_player_id:9751", "link_status": "same"}],
                    "role_tenures": [{"organization_id": GD_ORG, "season": SEASON_2627, "role": "PLAYER"}],
                }
            ],
        },
    )
    _write_manifest(batch)

    engine_current = tmp_path / "engine_current"
    refresh_instance_shards(instance_dir, engine_current, build_single_bundle=False)

    manager = ShardedHotReloadManager(shard_dir=engine_current / "shards", reload_ttl_seconds=0.0)
    initial_ds = manager.initial_load()
    server = TieredKnowledgeMCPServer(initial_ds, reload_manager=manager)
    assert getattr(server.dataset, "audited_shards", False) is True

    # Refresh a second batch and trigger hot reload
    _write_jsonl(
        batch / "story_records.jsonl",
        [
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_257000000000000000000051",
                "title": "休赛期合练纪实",
                "occurred_season": SEASON_2627,
                "occurred_date": "2026-11-18",
                "published_at": STAMP_2627,
                "review_status": "VERIFIED",
                "organization_ids": [GD_ORG],
                "organization_summary": "广东东阳光完成合练。",
                "canonical_source": {"url": SOURCE_URL, "title": "休赛期合练纪实", "raw_sha256": ev},
                "deduped_reprints": [],
                "participants": [
                    {
                        "person_uid": uid,
                        "role": "SUBJECT_INTERVIEWEE",
                        "display_name": "陆沉",
                        "public_perspective_summary": "球员参与合练。",
                        "internal_verbatim_or_note": None,
                    }
                ],
                "visibility_policy": {"public_export_allowed": True},
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )
    _write_manifest(batch)
    refresh_instance_shards(instance_dir, engine_current, build_single_bundle=False)

    candidate = manager.prepare_candidate()
    reload_result = manager.activate_candidate(server, candidate)
    assert reload_result.get("reloaded") is True
    assert getattr(server.dataset, "audited_shards", False) is True
