"""REQ-273-1 (v2.7.3.post1) Stage A frozen acceptance tests.

100% synthetic/desensitized fixtures. Zero writes to private instance, Oracle, or Google Drive.
Falsifies Release v2.7.3 (fbda00a038fc7c40ddc594c552e1ac40ab871a0c) across:
- T2731-01: Deferred coach-seat backfill for PERS-HIST-* active 2026-2027 coaches must sync
  current_club / current_organization_id so INV-03 & INV-07 stay 0 violations across
  person_registry, PPV, HTML, and MCP get_person_dossier / club_cards_by_org.
- T2731-02: Players with current_club=None whose 2026-2027 master_rows lack current-snapshot
  evidence (current_snapshot_evidence=False) must NOT be promoted into 2026-2027
  active_person_uids / get_club_roster active_roster (INV-03 & INV-07 == 0).
- T2731-03: CLI `refresh-snowball-cards` registers `--clean-duplicates` (while keeping
  `export-person-cards --clean-duplicates` backward-compatible).
- T2731-04: Module line-count ceilings (`site_and_lineage.py <= 1500`, `entity_and_roster.py <= 1200`).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"

SZ_ORG = "ORG-CBA-SHENZHEN"
SD_ORG = "ORG-CBA-SHANDONG"
GS_ORG = "ORG-CBA-GUANGSHA"

SEASON_1819 = "2018-2019"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

PUBLIC_AUTH = AuthContext("public", "test-req273-1", "test:public", True)


def _rpc_call(
    server: TieredKnowledgeMCPServer,
    tool_name: str,
    arguments: Dict[str, Any],
    *,
    auth: AuthContext = PUBLIC_AUTH,
) -> Dict[str, Any]:
    resp = server.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        auth_context=auth,
    )
    assert "error" not in resp, f"MCP tool {tool_name} failed: {resp.get('error')}"
    result = resp["result"]
    assert not result.get("isError"), f"MCP tool {tool_name} returned isError: {result}"
    content = result.get("content") or []
    assert content and isinstance(content[0], dict), f"Empty MCP content for {tool_name}"
    return json.loads(content[0]["text"])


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


def _all_21_orgs() -> List[Dict[str, Any]]:
    orgs: List[Dict[str, Any]] = []
    for spec in _CLUB_SPECS:
        orgs.append(
            {
                "organization_id": spec.organization_id,
                "canonical_name": spec.canonical_name,
                "short_name": spec.short_name,
                "aliases": list(
                    dict.fromkeys([spec.canonical_name, spec.short_name, *spec.short_names, *spec.predecessors])
                ),
                "status": spec.status,
                "seasons": [SEASON_1819] if spec.status == "HISTORICAL_DISSOLVED" else [SEASON_2526, SEASON_2627],
            }
        )
    return orgs


def _build_base_batch(tmp_path: Path, name: str) -> tuple[Path, Path, str]:
    batch = tmp_path / f"batch-{name}"
    seed_dir = tmp_path / f"seed-{name}"
    seed_dir.mkdir(parents=True, exist_ok=True)
    ts = "2026-12-12T00:00:00Z"

    ev_sha = _write_evidence(batch, "合成官方注册名册与教练席备案原文")
    hist_sha = _write_evidence(seed_dir, "合成十年历史注册底表原文")

    _write_json(batch / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload(ts))
    _write_jsonl(
        batch / "runs.jsonl",
        [{"run_id": f"run-{name}", "observed_until": ts, "status": "SUCCEEDED"}],
    )
    _write_jsonl(batch / "foreign_roster.jsonl", [])
    _write_jsonl(batch / "season_stats.jsonl", [])
    _write_jsonl(batch / "game_logs.jsonl", [])
    _write_jsonl(batch / "negative_receipts.jsonl", [])
    _write_jsonl(batch / "story_records.jsonl", [])
    _write_jsonl(batch / "social_accounts.jsonl", [])
    _write_jsonl(batch / "social_posts.jsonl", [])
    _write_json(batch / "social_profiles.json", {"profiles": []})
    _write_json(batch / "person_bio_profiles.json", {"profiles": []})
    _write_json(
        seed_dir / "seed_manifest.json",
        {
            "schema": "cba-kb.seed-manifest.v1",
            "attested_history_shas": [hist_sha],
        },
    )
    return batch, seed_dir, ev_sha


def test_req273_1_deferred_coach_backfill_syncs_current_club_and_inv03_symmetry(tmp_path: Path) -> None:
    """T2731-01: Deferred 2026-2027 HEAD_COACH backfill must populate current_club so INV-03 passes."""
    batch, seed_dir, ev_sha = _build_base_batch(tmp_path, "coach_sym")
    hist_sha = json.loads((seed_dir / "seed_manifest.json").read_text(encoding="utf-8"))["attested_history_shas"][0]
    coach_uid = "PERS-HIST-8f2a9c1e4b7d0312"

    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": "PERS-SYN-ACT01",
                    "canonical_name": "合成现役甲",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "status": "ACTIVE",
                    "current_club": "山东高速",
                    "current_organization_id": SD_ORG,
                    "primary_organization_id": SD_ORG,
                    "role_tenures": [
                        {
                            "organization_id": SD_ORG,
                            "organization_name": "山东高速",
                            "season": SEASON_2627,
                            "role": "PLAYER",
                            "status": "ACTIVE",
                        }
                    ],
                }
            ],
        },
    )
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_key": f"{SEASON_2627}|shandong_gaosu|合成现役甲",
                "person_uid": "PERS-SYN-ACT01",
                "canonical_name": "合成现役甲",
                "organization_id": SD_ORG,
                "club": "山东高速",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "ACTIVE",
                "registration_status": "注册完成",
                "contract_category": "C类",
                "raw_sha256": ev_sha,
                "current_snapshot_evidence": True,
            }
        ],
    )
    _write_jsonl(
        batch / "club_season_roster_ledger.jsonl",
        [
            {
                "organization_id": SD_ORG,
                "organization_name": "山东高速",
                "club": "山东高速",
                "season": SEASON_2627,
                "person_uid": "PERS-SYN-ACT01",
                "canonical_name": "合成现役甲",
                "role": "PLAYER",
                "status": "ACTIVE",
                "raw_sha256": ev_sha,
            }
        ],
    )
    _write_jsonl(
        batch / "team_staff_snapshots.jsonl",
        [
            {
                "organization_id": SD_ORG,
                "club": "山东高速",
                "season": SEASON_2627,
                "role": "HEAD_COACH",
                "role_code": "HEAD_COACH",
                "person_name": "合成邱教练",
                "person_uid": "",
                "status": "ACTIVE",
                "raw_sha256": ev_sha,
            }
        ],
    )
    _write_jsonl(
        batch / "master_rows.jsonl",
        [
            {
                "record_key": "MROW-SZ-2018-QIU",
                "season": SEASON_1819,
                "organization_id": SZ_ORG,
                "club": "深圳新世纪",
                "player_name": "合成邱教练",
                "canonical_name": "合成邱教练",
                "person_uid": None,
                "raw_sha256": hist_sha,
            },
            {
                "record_key": f"{SEASON_2627}|shandong_gaosu|合成邱教练",
                "season": SEASON_2627,
                "organization_id": SD_ORG,
                "club": "山东高速",
                "player_name": "合成邱教练",
                "canonical_name": "合成邱教练",
                "person_uid": coach_uid,
                "role": "HEAD_COACH",
                "status": "ACTIVE",
                "current_snapshot_evidence": True,
                "raw_sha256": ev_sha,
            },
        ],
    )
    _write_jsonl(
        seed_dir / "resolver_decisions.jsonl",
        [
            {
                "decision_id": "DEC-2731-QIU-01",
                "bridge_scope": "TEN_YEAR_MASTER_ROW",
                "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
                "class": "B1",
                "record_key": "MROW-SZ-2018-QIU",
                "player_name": "合成邱教练",
                "season": SEASON_1819,
                "organization_id": SZ_ORG,
                "target_uid": coach_uid,
                "evidence_sha256": hist_sha,
                "signed_by": "human_reviewer_a",
                "signed_at": "2026-12-12T00:00:00Z",
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_coach_sym"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    report = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert report["invariants"]["INV-03"]["violations"] == 0, report["invariants"]["INV-03"]
    assert report["invariants"]["INV-07"]["violations"] == 0, report["invariants"]["INV-07"]

    ppv = json.loads((out_dir / "published_projection_view.json").read_text(encoding="utf-8"))
    sd_active = set(ppv["club_cards_by_org"][SD_ORG]["active_person_uids"])
    assert coach_uid in sd_active

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    srv = TieredKnowledgeMCPServer(ds)
    dossier = _rpc_call(srv, "get_person_dossier", {"person_uid": coach_uid})
    p_info = dossier.get("person") if isinstance(dossier.get("person"), dict) else dossier
    assert p_info.get("current_club") in {"山东", "山东高速"}

    html_text = (out_dir / "public_site" / "persons" / f"{coach_uid.lower()}.html").read_text(encoding="utf-8")
    assert "山东" in html_text


def test_req273_1_historical_only_player_null_current_club_excluded_from_active_roster(tmp_path: Path) -> None:
    """T2731-02: current_club=None player without current_snapshot_evidence must not enter 2026-2027 active_uids."""
    batch, seed_dir, ev_sha = _build_base_batch(tmp_path, "hist_null_club")
    act_uid = "PERS-SYN-GS01"
    stale_uid = "PERS-SYN-OLD01"

    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": act_uid,
                    "canonical_name": "合成广厦现役",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "status": "ACTIVE",
                    "current_club": "浙江广厦",
                    "current_organization_id": GS_ORG,
                    "primary_organization_id": GS_ORG,
                    "role_tenures": [
                        {
                            "organization_id": GS_ORG,
                            "organization_name": "浙江广厦",
                            "season": SEASON_2627,
                            "role": "PLAYER",
                            "status": "ACTIVE",
                        }
                    ],
                },
                {
                    "person_uid": stale_uid,
                    "canonical_name": "合成旧合同甲",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "status": "ACTIVE",
                    "current_club": None,
                    "last_registered_club": "浙江广厦",
                    "last_registered_organization_id": GS_ORG,
                    "last_registered_season": SEASON_2526,
                    "role_tenures": [
                        {
                            "organization_id": GS_ORG,
                            "organization_name": "浙江广厦",
                            "season": SEASON_2526,
                            "role": "PLAYER",
                        }
                    ],
                },
            ],
        },
    )
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_key": f"{SEASON_2627}|zhejiang_guangsha|合成广厦现役",
                "person_uid": act_uid,
                "canonical_name": "合成广厦现役",
                "organization_id": GS_ORG,
                "club": "浙江广厦",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "ACTIVE",
                "registration_status": "注册完成",
                "contract_category": "C类",
                "raw_sha256": ev_sha,
                "current_snapshot_evidence": True,
            },
            {
                "record_key": f"{SEASON_2526}|zhejiang_guangsha|合成旧合同甲",
                "person_uid": stale_uid,
                "canonical_name": "合成旧合同甲",
                "organization_id": GS_ORG,
                "club": "浙江广厦",
                "season": SEASON_2526,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "ACTIVE",
                "registration_status": "注册完成",
                "contract_category": "B类",
                "raw_sha256": ev_sha,
                "current_snapshot_evidence": False,
            },
        ],
    )
    _write_jsonl(
        batch / "club_season_roster_ledger.jsonl",
        [
            {
                "organization_id": GS_ORG,
                "organization_name": "浙江广厦",
                "club": "浙江广厦",
                "season": SEASON_2627,
                "person_uid": act_uid,
                "canonical_name": "合成广厦现役",
                "role": "PLAYER",
                "status": "ACTIVE",
                "raw_sha256": ev_sha,
            }
        ],
    )
    _write_jsonl(
        batch / "master_rows.jsonl",
        [
            {
                "record_key": f"{SEASON_2627}|zhejiang_guangsha|合成广厦现役",
                "season": SEASON_2627,
                "organization_id": GS_ORG,
                "club": "浙江广厦",
                "player_name": "合成广厦现役",
                "canonical_name": "合成广厦现役",
                "person_uid": act_uid,
                "status": "ACTIVE",
                "registration_status": "注册完成",
                "current_snapshot_evidence": True,
                "raw_sha256": ev_sha,
            },
            {
                "record_key": f"{SEASON_2627}|zhejiang_guangsha|合成旧合同甲",
                "season": SEASON_2627,
                "organization_id": GS_ORG,
                "club": "浙江广厦",
                "player_name": "合成旧合同甲",
                "canonical_name": "合成旧合同甲",
                "person_uid": stale_uid,
                "status": "ACTIVE",
                "registration_status": "注册完成",
                "current_snapshot_evidence": False,
                "raw_sha256": ev_sha,
            },
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_hist_null"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    report = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert report["invariants"]["INV-03"]["violations"] == 0, report["invariants"]["INV-03"]
    assert report["invariants"]["INV-07"]["violations"] == 0, report["invariants"]["INV-07"]

    ppv = json.loads((out_dir / "published_projection_view.json").read_text(encoding="utf-8"))
    gs_active = set(ppv["club_cards_by_org"][GS_ORG]["active_person_uids"])
    assert stale_uid not in gs_active

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    srv = TieredKnowledgeMCPServer(ds)
    stale_dossier = _rpc_call(srv, "get_person_dossier", {"person_uid": stale_uid})
    stale_p = stale_dossier.get("person") if isinstance(stale_dossier.get("person"), dict) else stale_dossier
    assert stale_p.get("current_club") is None

    gs_roster = _rpc_call(srv, "get_club_roster", {"club": "浙江广厦", "season": SEASON_2627})
    dom_uids = {str(p.get("person_uid") or "") for p in (gs_roster.get("active_roster") or {}).get("domestic") or ()}
    assert stale_uid not in dom_uids


def test_req273_1_refresh_snowball_cards_clean_duplicates_cli_flag() -> None:
    """T2731-03: refresh-snowball-cards must register --clean-duplicates (and keep export-person-cards compat)."""
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
    proc_snow = subprocess.run(
        [sys.executable, "-m", "cba_kb.cli", "refresh-snowball-cards", "--help"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--clean-duplicates" in proc_snow.stdout

    proc_exp = subprocess.run(
        [sys.executable, "-m", "cba_kb.cli", "export-person-cards", "--help"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--clean-duplicates" in proc_exp.stdout


def test_req273_1_module_line_ceilings() -> None:
    """T2731-04: Enforce module line ceilings on site_and_lineage.py (<=1500) and entity_and_roster.py (<=1200)."""
    site_lines = len((SRC_PKG / "refresh_stages" / "site_and_lineage.py").read_text(encoding="utf-8").splitlines())
    entity_lines = len((SRC_PKG / "mcp_domains" / "entity_and_roster.py").read_text(encoding="utf-8").splitlines())
    assert site_lines <= 1500, f"site_and_lineage.py exceeded 1500 lines: {site_lines}"
    assert entity_lines <= 1200, f"entity_and_roster.py exceeded 1200 lines: {entity_lines}"
