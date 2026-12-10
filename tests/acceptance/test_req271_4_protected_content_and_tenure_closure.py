"""REQ-271-4 (v2.7.1.post4) Stage A frozen acceptance tests.

100% cleanroom synthetic fixtures in tmp_path. Zero host paths, real IPs, or network calls.
Falsifies baseline v2.7.1.post3 (21b460ab65a5af0de719ec31cf543f92dd121af6) across M1-M4:
- M1: Protected club registration key migration (record_key -> person_uid) in audit_content
      merges (both direct signed bridge and Tier 2 transfer-chain propagation), fail-closed
      HTML/path verification preserved, and revocation rollback to record_key without deadlock.
- M2: apply_ten_year_veteran_bridges syncs player_uid, identity_track, anchoring_tier on bind
      and resets them on revocation, so winning_contracts_by_uid includes bridged rows.
- M3: PERS-HIST-* last_registered_season and last_registered_club recomputed after Tier 2
      _anchor_ten_year_registrations and persisted to staging/person_registry.json.
- M4: wire_ten_year_veteran_bridges reads and writes both coach_role_facets.json (dict & list)
      and coach_role_facets.jsonl.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.refresh_publish import INVENTORY, audit_content, registration_record_id
from cba_kb.refresh_stages.veteran_bridges import (
    apply_ten_year_veteran_bridges,
    wire_ten_year_veteran_bridges,
)

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
SC_ORG = "ORG-CBA-SICHUAN"
SD_ORG = "ORG-CBA-SHANDONG"
SOURCE_URL_BASE = "https://records.req2714.test/official"


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _write_evidence(root: Path, text: str) -> str:
    blob = text.encode("utf-8")
    digest = hashlib.sha256(blob).hexdigest()
    ev = root / "evidence" / f"{digest}.txt"
    ev.parent.mkdir(parents=True, exist_ok=True)
    ev.write_bytes(blob)
    return digest


def _write_manifest(batch: Path, *, contract_version: str = "0.2.0") -> None:
    files_sha = {
        p.relative_to(batch).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(batch.rglob("*"))
        if p.is_file() and p.name != "manifest.json"
    }
    _write_json(
        batch / "manifest.json",
        {
            "contract_version": contract_version,
            "batch_id": batch.name,
            "files_sha256": files_sha,
        },
    )


def _domain_coverage_payload(ts: str) -> Dict[str, Any]:
    sources = {
        k: {
            "status": "SUCCEEDED",
            "stale": False,
            "last_attempt_at": ts,
            "last_success_at": ts,
        }
        for k in ("domestic", "coaches", "notices", "national_games", "fiba_reports")
    }
    return {
        "schema": "cba-kb.domain-coverage.v1",
        "freshness": {
            "last_attempt_at": ts,
            "last_success_at": ts,
            "stale": False,
            "sources": sources,
        },
    }


def _default_orgs() -> List[Dict[str, Any]]:
    return [
        {"organization_id": SZ_ORG, "canonical_name": "深圳新世纪", "short_name": "深圳", "aliases": ["深圳马可波罗"]},
        {"organization_id": GD_ORG, "canonical_name": "广东宏远", "short_name": "广东", "aliases": ["广东东阳光"]},
        {"organization_id": SC_ORG, "canonical_name": "四川金强", "short_name": "四川", "aliases": ["四川蓝鲸"]},
        {"organization_id": SD_ORG, "canonical_name": "山东高速", "short_name": "山东", "aliases": ["山东男篮"]},
    ]


def _setup_cleanroom_batch(
    batch: Path,
    *,
    master_rows: List[Dict[str, Any]],
    persons: List[Dict[str, Any]] | None = None,
    staff_snapshots: List[Dict[str, Any]] | None = None,
    resolver_decisions: List[Dict[str, Any]] | None = None,
    unmerge_rows: List[Dict[str, Any]] | None = None,
    coach_facets_doc: Any = None,
) -> str:
    ts = "2026-12-10T08:00:00Z"
    ev_sha = _write_evidence(batch, "REQ-271-4 cleanroom official registration archive.")
    _write_json(batch / "organization_profiles.json", {"organizations": _default_orgs()})
    _write_json(batch / "person_registry.json", {"schema": "cba-kb.person-registry.v1", "persons": persons or []})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload(ts))
    _write_json(
        batch / "operational_checkpoint.json",
        {
            "schema": "cba-kb.operational-checkpoint.v1",
            "release_id": "v2.7.1-req2714-test",
            "observed_until": "2026-12-10",
            "freshness": {"as_of": "2026-12-10", "stale": False},
        },
    )
    _write_jsonl(batch / "registration_roster.jsonl", [])
    _write_jsonl(batch / "season_stats.jsonl", [])
    _write_jsonl(batch / "game_logs.jsonl", [])
    _write_jsonl(batch / "official_events.jsonl", [])
    _write_jsonl(batch / "story_records.jsonl", [])
    _write_jsonl(batch / "master_rows.jsonl", master_rows)
    if staff_snapshots is not None:
        _write_jsonl(batch / "staff_snapshots.jsonl", staff_snapshots)
    if resolver_decisions is not None:
        for row in resolver_decisions:
            row.setdefault("evidence_sha256", ev_sha)
        _write_jsonl(batch / "resolver_decisions.jsonl", resolver_decisions)
    if unmerge_rows is not None:
        _write_jsonl(batch / "identity_unmerge_ledger.jsonl", unmerge_rows)
    if coach_facets_doc is not None:
        _write_json(batch / "coach_role_facets.json", coach_facets_doc)
    _write_manifest(batch)
    return ev_sha


def _make_master_row(
    *,
    record_key: str,
    org_id: str,
    club_name: str,
    season: str,
    player_name: str,
    former_club_raw: str | None = None,
) -> Dict[str, Any]:
    return {
        "record_key": record_key,
        "organization_id": org_id,
        "club_official": club_name,
        "organization_name": club_name,
        "season": season,
        "person_uid": None,
        "player_uid": None,
        "player": player_name,
        "player_name": player_name,
        "registration_type": "DOMESTIC",
        "former_club_raw": former_club_raw,
        "status_code": "REGISTERED",
        "registration_status": "REGISTERED",
        "display_status": "注册完成",
        "identity_track": "UNDECIDED",
        "source_url": f"{SOURCE_URL_BASE}/roster/{season}/{org_id}",
        "source_priority": 100,
    }


def test_m1_cross_gen_anchoring_and_tier2_propagation_no_protected_content_gap(tmp_path: Path) -> None:
    """M1 + M2: Protected-club UNDECIDED rows anchored directly or via Tier 2 must not trigger PROTECTED_CONTENT_GAP."""
    inst1 = tmp_path / "inst1"
    batch1 = inst1 / "snapshots" / "batch-001"
    master1 = [
        _make_master_row(
            record_key="rk-sz-mengduo-1718",
            org_id=SZ_ORG,
            club_name="深圳新世纪",
            season="2017-2018",
            player_name="孟铎",
        ),
        _make_master_row(
            record_key="rk-gd-mengduo-1819",
            org_id=GD_ORG,
            club_name="广东宏远",
            season="2018-2019",
            player_name="孟铎",
            former_club_raw="深圳新世纪",
        ),
    ]
    _setup_cleanroom_batch(batch1, master_rows=master1)
    (inst1 / "current").symlink_to("snapshots/batch-001")

    out1 = tmp_path / "out_v1"
    refresh_instance_shards(inst1, out1, reject_synthetic_stubs=False, build_single_bundle=False)

    # Verify gen 1 inventory has protected registration entries keyed by record_key
    inv1 = json.loads((out1 / INVENTORY).read_text(encoding="utf-8"))
    sz_old_id = registration_record_id(SZ_ORG, "2017-2018", "DOMESTIC", "rk-sz-mengduo-1718")
    gd_old_id = registration_record_id(GD_ORG, "2018-2019", "DOMESTIC", "rk-gd-mengduo-1819")
    assert any(v.get("record_id") == sz_old_id and v.get("protected") for v in inv1.values())
    assert any(v.get("record_id") == gd_old_id and v.get("protected") for v in inv1.values())

    # Gen 2: sign resolver_decision for 2017-2018 Shenzhen -> Tier 2 propagates to 2018-2019 Guangdong
    inst2 = tmp_path / "inst2"
    batch2 = inst2 / "snapshots" / "batch-002"
    _setup_cleanroom_batch(
        batch2,
        master_rows=master1,
        resolver_decisions=[
            {
                "decision_id": "DEC-SZ-MENGDUO-1718",
                "record_key": "rk-sz-mengduo-1718",
                "target_uid": "PERS-HIST-MENGDUO-001",
                "bridge_scope": "HISTORICAL_VETERAN_CROSS_CLUB_OR_COACH",
                "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
                "organization_id": SZ_ORG,
                "season": "2017-2018",
                "player_name": "孟铎",
                "signed_by": "skycheng",
                "signed_at": "2026-12-10T09:00:00Z",
            }
        ],
    )
    (inst2 / "current").symlink_to("snapshots/batch-002")

    out2 = tmp_path / "out_v2"
    refresh_instance_shards(
        inst2,
        out2,
        previous_output_dir=out1,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )

    diff = json.loads((out2 / "content_diff.json").read_text(encoding="utf-8"))
    anchored_reasons = {
        (tuple(r.get("source_keys") or ()), r.get("reason"))
        for r in diff.get("records", [])
        if r.get("disposition") == "ANCHORED"
    }
    assert ((sz_old_id,), "TEN_YEAR_IDENTITY_ANCHORED") in anchored_reasons
    assert ((gd_old_id,), "TEN_YEAR_IDENTITY_ANCHORED") in anchored_reasons

    # M2 end-to-end: bridged row must appear in winning_contracts_by_uid
    ppv = json.loads((out2 / "published_projection_view.json").read_text(encoding="utf-8"))
    assert "PERS-HIST-MENGDUO-001" in (ppv.get("winning_contracts_by_uid") or {})


def test_m1_audit_content_still_fails_closed_when_html_missing_registration(tmp_path: Path) -> None:
    """M1 fail-closed: audit_content must STILL raise PROTECTED_CONTENT_GAP if HTML drops the row."""
    from cba_kb.refresh_publish import registration_anchoring_merges

    class _FakePage:
        def __init__(self, tokens: List[str]) -> None:
            self._tokens = tokens

        def contains(self, phrases: List[str], links: List[str]) -> bool:
            return all(p in self._tokens for p in phrases) and all(l in self._tokens for l in links)

    old_id = registration_record_id(SZ_ORG, "2017-2018", "DOMESTIC", "rk-sz-1")
    new_id = registration_record_id(SZ_ORG, "2017-2018", "DOMESTIC", "PERS-HIST-TEST-1")
    path = f"clubs/{SZ_ORG.lower()}/index.html"

    prev_dir = tmp_path / "prev"
    prev_dir.mkdir(parents=True)
    _write_json(
        prev_dir / INVENTORY,
        {
            f"registration:{old_id}:{path}": {
                "path": path,
                "phrases": ["2017-2018", "孟铎"],
                "links": [],
                "domain": "registration",
                "record_id": old_id,
                "orgs": [SZ_ORG],
                "protected": True,
            }
        },
    )

    club_entries = [
        {
            "org_slug": SZ_ORG.lower(),
            "club_card": {
                "organization_id": SZ_ORG,
                "roster_by_season": {
                    "2017-2018": {
                        "domestic": [
                            {
                                "record_key": "rk-sz-1",
                                "person_uid": "PERS-HIST-TEST-1",
                                "player_name": "孟铎",
                            }
                        ]
                    }
                },
            },
        }
    ]
    merges = registration_anchoring_merges(club_entries)
    assert any(m["source_keys"] == [old_id] and m["target_key"] == new_id for m in merges)

    inventory = {
        f"registration:{new_id}:{path}": {
            "path": path,
            "phrases": ["2017-2018", "孟铎"],
            "links": [],
            "domain": "registration",
            "record_id": new_id,
            "orgs": [SZ_ORG],
            "protected": True,
        }
    }

    # Passes when HTML page actually contains [season, name]
    rows = audit_content(prev_dir, inventory, {path: _FakePage(["2017-2018", "孟铎"])}, merges, [])
    assert rows

    # Fails closed when HTML page drops the registration text
    with pytest.raises(ValueError, match="PROTECTED_CONTENT_GAP"):
        audit_content(prev_dir, inventory, {path: _FakePage(["2017-2018"])}, merges, [])


def test_m1_revocation_rollback_to_record_key_no_deadlock(tmp_path: Path) -> None:
    """M1 revocation closure: revoking a previously anchored protected-club bridge must not deadlock."""
    row = _make_master_row(
        record_key="rk-sz-zhang-1718",
        org_id=SZ_ORG,
        club_name="深圳新世纪",
        season="2017-2018",
        player_name="张明",
    )
    dec = {
        "decision_id": "DEC-SZ-ZHANG-1718",
        "record_key": "rk-sz-zhang-1718",
        "target_uid": "PERS-HIST-ZHANGMING-001",
        "bridge_scope": "HISTORICAL_SHENZHEN_SINGLE_CLUB",
        "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
        "organization_id": SZ_ORG,
        "season": "2017-2018",
        "player_name": "张明",
        "signed_by": "skycheng",
        "signed_at": "2026-12-10T09:00:00Z",
    }

    inst1 = tmp_path / "inst1"
    batch1 = inst1 / "snapshots" / "batch-001"
    _setup_cleanroom_batch(batch1, master_rows=[row], resolver_decisions=[dec])
    (inst1 / "current").symlink_to("snapshots/batch-001")
    out1 = tmp_path / "out_v1"
    refresh_instance_shards(inst1, out1, reject_synthetic_stubs=False, build_single_bundle=False)

    # Gen 2: revoke DEC-SZ-ZHANG-1718 via identity_unmerge_ledger.jsonl
    inst2 = tmp_path / "inst2"
    batch2 = inst2 / "snapshots" / "batch-002"
    _setup_cleanroom_batch(
        batch2,
        master_rows=[row],
        resolver_decisions=[dec],
        unmerge_rows=[
            {
                "decision_id": "DEC-SZ-ZHANG-1718",
                "record_key": "rk-sz-zhang-1718",
                "target_uid": "PERS-HIST-ZHANGMING-001",
                "organization_id": SZ_ORG,
                "status": "REVOKED",
                "operated_by": "skycheng",
                "operated_at": "2026-12-10T10:00:00Z",
            }
        ],
    )
    (inst2 / "current").symlink_to("snapshots/batch-002")
    out2 = tmp_path / "out_v2"
    refresh_instance_shards(
        inst2,
        out2,
        previous_output_dir=out1,
        reject_synthetic_stubs=False,
        build_single_bundle=False,
    )

    staged_rows = [
        json.loads(line)
        for line in (out2 / "staging" / "master_rows.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(staged_rows) == 1
    assert staged_rows[0]["person_uid"] is None
    assert staged_rows[0]["player_uid"] is None
    assert staged_rows[0]["identity_track"] == "UNDECIDED"


def test_m2_veteran_bridges_syncs_player_uid_and_identity_track_and_revocation_reset() -> None:
    """M2: apply_ten_year_veteran_bridges must sync player_uid, identity_track, anchoring_tier on bind and reset on revocation."""
    sha = "a" * 64
    rows = [
        {
            "record_key": "rk-bind",
            "organization_id": SZ_ORG,
            "season": "2018-2019",
            "player_name": "沈梓捷",
            "person_uid": None,
            "player_uid": None,
            "identity_track": "UNDECIDED",
        },
        {
            "record_key": "rk-revoke",
            "organization_id": SZ_ORG,
            "season": "2018-2019",
            "player_name": "李文豪",
            "person_uid": "PERS-HIST-OLD",
            "player_uid": "PERS-HIST-OLD",
            "identity_track": "VERIFIED_PERS",
            "anchoring_tier": "SIGNED_RESOLVER_DECISION",
        },
    ]
    decisions = [
        {
            "decision_id": "DEC-BIND-1",
            "record_key": "rk-bind",
            "target_uid": "PERS-HIST-SHEN-1",
            "bridge_scope": "HISTORICAL_SHENZHEN_SINGLE_CLUB",
            "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
            "evidence_sha256": sha,
            "signed_by": "skycheng",
            "signed_at": "2026-12-10T09:00:00Z",
        },
        {
            "decision_id": "DEC-REV-1",
            "record_key": "rk-revoke",
            "target_uid": "PERS-HIST-OLD",
            "bridge_scope": "HISTORICAL_SHENZHEN_SINGLE_CLUB",
            "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
            "evidence_sha256": sha,
            "signed_by": "skycheng",
            "signed_at": "2026-12-10T09:00:00Z",
        },
    ]
    unmerges = [
        {
            "decision_id": "DEC-REV-1",
            "record_key": "rk-revoke",
            "status": "REVOKED",
            "operated_by": "skycheng",
            "operated_at": "2026-12-10T10:00:00Z",
        }
    ]
    bound, revoked = apply_ten_year_veteran_bridges(
        rows,
        [],
        [],
        [],
        resolver_decisions=decisions,
        unmerge_rows=unmerges,
        verified_shas={sha},
    )
    assert bound == 1
    assert revoked == {"rk-revoke"}

    assert rows[0]["person_uid"] == "PERS-HIST-SHEN-1"
    assert rows[0]["player_uid"] == "PERS-HIST-SHEN-1"
    assert rows[0]["identity_track"] == "VERIFIED_PERS"
    assert rows[0]["anchoring_tier"] == "SIGNED_RESOLVER_DECISION"

    assert rows[1]["person_uid"] is None
    assert rows[1]["player_uid"] is None
    assert rows[1]["identity_track"] == "UNDECIDED"
    assert "anchoring_tier" not in rows[1]


def test_m3_pers_hist_last_registered_recomputed_after_tier2_anchoring(tmp_path: Path) -> None:
    """M3: PERS-HIST-* last_registered_season/club must reflect later club added by Tier 2 propagation."""
    inst = tmp_path / "inst"
    batch = inst / "snapshots" / "batch-001"
    master = [
        _make_master_row(
            record_key="rk-sz-luyiwen-1718",
            org_id=SZ_ORG,
            club_name="深圳新世纪",
            season="2017-2018",
            player_name="卢艺文",
        ),
        _make_master_row(
            record_key="rk-sc-luyiwen-1819",
            org_id=SC_ORG,
            club_name="四川金强",
            season="2018-2019",
            player_name="卢艺文",
            former_club_raw="深圳新世纪",
        ),
        _make_master_row(
            record_key="rk-sc-luyiwen-1920",
            org_id=SC_ORG,
            club_name="四川金强",
            season="2019-2020",
            player_name="卢艺文",
        ),
    ]
    _setup_cleanroom_batch(
        batch,
        master_rows=master,
        resolver_decisions=[
            {
                "decision_id": "DEC-SZ-LUYIWEN-1718",
                "record_key": "rk-sz-luyiwen-1718",
                "target_uid": "PERS-HIST-LUYIWEN-001",
                "bridge_scope": "HISTORICAL_VETERAN_CROSS_CLUB_OR_COACH",
                "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
                "organization_id": SZ_ORG,
                "season": "2017-2018",
                "player_name": "卢艺文",
                "signed_by": "skycheng",
                "signed_at": "2026-12-10T09:00:00Z",
            }
        ],
    )
    (inst / "current").symlink_to("snapshots/batch-001")

    out = tmp_path / "out"
    refresh_instance_shards(inst, out, reject_synthetic_stubs=False, build_single_bundle=False)

    reg = json.loads((out / "staging" / "person_registry.json").read_text(encoding="utf-8"))
    lu = next(p for p in reg["persons"] if p.get("person_uid") == "PERS-HIST-LUYIWEN-001")
    assert lu["last_registered_season"] == "2019-2020"
    assert lu["last_registered_club"] in ("四川", "四川金强")


@pytest.mark.parametrize("facets_mode", ["json_clubs", "json_list", "jsonl"])
def test_m4_wire_ten_year_veteran_bridges_supports_coach_role_facets_json_and_jsonl(
    tmp_path: Path, facets_mode: str
) -> None:
    """M4: wire_ten_year_veteran_bridges must read and backfill both coach_role_facets.json and .jsonl."""
    staging = tmp_path / "staging"
    staging.mkdir(parents=True)
    ev_sha = _write_evidence(tmp_path / "src", "Qiu Biao veteran bridge evidence.")
    source = SimpleNamespace(
        files={
            f"evidence/{ev_sha}.txt": (tmp_path / "src" / "evidence" / f"{ev_sha}.txt").read_bytes(),
        }
    )

    if facets_mode == "json_clubs":
        _write_json(
            staging / "coach_role_facets.json",
            {
                "clubs": {
                    SD_ORG: {
                        "staff": [
                            {
                                "organization_id": SD_ORG,
                                "season": "2025-2026",
                                "person_name": "邱彪",
                                "role": "HEAD_COACH",
                                "person_uid": None,
                            }
                        ]
                    }
                }
            },
        )
    elif facets_mode == "json_list":
        _write_json(
            staging / "coach_role_facets.json",
            [
                {
                    "organization_id": SD_ORG,
                    "season": "2025-2026",
                    "person_name": "邱彪",
                    "role": "HEAD_COACH",
                    "person_uid": None,
                }
            ],
        )
    else:
        _write_jsonl(
            staging / "coach_role_facets.jsonl",
            [
                {
                    "organization_id": SD_ORG,
                    "season": "2025-2026",
                    "person_name": "邱彪",
                    "role": "HEAD_COACH",
                    "person_uid": None,
                }
            ],
        )

    _write_jsonl(
        staging / "resolver_decisions.jsonl",
        [
            {
                "decision_id": "DEC-SZ-QIUBIAO-1",
                "record_key": "rk-sz-qiubiao-1718",
                "target_uid": "PERS-HIST-QIUBIAO-001",
                "bridge_scope": "HISTORICAL_VETERAN_CROSS_CLUB_OR_COACH",
                "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
                "organization_id": SZ_ORG,
                "season": "2017-2018",
                "player_name": "邱彪",
                "evidence_sha256": ev_sha,
                "signed_by": "skycheng",
                "signed_at": "2026-12-10T09:00:00Z",
            }
        ],
    )

    persons: List[Dict[str, Any]] = []
    master_rows = [
        _make_master_row(
            record_key="rk-sz-qiubiao-1718",
            org_id=SZ_ORG,
            club_name="深圳新世纪",
            season="2017-2018",
            player_name="邱彪",
        )
    ]
    bound, _ = wire_ten_year_veteran_bridges(
        staging=staging,
        source=source,
        history=(),
        master_rows=master_rows,
        persons=persons,
        staff_snapshots=[],
        reg_doc={"schema": "cba-kb.person-registry.v1"},
        unmerge_rows=[],
        blocked_ten_year_targets=set(),
        organizations=_default_orgs(),
    )
    assert bound == 1
    qiu = next(p for p in persons if p.get("person_uid") == "PERS-HIST-QIUBIAO-001")
    assert any(
        t.get("organization_id") == SD_ORG and str(t.get("role") or "").upper() == "HEAD_COACH"
        for t in qiu.get("role_tenures") or ()
    )

    if facets_mode == "json_clubs":
        updated = json.loads((staging / "coach_role_facets.json").read_text(encoding="utf-8"))
        assert updated["clubs"][SD_ORG]["staff"][0]["person_uid"] == "PERS-HIST-QIUBIAO-001"
    elif facets_mode == "json_list":
        updated = json.loads((staging / "coach_role_facets.json").read_text(encoding="utf-8"))
        assert updated[0]["person_uid"] == "PERS-HIST-QIUBIAO-001"
    else:
        rows = [
            json.loads(line)
            for line in (staging / "coach_role_facets.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert rows[0]["person_uid"] == "PERS-HIST-QIUBIAO-001"
