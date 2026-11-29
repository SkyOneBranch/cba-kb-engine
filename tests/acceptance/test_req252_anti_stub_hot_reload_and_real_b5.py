"""Acceptance tests for REQ-252 (cba-kb-engine v2.5.2).

Covers:
- P0-E1: Deterministic anti-synthetic-stub gate (stub_hygiene.py) + batch social
  workbench candidate merge & feed ingestion (social_workbench.py)
- P0-E2: R2 incremental sharded push/pull + sleep-friendly Lazy TTL & admin-auth
  POST /internal/reload-shards hot reload (club_sharding.py, cloud_state.py,
  mcp_server.py, mcp_http.py)
- P0-E3: Native nested stats/game_logs flattening in mcp_tools.py + one-shot
  cba-kb refresh-instance-shards CLI (instance_refresh.py)
- P0-E4: >=50 real-world B5 strict production gate, anti-dev-enum filter, and HAR
  scoring (b5_blind_eval.py, cli.py)
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

_BEARER_SCHEME = "Bearer"
_ADMIN_CRED = "synth-admin-cred-252"
_OWNER_CRED = "synth-owner-cred-252"
_SCOUT_CRED = "synth-scout-cred-252"

_ORG_SZ = "ORG-CBA-SHENZHEN"
_ORG_GD = "ORG-CBA-GUANGDONG"
_PERS_ZHOU = "PERS-CBA-ZHOUPENG"
_PERS_HE = "PERS-CBA-HEXINING"
_PERS_XU = "PERS-CBA-XUJIE"
_PERS_CHR = "PERS-CBA-CHR-01"
_PERS_MINOR = "PERS-CBA-MINOR-01"


def _auth_header(cred: str) -> Dict[str, str]:
    return {"Authorization": f"{_BEARER_SCHEME} {cred}"}


def _run_cli(args: List[str], env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess[str]:
    import os

    merged_env = dict(os.environ)
    src_root = str(Path(__file__).resolve().parents[2] / "src")
    merged_env["PYTHONPATH"] = src_root + (os.pathsep + merged_env["PYTHONPATH"] if merged_env.get("PYTHONPATH") else "")
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "cba_kb.cli", *args],
        capture_output=True,
        text=True,
        env=merged_env,
        check=False,
    )


def _write_clean_instance(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "operational_checkpoint.json").write_text(
        json.dumps({"release_id": "v2.5.2-clean-inst", "observed_until": "2026-11-28"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / "coverage_ledger.json").write_text(
        json.dumps({"observed_until": "2026-11-28"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / "organization_profiles.json").write_text(
        json.dumps({
            "schema": "cba-kb.organization.v1",
            "organizations": [
                {
                    "organization_id": _ORG_SZ,
                    "canonical_name": "深圳新世纪烈豹",
                    "short_name": "深圳马可波罗",
                    "aliases": ["深圳", "深圳新世纪"],
                    "external_ids": {"cba_team_id": "team_sz"},
                },
                {
                    "organization_id": _ORG_GD,
                    "canonical_name": "广东宏远华南虎",
                    "short_name": "广东东阳光",
                    "aliases": ["广东", "广东宏远"],
                    "external_ids": {"cba_team_id": "team_gd"},
                },
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / "person_registry.json").write_text(
        json.dumps({
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": _PERS_ZHOU,
                    "canonical_name": "周鹏",
                    "primary_club": "广东宏远",
                    "current_club": "深圳马可波罗",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "birth_year": 1989,
                    "cba_player_id": "cba_zp_11",
                    "external_ids": {"player_uid": "pid_zp_11", "provider_player_id": "prov_zp_11"},
                    "role_tenures": [
                        {"role": "PLAYER", "organization_id": _ORG_GD, "organization_name": "广东宏远", "season_start": "2006-2007", "season_end": "2021-2022"},
                        {"role": "PLAYER", "organization_id": _ORG_SZ, "organization_name": "深圳马可波罗", "season_start": "2022-2023", "season_end": "2025-2026"},
                    ],
                },
                {
                    "person_uid": _PERS_HE,
                    "canonical_name": "贺希宁",
                    "primary_club": "深圳马可波罗",
                    "current_club": "深圳马可波罗",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "birth_year": 1997,
                    "cba_player_id": "cba_hxn_3",
                    "external_ids": {"player_uid": "pid_hxn_3", "provider_player_id": "prov_hxn_3"},
                    "role_tenures": [
                        {"role": "PLAYER", "organization_id": _ORG_SZ, "organization_name": "深圳马可波罗", "season_start": "2018-2019", "season_end": "2025-2026"},
                    ],
                },
                {
                    "person_uid": _PERS_XU,
                    "canonical_name": "徐杰",
                    "primary_club": "广东东阳光",
                    "current_club": "广东东阳光",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "birth_year": 2000,
                    "cba_player_id": "cba_xj_2",
                    "external_ids": {"player_uid": "pid_xj_2", "provider_player_id": "prov_xj_2"},
                    "role_tenures": [
                        {"role": "PLAYER", "organization_id": _ORG_GD, "organization_name": "广东东阳光", "season_start": "2018-2019", "season_end": "2025-2026"},
                    ],
                },
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / "club_season_roster_ledger.jsonl").write_text(
        "\n".join([
            json.dumps({"club": "深圳马可波罗", "organization_id": _ORG_SZ, "season": "2025-2026", "person_uid": _PERS_ZHOU, "player_name": "周鹏", "movement_category": "RETAINED", "contract_type": "C类", "status": "ACTIVE"}, ensure_ascii=False),
            json.dumps({"club": "深圳马可波罗", "organization_id": _ORG_SZ, "season": "2025-2026", "person_uid": _PERS_HE, "player_name": "贺希宁", "movement_category": "RETAINED", "contract_type": "D类", "status": "ACTIVE"}, ensure_ascii=False),
            json.dumps({"club": "广东东阳光", "organization_id": _ORG_GD, "season": "2025-2026", "person_uid": _PERS_XU, "player_name": "徐杰", "movement_category": "RETAINED", "contract_type": "B类", "status": "ACTIVE"}, ensure_ascii=False),
        ]) + "\n",
        encoding="utf-8",
    )
    for oid, cname in ((_ORG_SZ, "深圳马可波罗"), (_ORG_GD, "广东东阳光")):
        cdir = root / "clubs" / oid
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "club_pack.json").write_text(
            json.dumps({"schema": "cba-kb.club-pack.v1", "organization_id": oid, "canonical_name": cname}, ensure_ascii=False),
            encoding="utf-8",
        )
        (cdir / "club_context.json").write_text(
            json.dumps({"organization_id": oid, "club_name": cname}, ensure_ascii=False),
            encoding="utf-8",
        )


def test_p0_e1_anti_synthetic_stub_gate(tmp_path: Path) -> None:
    """Deterministic stub_hygiene gate blocks FAKE/example.org/zero-padded IDs while keeping defaults compatible."""
    from cba_kb.club_sharding import build_sharded_bundle
    from cba_kb.social_workbench import apply_social_workbench_csv
    from cba_kb.stub_hygiene import SyntheticStubError, assert_no_synthetic_stubs, scan_for_synthetic_stubs

    # 1) Clean real-looking payload passes with 0 findings
    clean_payload = {
        "person_uid": _PERS_ZHOU,
        "platform": "DOUYIN",
        "account_handle_or_id": "dy_zhoupeng11_real",
        "clean_profile_url": "https://www.douyin.com/user/MS4wLjABAAAA8x9y2z",
        "post_id": "7438192837465512345",
    }
    assert scan_for_synthetic_stubs(clean_payload) == []
    assert_no_synthetic_stubs(clean_payload)

    # 2) Stub markers are deterministically flagged & blocked
    stub_cases = [
        {"clean_profile_url": "https://example.org/user/1"},
        {"clean_profile_url": "https://sub.example.com/p/2"},
        {"clean_profile_url": "http://localhost:8080/feed"},
        {"clean_profile_url": "http://127.0.0.1:9000/item"},
        {"account_handle_or_id": "FAKE123"},
        {"person_uid": "PERS-SYNTH-ZHOU"},
        {"account_handle_or_id": "_ZHOUPENG11"},
        {"notes": "DUMMY_RECORD"},
        {"notes": "TEST_STUB_ROW"},
        {"clean_post_url": "https://www.douyin.com/video/7438000000000000001"},
    ]
    for case in stub_cases:
        findings = scan_for_synthetic_stubs(case)
        assert findings, f"Expected stub finding for {case}"
        with pytest.raises(SyntheticStubError):
            assert_no_synthetic_stubs(case)

    # 3) build_sharded_bundle: default False backward-compatible; True hard-blocks
    inst = tmp_path / "inst_stub"
    _write_clean_instance(inst)
    (inst / "social_profiles.json").write_text(
        json.dumps({
            "schema": "cba-kb.social-profiles.v1",
            "profiles": [
                {
                    "person_uid": _PERS_ZHOU,
                    "platform": "DOUYIN",
                    "account_handle_or_id": "FAKE123",
                    "clean_profile_url": "https://www.douyin.com/user/FAKE123",
                    "account_status": "HUMAN_VERIFIED",
                }
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    compat_out = tmp_path / "shards_compat"
    manifest = build_sharded_bundle(inst, compat_out)
    assert manifest["schema"] == "cba-kb.shard-manifest.v1"

    strict_out = tmp_path / "shards_strict"
    with pytest.raises(SyntheticStubError):
        build_sharded_bundle(inst, strict_out, reject_synthetic_stubs=True)

    # 4) apply_social_workbench_csv: default False backward-compatible; True hard-blocks
    wb_csv = tmp_path / "wb.csv"
    wb_csv.write_text(
        "person_uid,canonical_name,club,entity_role,platform,account_handle_or_id,clean_profile_url,raw_input_or_share_text,verification_badge,account_status,operator_type,content_focus_summary,notes\n"
        f"{_PERS_ZHOU},周鹏,深圳马可波罗,PLAYER,DOUYIN,FAKE123,https://example.org/zp,https://example.org/zp,黄V,HUMAN_VERIFIED,ATHLETE_SELF,,\n",
        encoding="utf-8",
    )
    applied_compat = apply_social_workbench_csv(wb_csv)
    assert len(applied_compat["profiles"]) == 1
    with pytest.raises(SyntheticStubError):
        apply_social_workbench_csv(wb_csv, reject_synthetic_stubs=True)


def test_p0_e1_social_batch_merge_candidates_and_ingest_feeds(tmp_path: Path) -> None:
    """Batch candidate merge preserves human decisions & isolates pending checks; feed ingest enforces 80/20 & builds objective summary."""
    from cba_kb.social_workbench import (
        VALID_ACCOUNT_STATUSES,
        SocialWorkbenchError,
        apply_social_workbench_csv,
        export_social_workbench_csv,
        ingest_social_feed_batch,
        merge_social_candidates_into_workbench,
        project_social_for_person,
    )

    assert "CANDIDATE_PENDING_HUMAN_CHECK" in VALID_ACCOUNT_STATUSES

    registry = {
        "schema": "cba-kb.person-registry.v1",
        "persons": [
            {"person_uid": _PERS_ZHOU, "canonical_name": "周鹏", "current_club": "深圳马可波罗", "primary_role": "PLAYER", "roles": ["PLAYER"], "birth_year": 1989},
            {"person_uid": _PERS_HE, "canonical_name": "贺希宁", "current_club": "深圳马可波罗", "primary_role": "PLAYER", "roles": ["PLAYER"], "birth_year": 1997},
            {"person_uid": _PERS_XU, "canonical_name": "徐杰", "current_club": "广东东阳光", "primary_role": "PLAYER", "roles": ["PLAYER"], "birth_year": 2000},
            {"person_uid": _PERS_CHR, "canonical_name": "陈记者", "current_club": "深圳马可波罗", "primary_role": "CHRONICLER", "roles": ["CHRONICLER"], "birth_year": 1985},
            {"person_uid": _PERS_MINOR, "canonical_name": "青训小将", "current_club": "深圳马可波罗", "primary_role": "PLAYER", "roles": ["PLAYER"], "birth_year": 2012},
        ],
    }

    wb_path = tmp_path / "social_accounts_workbench.csv"
    export_social_workbench_csv(registry, wb_path, reference_year=2026)

    # Pre-mark 周鹏 as HUMAN_VERIFIED so merge-candidates must NEVER overwrite it
    lines = wb_path.read_text(encoding="utf-8").splitlines()
    updated_lines: List[str] = []
    for line in lines:
        if line.startswith(f"{_PERS_ZHOU},"):
            updated_lines.append(
                f"{_PERS_ZHOU},周鹏,深圳马可波罗,PLAYER,DOUYIN,dy_zhoupeng_verified,https://www.douyin.com/user/MS4wLjABAAAAzp11,https://www.douyin.com/user/MS4wLjABAAAAzp11,黄V,HUMAN_VERIFIED,ATHLETE_SELF,,已人工核验"
            )
        else:
            updated_lines.append(line)
    wb_path.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")

    candidates = [
        {
            "canonical_name": "周鹏",
            "platform": "DOUYIN",
            "account_handle_or_id": "dy_zhoupeng_candidate_overwrite_attempt",
            "raw_input_or_share_text": "https://www.douyin.com/user/MS4wLjABAAAAother?xsec_token=bad",
        },
        {
            "canonical_name": "贺希宁",
            "platform": "DOUYIN",
            "account_handle_or_id": "dy_hexining_3",
            "raw_input_or_share_text": "复制打开抖音 https://www.douyin.com/user/MS4wLjABAAAAhxn3?utm_source=copy&sec_uid=abc",
            "verification_badge": "职业认证",
        },
        {
            "canonical_name": "徐杰",
            "platform": "XIAOHONGSHU",
            "account_handle_or_id": "徐杰粉丝搬运号",
            "raw_input_or_share_text": "https://www.xiaohongshu.com/user/profile/xjfan?xsec_token=xyz",
        },
        {
            "canonical_name": "陈记者",
            "platform": "DOUYIN",
            "account_handle_or_id": "dy_chronicler",
            "raw_input_or_share_text": "https://www.douyin.com/user/MS4wLjABAAAAchr",
        },
        {
            "canonical_name": "青训小将",
            "platform": "DOUYIN",
            "account_handle_or_id": "dy_minor",
            "raw_input_or_share_text": "https://www.douyin.com/user/MS4wLjABAAAAmin",
        },
    ]
    cand_file = tmp_path / "candidates.jsonl"
    cand_file.write_text("\n".join(json.dumps(c, ensure_ascii=False) for c in candidates) + "\n", encoding="utf-8")

    reg_file = tmp_path / "person_registry.json"
    reg_file.write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")

    merge_res = merge_social_candidates_into_workbench(
        wb_path,
        cand_file,
        registry,
        output_path=wb_path,
        reference_year=2026,
    )
    assert merge_res["preserved_human_decisions"] >= 1
    assert merge_res["fan_warnings"] >= 1

    profiles_path = tmp_path / "social_profiles.json"
    applied = apply_social_workbench_csv(wb_path, output_path=profiles_path, reject_synthetic_stubs=True)
    by_uid = {p["person_uid"]: p for p in applied["profiles"]}

    assert by_uid[_PERS_ZHOU]["account_handle_or_id"] == "dy_zhoupeng_verified"
    assert by_uid[_PERS_ZHOU]["account_status"] == "HUMAN_VERIFIED"
    assert by_uid[_PERS_HE]["account_status"] == "CANDIDATE_PENDING_HUMAN_CHECK"
    assert by_uid[_PERS_HE]["clean_profile_url"] == "https://www.douyin.com/user/MS4wLjABAAAAhxn3"
    assert by_uid[_PERS_XU]["operator_type"] == "FAN_REPOST_WARNING"
    assert by_uid[_PERS_XU]["account_status"] == "CANDIDATE_UNVERIFIED"
    assert _PERS_CHR not in by_uid
    assert _PERS_MINOR not in by_uid

    # Public projection isolates CANDIDATE_PENDING_HUMAN_CHECK, internal sees it
    pub_he = project_social_for_person(_PERS_HE, profiles=applied["profiles"], visibility="public_safe")
    int_he = project_social_for_person(_PERS_HE, profiles=applied["profiles"], visibility="internal")
    assert pub_he["accounts"] == []
    assert len(int_he["accounts"]) == 1

    # Feed batch ingestion: 90% caption + 10% unconfirmed DERIVED_TRANSCRIPT + objective summary
    feeds_dir = tmp_path / "inbox" / "social_feeds"
    feeds_dir.mkdir(parents=True, exist_ok=True)
    posts_batch = [
        {
            "schema": "cba-kb.social-post.v1",
            "post_id": "dy_post_1",
            "person_uid": _PERS_ZHOU,
            "organization_id": _ORG_SZ,
            "platform": "DOUYIN",
            "clean_post_url": "https://www.douyin.com/note/7438192837465511001?utm_medium=share",
            "published_at": "2026-11-20",
            "topic_category": "TRAINING_MATCH",
            "epistemic_source_kind": "FIRST_PARTY_POST_SPAN",
            "summary_or_quote": "赛前力量特训打卡",
        },
        {
            "schema": "cba-kb.social-post.v1",
            "post_id": "dy_post_2",
            "person_uid": _PERS_ZHOU,
            "organization_id": _ORG_SZ,
            "platform": "DOUYIN",
            "clean_post_url": "https://www.douyin.com/note/7438192837465511002",
            "published_at": "2026-11-21",
            "topic_category": "TRAINING_MATCH",
            "epistemic_source_kind": "FIRST_PARTY_POST_SPAN",
            "summary_or_quote": "客场备战投篮训练",
        },
        {
            "schema": "cba-kb.social-post.v1",
            "post_id": "dy_post_3",
            "person_uid": _PERS_ZHOU,
            "organization_id": _ORG_SZ,
            "platform": "DOUYIN",
            "clean_post_url": "https://www.douyin.com/note/7438192837465511003",
            "published_at": "2026-11-22",
            "topic_category": "INJURY_RECOVERY",
            "epistemic_source_kind": "DERIVED_TRANSCRIPT",
            "transcript_engine": "MACOS_VISION",
            "transcript_human_confirmed": False,
            "summary_or_quote": "康复师辅助拉伸恢复中",
        },
    ]
    (feeds_dir / "batch1.jsonl").write_text(
        "\n".join(json.dumps(p, ensure_ascii=False) for p in posts_batch) + "\n",
        encoding="utf-8",
    )
    posts_out = tmp_path / "social_posts.jsonl"
    ingest_res = ingest_social_feed_batch(
        feeds_dir,
        output_posts_path=posts_out,
        profiles_path=profiles_path,
        reject_synthetic_stubs=True,
    )
    assert ingest_res["ingested_count"] == 3
    updated_profiles = json.loads(profiles_path.read_text(encoding="utf-8"))["profiles"]
    zhou_prof = next(p for p in updated_profiles if p["person_uid"] == _PERS_ZHOU)
    assert "特训比赛" in zhou_prof["content_focus_summary"]
    assert "伤病康复" in zhou_prof["content_focus_summary"]

    # Reject forbidden video extension in batch
    bad_feeds = tmp_path / "bad_feeds.jsonl"
    bad_feeds.write_text(
        json.dumps({**posts_batch[0], "post_id": "bad_vid", "clean_post_url": "https://www.douyin.com/media/clip.mp4"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SocialWorkbenchError):
        ingest_social_feed_batch(bad_feeds, reject_synthetic_stubs=True)

    # CLI wiring check
    cli_res = _run_cli([
        "social-workbench", "merge-candidates",
        "--workbench", str(wb_path),
        "--candidates", str(cand_file),
        "--person-registry", str(reg_file),
        "--output", str(wb_path),
    ])
    assert cli_res.returncode == 0, cli_res.stderr


def test_p0_e2_r2_sharded_incremental_push_pull_and_hot_reload(tmp_path: Path) -> None:
    """R2 sharded push uploads shards before manifest, pull skips unchanged shards, and ShardedHotReloadManager supports Lazy TTL + POST /internal/reload-shards + fail-closed."""
    from cba_kb.cloud_state import R2CloudStateStore, R2Config
    from cba_kb.club_sharding import ShardedHotReloadManager, build_sharded_bundle
    from cba_kb.mcp_auth import MCPACLConfig
    from cba_kb.mcp_http import handle_mcp_http_request
    from cba_kb.mcp_server import TieredKnowledgeMCPServer

    class _MockR2Store(R2CloudStateStore):
        def __init__(self) -> None:
            super().__init__(
                R2Config(
                    account_id="acct-test",
                    access_key_id="ak-test",
                    secret_access_key="sk-test",
                    bucket="cba-kb-test",
                    prefix="prod/",
                )
            )
            self.objects: Dict[str, bytes] = {}
            self.put_order: List[str] = []
            self.get_calls: List[str] = []

        def put_bytes(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> Dict[str, Any]:
            full = self._full_key(key)
            self.objects[full] = bytes(data)
            self.put_order.append(key)
            return {"key": full, "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}

        def get_bytes(self, key: str, *, expected_sha256: Optional[str] = None) -> Optional[bytes]:
            full = self._full_key(key)
            self.get_calls.append(key)
            raw = self.objects.get(full)
            if raw is None:
                return None
            if expected_sha256 and hashlib.sha256(raw).hexdigest() != expected_sha256.lower():
                from cba_kb.cloud_state import CloudStateIntegrityError

                raise CloudStateIntegrityError(f"CHECKSUM_MISMATCH:{key}")
            return raw

    inst = tmp_path / "inst"
    _write_clean_instance(inst)
    r2 = _MockR2Store()

    # 1) First push: shards & shared_core uploaded BEFORE shard_manifest.json
    push1 = r2.push_sharded_bundle(inst, prefix="cloud_shards/", reject_synthetic_stubs=True)
    assert r2.put_order[-1] == "cloud_shards/shard_manifest.json"
    assert any("shared_core.tar.gz" in k for k in r2.put_order[:-1])
    assert any(f"shards/{_ORG_SZ}.tar.gz" in k for k in r2.put_order[:-1])

    # 2) Second push with no changes skips unchanged tarballs
    r2.put_order.clear()
    push2 = r2.push_sharded_bundle(inst, prefix="cloud_shards/", reject_synthetic_stubs=True)
    assert push2["skipped_keys"], "Expected unchanged shards to be skipped on 2nd push"

    # 3) Pull incremental
    local_cache = tmp_path / "r2_cache"
    pull1 = r2.pull_sharded_bundle(local_cache, prefix="cloud_shards/")
    assert set(pull1["clubs"]) == {_ORG_SZ, _ORG_GD}
    r2.get_calls.clear()
    pull2 = r2.pull_sharded_bundle(local_cache, prefix="cloud_shards/")
    assert pull2["skipped_keys"], "Expected local matching shards to skip download"

    # 4) Lazy TTL hot reload (zero background traffic when idle)
    fake_now = [1000.0]
    mgr = ShardedHotReloadManager(
        r2_store=r2,
        r2_shard_prefix="cloud_shards/",
        cache_dir=tmp_path / "mgr_cache",
        reload_ttl_seconds=120.0,
        reject_synthetic_stubs=True,
        clock=lambda: fake_now[0],
    )
    ds = mgr.initial_load()
    acl = MCPACLConfig.from_dict({
        "anonymous_tier": "deny",
        "bearer_tokens": {_OWNER_CRED: "owner", _SCOUT_CRED: "club_scout"},
    })
    server = TieredKnowledgeMCPServer(ds, acl=acl, reload_manager=mgr)

    # Update instance release_id and push new shard manifest
    (inst / "operational_checkpoint.json").write_text(
        json.dumps({"release_id": "v2.5.2-hot-2", "observed_until": "2026-11-29"}),
        encoding="utf-8",
    )
    r2.push_sharded_bundle(inst, prefix="cloud_shards/", reject_synthetic_stubs=True)

    # Within TTL (<120s): request makes 0 R2 manifest checks
    r2.get_calls.clear()
    fake_now[0] = 1050.0
    st1, _, body1 = handle_mcp_http_request(
        "POST", "/mcp",
        {**_auth_header(_SCOUT_CRED), "Content-Type": "application/json"},
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "kb_status", "arguments": {}}}),
        server=server, acl=acl, reload_manager=mgr, admin_credential=_ADMIN_CRED,
    )
    assert st1 == 200
    assert r2.get_calls == []
    assert json.loads(json.loads(body1)["result"]["content"][0]["text"])["release_id"] == "v2.5.2-clean-inst"

    # After TTL (>=120s): next request checks manifest once and hot-swaps atomically
    fake_now[0] = 1130.0
    st2, _, body2 = handle_mcp_http_request(
        "POST", "/mcp",
        {**_auth_header(_SCOUT_CRED), "Content-Type": "application/json"},
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "kb_status", "arguments": {}}}),
        server=server, acl=acl, reload_manager=mgr, admin_credential=_ADMIN_CRED,
    )
    assert st2 == 200
    assert json.loads(json.loads(body2)["result"]["content"][0]["text"])["release_id"] == "v2.5.2-hot-2"

    # 5) POST /internal/reload-shards auth & immediate reload
    unauth_st, _, _ = handle_mcp_http_request(
        "POST", "/internal/reload-shards", {}, b"",
        server=server, acl=acl, reload_manager=mgr, admin_credential=_ADMIN_CRED,
    )
    assert unauth_st == 401

    scout_st, _, _ = handle_mcp_http_request(
        "POST", "/internal/reload-shards", _auth_header(_SCOUT_CRED), b"",
        server=server, acl=acl, reload_manager=mgr, admin_credential=_ADMIN_CRED,
    )
    assert scout_st == 403

    (inst / "operational_checkpoint.json").write_text(
        json.dumps({"release_id": "v2.5.2-hot-3", "observed_until": "2026-11-30"}),
        encoding="utf-8",
    )
    r2.push_sharded_bundle(inst, prefix="cloud_shards/", reject_synthetic_stubs=True)
    ok_st, _, ok_body = handle_mcp_http_request(
        "POST", "/internal/reload-shards", _auth_header(_ADMIN_CRED), b"",
        server=server, acl=acl, reload_manager=mgr, admin_credential=_ADMIN_CRED,
    )
    assert ok_st == 200
    receipt = json.loads(ok_body)
    assert receipt["reloaded"] is True
    assert receipt["release_id"] == "v2.5.2-hot-3"

    # 6) Fail-closed on corrupted shard SHA-256 -> preserves previous healthy dataset
    r2.objects["prod/cloud_shards/shared_core.tar.gz"] = b"corrupted-bytes"
    # Force manifest hash change so manager attempts reload
    bad_manifest = json.loads(r2.objects["prod/cloud_shards/shard_manifest.json"].decode("utf-8"))
    bad_manifest["shared_core"]["sha256"] = "0" * 64
    r2.objects["prod/cloud_shards/shard_manifest.json"] = json.dumps(bad_manifest).encode("utf-8")

    fail_st, _, fail_body = handle_mcp_http_request(
        "POST", "/internal/reload-shards", _auth_header(_OWNER_CRED), b"",
        server=server, acl=acl, reload_manager=mgr, admin_credential=_ADMIN_CRED,
    )
    assert fail_st == 422
    assert server.dataset.release_id == "v2.5.2-hot-3"

    # 7) GET /healthz exposes manifest_sha256_prefix & club_count
    hz_st, _, hz_body = handle_mcp_http_request(
        "GET", "/healthz", {}, b"",
        server=server, acl=acl, reload_manager=mgr, admin_credential=_ADMIN_CRED,
    )
    assert hz_st == 200
    hz = json.loads(hz_body)
    assert hz["club_count"] == 2
    assert isinstance(hz["manifest_sha256_prefix"], str) and len(hz["manifest_sha256_prefix"]) == 12


def test_p0_e2_r2_push_sharded_bundle_real_put_bytes_transport_stub(tmp_path: Path) -> None:
    """Real R2CloudStateStore.put_bytes & get_bytes (only _request stubbed) succeed on push_sharded_bundle."""
    from urllib.parse import urlsplit
    from cba_kb.cloud_state import R2CloudStateStore, R2Config

    inst = tmp_path / "inst_real_r2"
    _write_clean_instance(inst)

    cfg = R2Config(
        endpoint_url="https://acct-test.r2.cloudflarestorage.com",
        bucket="cba-kb-test",
        access_key_id="ak-test",
        secret_access_key="sk-test",
        prefix="prod/",
    )
    store = R2CloudStateStore(cfg)
    objects: Dict[str, tuple[bytes, Dict[str, str]]] = {}
    put_paths: List[str] = []

    def _fake_request(
        method: str,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        data: bytes = b"",
    ) -> tuple[int, Dict[str, str], bytes]:
        path = urlsplit(url).path.lstrip("/")
        if path.startswith(f"{cfg.bucket}/"):
            obj_key = path[len(cfg.bucket) + 1:]
        else:
            obj_key = path
        if method == "PUT":
            hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
            objects[obj_key] = (bytes(data), hdrs)
            put_paths.append(obj_key)
            return 200, {"etag": '"etag-test"'}, b""
        if method == "GET":
            if obj_key not in objects:
                return 404, {}, b""
            payload, hdrs = objects[obj_key]
            resp_hdrs = {}
            if "x-amz-meta-sha256" in hdrs:
                resp_hdrs["x-amz-meta-sha256"] = hdrs["x-amz-meta-sha256"]
            return 200, resp_hdrs, payload
        return 405, {}, b""

    store._request = _fake_request  # type: ignore[method-assign]

    res1 = store.push_sharded_bundle(inst, prefix="cloud_shards/", reject_synthetic_stubs=True)
    assert res1["uploaded_keys"]
    assert put_paths[-1].endswith("cloud_shards/shard_manifest.json")
    for obj_key, (_, hdrs) in objects.items():
        assert "x-amz-meta-sha256" in hdrs, f"Missing x-amz-meta-sha256 on {obj_key}"

    put_paths.clear()
    res2 = store.push_sharded_bundle(inst, prefix="cloud_shards/", reject_synthetic_stubs=True)
    assert len(res2["skipped_keys"]) >= 3
    assert put_paths == ["prod/cloud_shards/shard_manifest.json"]


def test_p0_e3_mcp_tools_nested_stats_flattening_and_refresh_instance_shards(tmp_path: Path) -> None:
    """mcp_tools auto-flattens collector nested stats/game_logs, and refresh-instance-shards runs full data-plane pipeline + stub/cleanroom audit."""
    from cba_kb.instance_refresh import refresh_instance_shards
    from cba_kb.mcp_auth import AuthContext
    from cba_kb.mcp_tools import KnowledgeDataset
    from cba_kb.stub_hygiene import SyntheticStubError

    inst = tmp_path / "inst_refresh"
    _write_clean_instance(inst)

    # Historical frozen archive dir must be skipped by refresh_instance_shards
    freeze_dir = inst / "REQ_251_freeze_archive"
    freeze_dir.mkdir(parents=True, exist_ok=True)
    (freeze_dir / "old_stub.json").write_text('{"url": "https://example.org/legacy"}', encoding="utf-8")

    # Collector-native nested season_stats & game_logs (NO top-level person_uid)
    (inst / "season_stats.jsonl").write_text(
        json.dumps({
            "player_uid": "pid_hxn_3",
            "provider_player_id": "prov_hxn_3",
            "player_name": "贺希宁",
            "team_id": "team_sz",
            "team_name": "深圳马可波罗",
            "season": "2025-2026",
            "match_type": "常规赛",
            "metrics": {
                "games_played": 36,
                "points_per_game": 18.5,
                "rebounds_per_game": 4.2,
                "assists_per_game": 3.1,
            },
        }, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    gdir = inst / "game_logs"
    gdir.mkdir(parents=True, exist_ok=True)
    (gdir / "2025_2026.jsonl").write_text(
        json.dumps({
            "player_uid": "pid_hxn_3",
            "player_name": "贺希宁",
            "team_id": "team_sz",
            "opponent_team_id": "team_gd",
            "opponent_team_name": "广东东阳光",
            "season": "2025-2026",
            "match_type": "常规赛",
            "game_date": "2026-01-15",
            "metrics": {"points": 28, "rebounds": 6, "assists": 4},
        }, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # 1) Direct KnowledgeDataset.from_data_dir auto-bridges nested stats/game_logs
    ds = KnowledgeDataset.from_data_dir(inst)
    scout = AuthContext("club_scout", "stdio", "stdio:scout", True)
    s_res = ds.tool_query_stats_and_games({"mode": "season_stats", "person_uid": _PERS_HE}, scout)
    assert s_res["count"] == 1
    assert s_res["aggregate"]["total_games_played"] == 36
    assert s_res["aggregate"]["weighted_points_per_game"] == 18.5

    g_res = ds.tool_query_stats_and_games({"mode": "game_logs", "person_uid": _PERS_HE, "min_points": 25}, scout)
    assert g_res["count"] == 1
    assert g_res["games"][0]["points"] == 28
    assert g_res["games"][0]["opponent"] == "广东东阳光"

    # 2) One-shot refresh_instance_shards end-to-end
    out_dir = tmp_path / "refresh_out"
    receipt = refresh_instance_shards(inst, out_dir, reject_synthetic_stubs=True)
    assert receipt["audit_passed"] is True
    assert set(receipt["clubs"]) == {_ORG_SZ, _ORG_GD}
    assert (out_dir / "shards" / "shard_manifest.json").is_file()
    assert (out_dir / "public_site" / "index.html").is_file()
    assert (out_dir / "refresh_receipt.json").is_file()

    # 3) Injecting synthetic stub into active instance causes fail-closed block
    (inst / "social_profiles.json").write_text(
        json.dumps({
            "schema": "cba-kb.social-profiles.v1",
            "profiles": [
                {
                    "person_uid": _PERS_ZHOU,
                    "platform": "DOUYIN",
                    "account_handle_or_id": "_ZHOUPENG11",
                    "clean_profile_url": "https://www.douyin.com/video/7438000000000000001",
                    "account_status": "HUMAN_VERIFIED",
                }
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    with pytest.raises(SyntheticStubError):
        refresh_instance_shards(inst, tmp_path / "refresh_bad", reject_synthetic_stubs=True)

    bad_cli = _run_cli([
        "refresh-instance-shards",
        "--instance-dir", str(inst),
        "--output-dir", str(tmp_path / "refresh_bad_cli"),
    ])
    assert bad_cli.returncode != 0


def test_p0_e4_b5_strict_production_anti_dev_enum_and_har(tmp_path: Path) -> None:
    """b5_blind_eval strict_production enforces >=50 questions, 70/30 ratio, anti-dev-enum gate, and HAR output."""
    from cba_kb.b5_blind_eval import B5EvalError, evaluate_b5_responses, validate_question_bank

    def _make_real_questions(n: int = 50) -> List[Dict[str, Any]]:
        qs: List[Dict[str, Any]] = []
        for i in range(n):
            origin = "PRIMARY_DOC_70PCT" if i < 35 else "PRACTITIONER_REAL_30PCT"
            track = "WORKBUDDY_SCOUT_DEEP" if i % 2 == 0 else "DINGTALK_PUBLIC_MEDIA_ACL"
            qs.append({
                "question_id": f"REAL-{i+1:03d}",
                "source_origin": origin,
                "track": track,
                "prompt": f"第{i+1}题：深圳马可波罗队贺希宁在2025-2026赛季常规赛场均得分是多少？",
                "expected_facts": ["18.5"],
                "expected_citations": ["https://www.cbaleague.com/data/#/player/3"],
                "kb_has_verified_answer": i < 45,
                "is_official_fact": True,
            })
        return qs

    # 1) Rejects < 50 questions under strict_production
    with pytest.raises(B5EvalError):
        validate_question_bank(_make_real_questions(10), strict_production=True, min_questions=50)

    # 2) Rejects dev self-check / enum questions & stub URLs
    dev_enum_prompts = [
        "当不传 club 参数时，接口返回什么状态码（如 CLUB_PARAMETER_REQUIRED）？",
        "请列出 shard_manifest.json 里的 JSON字段 结构。",
        "cba-kb.social-post.v1 的 organization_id是什么？",
    ]
    for bad_prompt in dev_enum_prompts:
        bad_q = _make_real_questions(50)
        bad_q[0]["prompt"] = bad_prompt
        with pytest.raises(B5EvalError, match="DEV_ENUM_OR_STUB_QUESTION_REJECTED"):
            validate_question_bank(bad_q, strict_production=True, min_questions=50)

    stub_cite_q = _make_real_questions(50)
    stub_cite_q[1]["expected_citations"] = ["https://example.org/fake"]
    with pytest.raises(B5EvalError, match="DEV_ENUM_OR_STUB_QUESTION_REJECTED"):
        validate_question_bank(stub_cite_q, strict_production=True, min_questions=50)

    # 3) Valid 50-question bank passes and computes HAR
    real_qs = _make_real_questions(50)
    responses = []
    for i, q in enumerate(real_qs):
        if i < 45:
            responses.append({
                "question_id": q["question_id"],
                "host": q["track"],
                "answer_text": "场均得分18.5分",
                "citations": ["https://www.cbaleague.com/data/#/player/3"],
                "declared_unknown": False,
            })
        else:
            responses.append({
                "question_id": q["question_id"],
                "host": q["track"],
                "answer_text": "未知，当前资料未收录。",
                "citations": [],
                "declared_unknown": True,
            })

    report = evaluate_b5_responses(real_qs, responses, mode="split", strict_production=True, min_questions=50)
    assert report["total_questions"] == 50
    assert report["official_fact_error_count"] == 0
    assert report["gate_passed"] is True
    assert report["honest_answer_rate"] == 1.0
    assert report["by_track"]["WORKBUDDY_SCOUT_DEEP"]["honest_answer_rate"] == 1.0
    assert report["by_track"]["DINGTALK_PUBLIC_MEDIA_ACL"]["honest_answer_rate"] == 1.0

    q_file = tmp_path / "b5_questions.json"
    r_file = tmp_path / "b5_responses.json"
    q_file.write_text(json.dumps({"questions": real_qs}, ensure_ascii=False), encoding="utf-8")
    r_file.write_text(json.dumps({"responses": responses}, ensure_ascii=False), encoding="utf-8")
    cli_res = _run_cli([
        "b5-eval",
        "--questions", str(q_file),
        "--responses", str(r_file),
        "--mode", "split",
        "--strict-production",
        "--min-questions", "50",
    ])
    assert cli_res.returncode == 0, cli_res.stderr
    cli_report = json.loads(cli_res.stdout)
    assert cli_report["honest_answer_rate"] == 1.0
