"""Regression tests closing Codex Q1+Q2 blockers B1–B8 for REQ-260 (v2.6.0)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from cba_kb.canonical_projection import (
    build_lineage_accounting_ledger,
    classify_person_age_status,
    ingest_ten_year_domestic_corpus,
    is_minor_person,
    resolve_atomic_contract_rows,
    validate_public_html_visible_text,
)
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import MCPACLConfig
from cba_kb.mcp_http import handle_mcp_http_request
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset

GD_ORG = "ORG-CBA-GUANGDONG"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"
SRC_PRIMARY = "https://records.req260b.test/primary"
SRC_SECONDARY = "https://records.req260b.test/secondary"
PUBLIC_RIGHTS = {"public_export_allowed": True}


def _wjson(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _wjsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _wev(batch: Path, text: str) -> str:
    blob = text.encode("utf-8")
    digest = hashlib.sha256(blob).hexdigest()
    p = batch / "evidence" / f"{digest}.txt"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(blob)
    return digest


def _wmanifest(batch: Path) -> None:
    files = {
        p.relative_to(batch).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(batch.rglob("*"))
        if p.is_file() and p.name != "manifest.json"
    }
    _wjson(batch / "manifest.json", {"contract_version": "0.2.0", "batch_id": batch.name, "files_sha256": files})


def _make_batch(inst: Path, name: str, persons: list[dict]) -> Path:
    batch = inst / "snapshots" / name
    _wjson(
        batch / "organization_profiles.json",
        {
            "schema": "cba-kb.organization-profiles.v1",
            "organizations": [
                {
                    "organization_id": GD_ORG,
                    "canonical_name": "广东东阳光",
                    "short_name": "广东",
                    "aliases": ["广东宏远"],
                    "cba_team_id": "29124",
                    "seasons": [SEASON_2526, SEASON_2627],
                }
            ],
        },
    )
    _wjson(
        batch / "operational_checkpoint.json",
        {"release_id": name, "target_season": SEASON_2627, "observed_until": "2026-11-28"},
    )
    _wjson(batch / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons})
    cur = inst / "current"
    if cur.exists() or cur.is_symlink():
        cur.unlink()
    cur.symlink_to(f"snapshots/{name}", target_is_directory=True)
    return batch


def _mcp_public(out_dir: Path, tool: str, args: dict) -> dict:
    acl = MCPACLConfig(anonymous_tier="public", bearer_tokens={})
    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    srv = TieredKnowledgeMCPServer(ds, acl=acl)
    status, _, body = handle_mcp_http_request(
        "POST",
        "/mcp",
        {"Content-Type": "application/json", "Accept": "application/json"},
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}),
        server=srv,
        acl=acl,
    )
    assert status == 200
    payload = json.loads(body)
    assert not payload["result"].get("isError"), payload
    return json.loads(payload["result"]["content"][0]["text"])


def test_b1_restricted_contract_never_leaks_to_public_mcp(tmp_path: Path) -> None:
    inst = tmp_path / "inst_b1"
    uid = "PERS-a260b1000001"
    batch = _make_batch(
        inst,
        "batch-b1",
        [
            {
                "person_uid": uid,
                "canonical_name": "陆明远",
                "aliases": [],
                "status": "ACTIVE",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "role_tenures": [
                    {
                        "organization_id": GD_ORG,
                        "organization_name": "广东东阳光",
                        "season_start": SEASON_2526,
                        "season_end": SEASON_2526,
                        "role": "PLAYER",
                    }
                ],
            }
        ],
    )
    ev = _wev(batch, "Restricted internal contract evidence")
    _wjsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-B1-RESTRICTED",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "陆明远",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "contract_category": "D",
                "contract_term_raw": "SYNTHETIC_RESTRICTED_CONTRACT",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SRC_PRIMARY,
                "raw_sha256": ev,
                "visibility": "internal_full",
                "rights": {"public_export_allowed": False},
            }
        ],
    )
    _wmanifest(batch)
    out = tmp_path / "out_b1"
    refresh_instance_shards(inst, out)
    dossier_text = json.dumps(_mcp_public(out, "get_person_dossier", {"person_uid": uid}), ensure_ascii=False)
    assert "SYNTHETIC_RESTRICTED_CONTRACT" not in dossier_text


def test_b2_flipped_priority_html_and_mcp_agree_on_winning_source_b(tmp_path: Path) -> None:
    inst = tmp_path / "inst_b2"
    uid = "PERS-a260b2000001"
    batch = _make_batch(
        inst,
        "batch-b2",
        [
            {
                "person_uid": uid,
                "canonical_name": "顾承泽",
                "aliases": [],
                "status": "ACTIVE",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "role_tenures": [],
            }
        ],
    )
    ev_a = _wev(batch, "Source A lower priority")
    ev_b = _wev(batch, "Source B higher priority")
    _wjsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-B2-A",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "顾承泽",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "contract_category": "A1",
                "contract_expires_on": "2027-07-31",
                "source_priority": 2,
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SRC_SECONDARY,
                "raw_sha256": ev_a,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
            {
                "record_id": "REG-B2-B",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "顾承泽",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "contract_category": "B",
                "contract_expires_on": "2028-07-31",
                "source_priority": 1,
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SRC_PRIMARY,
                "raw_sha256": ev_b,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
        ],
    )
    _wmanifest(batch)
    out = tmp_path / "out_b2"
    refresh_instance_shards(inst, out)
    dossier = _mcp_public(out, "get_person_dossier", {"person_uid": uid})
    cs = dossier["summary"]["contract_summary"]
    assert cs["contract_category"] == "B"
    assert cs["contract_expires_on"] == "2028-07-31"


def test_b3_lineage_ledger_rejects_missing_inputs_and_non_sha256() -> None:
    ledger = build_lineage_accounting_ledger(
        input_entries=[],
        output_entries=[
            {
                "output_id": "person:PERS-fake",
                "domain": "person_projection",
                "source_input_ids": ["MISSING"],
                "source_sha256s": ["not-a-sha256"],
            }
        ],
    ).to_dict()
    assert ledger["summary"]["traced_outputs"] == 0
    assert ledger["summary"]["orphan_outputs"] == 1


def test_b4_undecided_and_unmerged_historical_links_never_promote_to_pers() -> None:
    persons: list[dict] = []
    orgs = [{"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "aliases": []}]
    rows = [
        {
            "record_key": "2018-2019|guangdong_hongyuan|01|待定甲",
            "season": "2018-2019",
            "club_id": "guangdong_hongyuan",
            "club_official": "广东宏远",
            "player": "待定甲",
            "registration_status": "注册完成",
        },
        {
            "record_key": "2018-2019|guangdong_hongyuan|02|拆分乙",
            "season": "2018-2019",
            "club_id": "guangdong_hongyuan",
            "club_official": "广东宏远",
            "player": "拆分乙",
            "registration_status": "注册完成",
        },
    ]
    id_reg = {
        "players": [{"player_uid": "CBA_OFFICIAL_99999", "cba_player_id": "99999", "canonical_name": "拆分乙"}],
        "record_links": [
            {"player_uid": "UNDECIDED_123", "record_key": rows[0]["record_key"], "link_status": "undecided"},
            {"player_uid": "CBA_OFFICIAL_99999", "record_key": rows[1]["record_key"], "link_status": "same"},
        ],
    }
    verified, undecided, _ = ingest_ten_year_domestic_corpus(
        rows,
        id_reg,
        persons,
        orgs,
        unmerge_rows=[{"record_key": rows[1]["record_key"]}],
    )
    assert verified == []
    assert persons == []
    assert len(undecided[GD_ORG]) == 2


def test_b5_registration_method_internal_id_blocked_and_visible_html_guard_case_insensitive(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        validate_public_html_visible_text("<article><p>org-cba-guardprobe</p></article>", label="test.html")
    with pytest.raises(ValueError):
        validate_public_html_visible_text("<article><p>status is unknown</p></article>", label="test.html")

    inst = tmp_path / "inst_b5"
    uid = "PERS-a260b5000001"
    batch = _make_batch(
        inst,
        "batch-b5",
        [
            {
                "person_uid": uid,
                "canonical_name": "方逸晨",
                "aliases": [],
                "status": "ACTIVE",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "role_tenures": [],
            }
        ],
    )
    ev = _wev(batch, "Guard probe evidence")
    _wjsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-B5-PROBE",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "方逸晨",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "registration_method": "org-cba-guardprobe",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SRC_PRIMARY,
                "raw_sha256": ev,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )
    _wmanifest(batch)
    with pytest.raises(ValueError):
        refresh_instance_shards(inst, tmp_path / "out_b5")


def test_b6_historical_as_of_club_roster_restores_pre_cancellation_player(tmp_path: Path) -> None:
    inst = tmp_path / "inst_b6"
    uid = "PERS-a260b6000001"
    batch = _make_batch(
        inst,
        "batch-b6",
        [
            {
                "person_uid": uid,
                "canonical_name": "沈亦舟",
                "aliases": [],
                "status": "ACTIVE",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "role_tenures": [
                    {
                        "organization_id": GD_ORG,
                        "organization_name": "广东东阳光",
                        "season_start": SEASON_2526,
                        "season_end": SEASON_2526,
                        "role": "PLAYER",
                    }
                ],
            }
        ],
    )
    ev1 = _wev(batch, "t1 pre")
    ev2 = _wev(batch, "t2 reg")
    ev3 = _wev(batch, "t3 cancel")
    _wjsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-B6-1",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "沈亦舟",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "PRE_REGISTERED",
                "registration_status_raw": "预注册完成",
                "published_at": "2026-08-15T00:00:00Z",
                "effective_at": "2026-08-15T00:00:00Z",
                "source_url": SRC_PRIMARY,
                "raw_sha256": ev1,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
            {
                "record_id": "REG-B6-2",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "沈亦舟",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "registration_status_raw": "注册完成",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "source_url": SRC_PRIMARY,
                "raw_sha256": ev2,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
            {
                "record_id": "REG-B6-3",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "沈亦舟",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "CANCELLED",
                "registration_status_raw": "取消注册",
                "published_at": "2026-10-15T00:00:00Z",
                "effective_at": "2026-10-15T00:00:00Z",
                "source_url": SRC_PRIMARY,
                "raw_sha256": ev3,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            },
        ],
    )
    _wmanifest(batch)
    out = tmp_path / "out_b6"
    refresh_instance_shards(inst, out)

    r_t1 = _mcp_public(out, "get_club_roster", {"club": GD_ORG, "season": SEASON_2627, "as_of": "2026-08-20T00:00:00Z"})
    r_t2 = _mcp_public(out, "get_club_roster", {"club": GD_ORG, "season": SEASON_2627, "as_of": "2026-09-15T00:00:00Z"})
    r_t3 = _mcp_public(out, "get_club_roster", {"club": GD_ORG, "season": SEASON_2627, "as_of": "2026-11-01T00:00:00Z"})

    dom_t1 = [x for x in r_t1["active_roster"]["domestic"] if x.get("person_uid") == uid]
    dom_t2 = [x for x in r_t2["active_roster"]["domestic"] if x.get("person_uid") == uid]
    dom_t3 = [x for x in r_t3["active_roster"]["domestic"] if x.get("person_uid") == uid]
    assert len(dom_t1) == 1 and dom_t1[0]["display_status"] == "预注册完成"
    assert len(dom_t2) == 1 and dom_t2[0]["display_status"] == "注册完成"
    assert len(dom_t3) == 0


def test_b7_atomic_contract_conflict_detects_method_and_term_raw_disagreement() -> None:
    winner, conflicts, disps = resolve_atomic_contract_rows(
        [
            {
                "record_id": "R1",
                "person_uid": "PERS-1",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "contract_category": "C",
                "contract_expires_on": "2027-07-31",
                "registration_method": "转会",
                "contract_term_raw": "1年",
                "source_priority": 1,
            },
            {
                "record_id": "R2",
                "person_uid": "PERS-1",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "contract_category": "C",
                "contract_expires_on": "2027-07-31",
                "registration_method": "自行培养",
                "contract_term_raw": "2年",
                "source_priority": 2,
            },
        ]
    )
    assert winner["registration_method"] == "转会"
    assert len(conflicts) == 1
    assert disps == [("R2", "ISOLATED_CONFLICT")]


def test_b8_minor_age_exact_birthday_and_unknown_age_fail_closed() -> None:
    assert classify_person_age_status({"birth_date": "2008-12-31"}, observed_until="2026-11-28") == "MINOR"
    assert is_minor_person({"birth_date": "2008-12-31"}, observed_until="2026-11-28") is True
    assert classify_person_age_status({"birth_date": "2008-11-28"}, observed_until="2026-11-28") == "ADULT"
    assert is_minor_person({"birth_date": "2008-11-28"}, observed_until="2026-11-28") is False
    assert classify_person_age_status({}, observed_until="2026-11-28") == "UNKNOWN_AGE"
    assert is_minor_person({}, observed_until="2026-11-28") is True
    assert classify_person_age_status({"birth_date": "invalid-date"}, observed_until="2026-11-28") == "UNKNOWN_AGE"
    assert is_minor_person({"birth_date": "invalid-date"}, observed_until="2026-11-28") is True


def test_b2_r2_current_query_never_falls_back_to_future_effective_contract(tmp_path: Path) -> None:
    inst = tmp_path / "inst_b2_r2"
    uid = "PERS-a260b2r20001"
    batch = _make_batch(
        inst,
        "batch-b2-r2",
        [
            {
                "person_uid": uid,
                "canonical_name": "宋泽宇",
                "aliases": [],
                "status": "ACTIVE",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "role_tenures": [
                    {
                        "organization_id": GD_ORG,
                        "organization_name": "广东东阳光",
                        "season_start": SEASON_2526,
                        "season_end": SEASON_2526,
                        "role": "PLAYER",
                    }
                ],
            }
        ],
    )
    ev = _wev(batch, "Future effective contract")
    _wjsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-B2-FUTURE",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "宋泽宇",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "contract_category": "C",
                "contract_expires_on": "2028-07-31",
                "published_at": "2026-11-20T00:00:00Z",
                "effective_at": "2027-01-01T00:00:00Z",
                "source_url": SRC_PRIMARY,
                "raw_sha256": ev,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )
    _wmanifest(batch)
    out = tmp_path / "out_b2_r2"
    refresh_instance_shards(inst, out)
    dossier = _mcp_public(out, "get_person_dossier", {"person_uid": uid})
    assert dossier["summary"]["contract_summary"] is None


def test_b3_r2_unmapped_club_and_dangling_forward_output_ids_fail_closed() -> None:
    sha = hashlib.sha256(b"real-input").hexdigest()
    ledger = build_lineage_accounting_ledger(
        input_entries=[
            {
                "input_id": "IN-1",
                "domain": "registration_roster",
                "disposition": "PROJECTED_ACTIVE",
                "output_ids": ["MISSING"],
                "source_sha256": sha,
            }
        ],
        output_entries=[],
    ).to_dict()
    assert ledger["summary"]["unaccounted_inputs"] == 1

    persons: list[dict] = []
    orgs = [{"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "aliases": []}]
    _, _, lin_inputs = ingest_ten_year_domestic_corpus(
        [
            {
                "record_key": "2018-2019|unmapped_club|01|未知队球员",
                "season": "2018-2019",
                "club_id": "unmapped_club",
                "club_official": "未知俱乐部",
                "player": "未知队球员",
            }
        ],
        None,
        persons,
        orgs,
        source_sha256=sha,
    )
    ledger2 = build_lineage_accounting_ledger(lin_inputs, []).to_dict()
    assert ledger2["summary"]["unaccounted_inputs"] >= 1


def test_b5_r2_audit_drawer_and_html_entity_bypass_blocked() -> None:
    with pytest.raises(ValueError):
        validate_public_html_visible_text(
            '<details class="audit-drawer"><summary>状态 UNKNOWN</summary></details>',
            label="audit.html",
        )
    with pytest.raises(ValueError):
        validate_public_html_visible_text(
            "<article><p>org&#45;cba&#45;secret</p></article>",
            label="entity.html",
        )


def test_b7_r2_high_priority_coarse_row_never_masks_a1_vs_b_conflict() -> None:
    winner, conflicts, disps = resolve_atomic_contract_rows(
        [
            {
                "record_id": "R-COARSE",
                "person_uid": "PERS-1",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "source_priority": 1,
            },
            {
                "record_id": "R-A1",
                "person_uid": "PERS-1",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "contract_category": "A1",
                "contract_expires_on": "2027-07-31",
                "source_priority": 2,
            },
            {
                "record_id": "R-B",
                "person_uid": "PERS-1",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "contract_category": "B",
                "contract_expires_on": "2028-07-31",
                "source_priority": 3,
            },
        ]
    )
    assert winner["contract_category"] == "A1"
    assert winner["contract_expires_on"] == "2027-07-31"
    assert len(conflicts) == 1
    assert dict(disps)["R-B"] == "ISOLATED_CONFLICT"
    assert dict(disps)["R-COARSE"] == "ABSORBED_SAME_EVENT"


def test_b8_r2_malformed_birth_date_suffix_blocks_public_social_export(tmp_path: Path) -> None:
    assert classify_person_age_status({"birth_date": "1990-01-01INVALID"}, observed_until="2026-11-28") == "UNKNOWN_AGE"
    assert is_minor_person({"birth_date": "1990-01-01INVALID"}, observed_until="2026-11-28") is True

    inst = tmp_path / "inst_b8_r2"
    uid = "PERS-a260b8r20001"
    batch = _make_batch(
        inst,
        "batch-b8-r2",
        [
            {
                "person_uid": uid,
                "canonical_name": "许嘉明",
                "aliases": [],
                "status": "ACTIVE",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "birth_date": "1990-01-01INVALID",
                "role_tenures": [
                    {
                        "organization_id": GD_ORG,
                        "organization_name": "广东东阳光",
                        "season_start": SEASON_2627,
                        "season_end": SEASON_2627,
                        "role": "PLAYER",
                    }
                ],
            }
        ],
    )
    _wjsonl(
        batch / "social_posts.jsonl",
        [
            {
                "schema": "cba-kb.social-post.v1",
                "post_id": "POST-B8-R2",
                "organization_id": GD_ORG,
                "person_uid": uid,
                "platform": "WEIBO",
                "clean_post_url": "https://weibo.com/synthetic/b8r2",
                "epistemic_source_kind": "SELF_STATEMENT",
                "topic_category": "TRAINING_MATCH",
                "summary_or_quote": "SYNTHETIC_AGE_GUARD_PROBE",
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )
    _wmanifest(batch)
    out = tmp_path / "out_b8_r2"
    refresh_instance_shards(inst, out)
    dossier = _mcp_public(out, "get_person_dossier", {"person_uid": uid, "sections": ["social"]})
    # v2.7.2 (REQ-272 E1): compliant public_safe social posts for registered PERS-* are governed by rights/visibility, not age blocking
    assert "SYNTHETIC_AGE_GUARD_PROBE" in json.dumps(dossier, ensure_ascii=False)


def test_b2_r3_valid_to_expired_registration_never_reactivates(tmp_path: Path) -> None:
    inst = tmp_path / "inst_b2_r3"
    uid = "PERS-a260b2r30001"
    batch = _make_batch(
        inst,
        "batch-b2-r3",
        [
            {
                "person_uid": uid,
                "canonical_name": "韩子轩",
                "aliases": [],
                "status": "ACTIVE",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "role_tenures": [
                    {
                        "organization_id": GD_ORG,
                        "organization_name": "广东东阳光",
                        "season_start": SEASON_2526,
                        "season_end": SEASON_2526,
                        "role": "PLAYER",
                    }
                ],
            }
        ],
    )
    ev = _wev(batch, "Registration with valid_to expiry")
    _wjsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_id": "REG-B2-VALID-TO",
                "person_uid": uid,
                "organization_id": GD_ORG,
                "canonical_name": "韩子轩",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "contract_category": "C",
                "contract_expires_on": "2027-07-31",
                "published_at": "2026-09-01T00:00:00Z",
                "effective_at": "2026-09-01T00:00:00Z",
                "valid_to": "2026-10-01T00:00:00Z",
                "source_url": SRC_PRIMARY,
                "raw_sha256": ev,
                "visibility": "public_safe",
                "rights": PUBLIC_RIGHTS,
            }
        ],
    )
    _wmanifest(batch)
    out = tmp_path / "out_b2_r3"
    refresh_instance_shards(inst, out)

    # Current query (observed_until=2026-11-28 >= valid_to=2026-10-01) must NOT reactivate expired contract
    cur_dossier = _mcp_public(out, "get_person_dossier", {"person_uid": uid})
    assert cur_dossier["summary"]["contract_summary"] is None

    # Explicit as_of=2026-11-28 roster must also exclude expired player
    r_after = _mcp_public(out, "get_club_roster", {"club": GD_ORG, "season": SEASON_2627, "as_of": "2026-11-28T00:00:00Z"})
    assert [x for x in r_after["active_roster"]["domestic"] if x.get("person_uid") == uid] == []

    # Explicit as_of=2026-09-15 (within valid interval) MUST still include player
    r_during = _mcp_public(out, "get_club_roster", {"club": GD_ORG, "season": SEASON_2627, "as_of": "2026-09-15T00:00:00Z"})
    assert len([x for x in r_during["active_roster"]["domestic"] if x.get("person_uid") == uid]) == 1


def test_b7_r3_coarse_row_with_registration_stage_never_overrides_full_contract() -> None:
    winner, conflicts, disps = resolve_atomic_contract_rows(
        [
            {
                "record_id": "R-STAGE-ONLY",
                "person_uid": "PERS-1",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "registration_stage": "常规注册",
                "source_priority": 1,
            },
            {
                "record_id": "R-A1",
                "person_uid": "PERS-1",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "registration_stage": "常规注册",
                "contract_category": "A1",
                "contract_expires_on": "2027-07-31",
                "source_priority": 2,
            },
            {
                "record_id": "R-B",
                "person_uid": "PERS-1",
                "organization_id": GD_ORG,
                "season": SEASON_2627,
                "registration_stage": "常规注册",
                "contract_category": "B",
                "contract_expires_on": "2028-07-31",
                "source_priority": 3,
            },
        ]
    )
    assert winner["contract_category"] == "A1"
    assert winner["contract_expires_on"] == "2027-07-31"
    assert len(conflicts) == 1
    assert dict(disps)["R-B"] == "ISOLATED_CONFLICT"
    assert dict(disps)["R-STAGE-ONLY"] == "ABSORBED_SAME_EVENT"


def test_b3_r3_multi_csv_preserves_distinct_per_file_sha256() -> None:
    sha_1 = hashlib.sha256(b"csv-part-1").hexdigest()
    sha_2 = hashlib.sha256(b"csv-part-2").hexdigest()
    persons: list[dict] = []
    orgs = [{"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "aliases": []}]
    _, _, lin_inputs = ingest_ten_year_domestic_corpus(
        [
            {
                "record_key": "2018-2019|guangdong_hongyuan|01|分表甲",
                "season": "2018-2019",
                "club_id": "guangdong_hongyuan",
                "club_official": "广东宏远",
                "player": "分表甲",
                "_source_sha256": sha_1,
            },
            {
                "record_key": "2019-2020|guangdong_hongyuan|02|分表乙",
                "season": "2019-2020",
                "club_id": "guangdong_hongyuan",
                "club_official": "广东宏远",
                "player": "分表乙",
                "_source_sha256": sha_2,
            },
        ],
        None,
        persons,
        orgs,
        source_sha256=sha_2,
    )
    by_id = {e["input_id"]: e["source_sha256"] for e in lin_inputs}
    assert by_id["2018-2019|guangdong_hongyuan|01|分表甲"] == sha_1
    assert by_id["2019-2020|guangdong_hongyuan|02|分表乙"] == sha_2


# ---------------------------------------------------------------------------
# v2.6.0-1 Real-Corpus Hotfix Regression & Performance Tests (Strictly Synthetic)
# ---------------------------------------------------------------------------


def test_v2601_identity_registry_cba_official_suffix_bridge_and_reject_undecided() -> None:
    """CBA_OFFICIAL_<digits> without explicit cba_player_id bridges to PERS-*; UNDECIDED_* is rejected."""
    from cba_kb.canonical_projection import deterministic_official_pers_uid

    sha = hashlib.sha256(b"v2601-id-reg").hexdigest()
    id_reg = {
        "players": [
            {"player_uid": "CBA_OFFICIAL_900123", "canonical_name": "合成老将甲", "status": "active"},
            {"player_uid": "UNDECIDED_0001", "canonical_name": "合成未决乙", "status": "undecided"},
        ],
        "record_links": [
            {"record_key": "2018-2019|guangdong_hongyuan|01|合成老将甲", "player_uid": "CBA_OFFICIAL_900123", "link_status": "same"},
            {"record_key": "2018-2019|guangdong_hongyuan|02|合成未决乙", "player_uid": "UNDECIDED_0001", "link_status": "same"},
        ],
    }
    persons: list[dict] = []
    orgs = [{"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "aliases": []}]
    verified, undecided_by_org, _ = ingest_ten_year_domestic_corpus(
        [
            {
                "record_key": "2018-2019|guangdong_hongyuan|01|合成老将甲",
                "season": "2018-2019",
                "club_id": "guangdong_hongyuan",
                "club_official": "广东宏远",
                "player": "合成老将甲",
            },
            {
                "record_key": "2018-2019|guangdong_hongyuan|02|合成未决乙",
                "season": "2018-2019",
                "club_id": "guangdong_hongyuan",
                "club_official": "广东宏远",
                "player": "合成未决乙",
            },
        ],
        id_reg,
        persons,
        orgs,
        source_sha256=sha,
    )
    assert len(verified) == 1
    assert verified[0]["person_uid"] == deterministic_official_pers_uid("900123")
    assert len(persons) == 1
    assert len(undecided_by_org.get(GD_ORG, [])) == 1
    assert undecided_by_org[GD_ORG][0]["player"] == "合成未决乙"


def test_v2601_overseas_profile_links_youth_placeholders_and_unknown_span_projection(tmp_path: Path) -> None:
    """Real-corpus overseas profile links, UNKNOWN season spans, youth placeholders, Bayi pavilion & redacted source_url."""
    from cba_kb.canonical_projection import deterministic_official_pers_uid

    inst = tmp_path / "inst"
    inst.mkdir()
    uid = deterministic_official_pers_uid("880001")
    sha64 = hashlib.sha256(b"synth-evidence").hexdigest()

    # Active clubs/ subdirectory exists (mirrors production) -> Bayi must still be provisioned & discovered
    (inst / "clubs" / GD_ORG).mkdir(parents=True)
    (inst / "clubs" / GD_ORG / "club_pack.json").write_text(
        json.dumps({"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (inst / "organization_profiles.json").write_text(
        json.dumps(
            {
                "schema": "cba-kb.organization-profiles.v1",
                "organizations": [
                    {"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "aliases": ["广东队"]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (inst / "person_registry.json").write_text(
        json.dumps(
            {
                "schema": "cba-kb.person-registry.v1",
                "persons": [
                    {
                        "person_uid": uid,
                        "canonical_name": "合成旅外球员",
                        "roles": ["PLAYER"],
                        "provider_player_ids": ["880001"],
                        "record_links": [{"record_key": "cba_player_id:880001", "link_status": "same"}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # 10-year CSV with Bayi row + pre-redacted source_url + PascalCase college name
    csv_lines = [
        "record_key,season,club_id,club_official,player,former_club,source_url",
        f"2018-2019|bayi|01|合成八一队员,2018-2019,bayi,八一富邦,合成八一队员,CaliforniaStateUniversity,<redacted-drive-url>",
        f"2026-2027|guangdong_hongyuan|02|合成旅外球员,2026-2027,guangdong_hongyuan,广东宏远,合成旅外球员,CaliforniaStateUniversity,<redacted-drive-url>",
    ]
    (inst / "CBA_国内球员注册权威总表_2017-2027_CURRENT.csv").write_text("\n".join(csv_lines) + "\n", encoding="utf-8")

    # Foreign CSV carrying raw_sha256 & doc_id (must be stripped in public_safe)
    for_lines = [
        "club,player_en,player_zh,nationality,position,jersey_number,published_at,doc_id,raw_sha256",
        f"广东宏远,Synth Foreign,合成外援,USA,G,7,2026-03-01,doc_abcdef0123456789,{sha64}",
    ]
    (inst / "CBA_外籍球员注册官方快照_CURRENT.csv").write_text("\n".join(for_lines) + "\n", encoding="utf-8")

    # Real overseas tenure with half-open UNKNOWN span + external profile-link file
    (inst / "person_overseas_tenures.jsonl").write_text(
        json.dumps(
            {
                "schema": "cba-kb.person-overseas-tenure.v1",
                "person_uid": uid,
                "tenure_type": "PRO_CLUB",
                "season_span": "2019-UNKNOWN",
                "league_name": "OVERSEAS",
                "organization_name": "Synth Overseas Club",
                "rights_tier": "D01_FACTUAL_INDEX_ONLY",
                "evidence_refs": [
                    {
                        "source_title": "Synthetic Official Profile",
                        "source_url": "https://example.invalid/profile/synth",
                        "raw_sha256": sha64,
                        "captured_at": "2026-04-01T00:00:00Z",
                    }
                ],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (inst / "overseas_tenures.jsonl").write_text(
        json.dumps(
            {
                "person_uid": uid,
                "canonical_name": "合成旅外球员",
                "provider": "synthetic_ref",
                "profile_url": "https://example.invalid/ext/1",
                "license_tier": "L-LINK",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    # Youth national tenure with 1 legacy invalid placeholder row (must be isolated as RESTRICTED)
    (inst / "youth_national_tenures.jsonl").write_text(
        json.dumps(
            {
                "schema": "cba-kb.youth-national-tenure.v1",
                "person_uid": uid,
                "stage": "U19",
                "tournament_name": "待定",
                "season_or_year": "2020",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    out = tmp_path / "out"
    res = refresh_instance_shards(inst, out, build_single_bundle=False, reject_synthetic_stubs=False)
    assert res["audit_passed"] is True
    assert (out / "public_site" / "clubs" / "org-cba-bayi.html").is_file()
    assert (out / "public_site" / "clubs" / "org-cba-guangdong.html").is_file()

    # Verify half-open UNKNOWN span projected to 2019-待核实 with 0 raw UNKNOWN leak
    p_html = (out / "public_site" / "persons" / f"{uid.lower()}.html").read_text(encoding="utf-8")
    assert "2019-待核实" in p_html
    validate_public_html_visible_text(p_html, label=f"{uid.lower()}.html")

    # Verify lineage accounting ledger accounts for all inputs with 0 unaccounted / 0 orphans
    ledger = json.loads((out / "lineage_accounting_ledger.json").read_text(encoding="utf-8"))
    assert ledger["summary"]["unaccounted_inputs"] == 0
    assert ledger["summary"]["orphan_outputs"] == 0
    assert ledger["summary"]["disposition_counts"]["ABSORBED_SAME_EVENT"] >= 1
    assert ledger["summary"]["disposition_counts"]["RESTRICTED"] >= 1


def test_v2601_public_safe_pascal_case_vs_drive_token() -> None:
    """PascalCase English proper nouns pass public-safe check while alternating Drive-like tokens still fail closed."""
    from cba_kb.kc_visibility import verify_public_safe_card_text

    verify_public_safe_card_text("# 俱乐部\n\n- 培养单位：CaliforniaStateUniversity\n")
    with pytest.raises(ValueError, match="PUBLIC_SAFE_REDACTION_VIOLATION:raw_drive_id"):
        verify_public_safe_card_text("# 俱乐部\n\n- Ref: AbCdEfGhIjKlMnOpQrStUvWxYzA\n")


def test_v2601_synthetic_3500_row_scale_build_under_5s(tmp_path: Path) -> None:
    """3,500-row synthetic 10-year corpus ingestion + person/club projection must finish in < 5s."""
    import time

    sha = hashlib.sha256(b"synth-3500").hexdigest()
    orgs = [
        {"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "aliases": ["广东队"]},
        {"organization_id": "ORG-CBA-SHENZHEN", "canonical_name": "深圳新世纪", "short_name": "深圳", "aliases": ["深圳队"]},
    ]
    players = [
        {"player_uid": f"CBA_OFFICIAL_{700000 + i}", "canonical_name": f"合成球员{i:03d}", "status": "active"}
        for i in range(350)
    ]
    rows: list[dict] = []
    links: list[dict] = []
    seasons = [f"{y}-{y + 1}" for y in range(2017, 2027)]
    for s_idx, season in enumerate(seasons):
        for i in range(350):
            club_id = "guangdong_hongyuan" if i % 2 == 0 else "shenzhen_xinshiji"
            club_zh = "广东宏远" if i % 2 == 0 else "深圳新世纪"
            rk = f"{season}|{club_id}|{i:03d}|合成球员{i:03d}"
            rows.append(
                {
                    "record_key": rk,
                    "season": season,
                    "club_id": club_id,
                    "club_official": club_zh,
                    "player": f"合成球员{i:03d}",
                }
            )
            if s_idx >= 7:
                links.append({"record_key": rk, "player_uid": f"CBA_OFFICIAL_{700000 + i}", "link_status": "same"})

    persons: list[dict] = []
    t0 = time.monotonic()
    verified, undecided, lin_inputs = ingest_ten_year_domestic_corpus(
        rows, {"players": players, "record_links": links}, persons, orgs, source_sha256=sha
    )
    elapsed = time.monotonic() - t0
    assert len(rows) == 3500
    assert len(verified) == 1050
    assert sum(len(v) for v in undecided.values()) == 2450
    assert len(lin_inputs) == 3500
    assert elapsed < 5.0, f"3500-row corpus ingestion took {elapsed:.2f}s (budget < 5.0s)"
