"""REQ-294-1 (v2.9.4.post1) Stage A frozen acceptance tests.

100% synthetic/desensitized fixtures. Zero writes to private instance, Oracle, or Google Drive.
Falsifies Release v2.9.4 (b6faf9476539fe46908b9a06c63eb179e36d845f) across:
- ENG-294-1-E1: Returning PERS-HIST-* players with an active current-season official registration
  must NOT have their current_club wiped back to None by apply_ten_year_veteran_bridges, preserving
  strict INV-03 and INV-07 bidirectional active symmetry across person_dossier (summary & bio),
  published_projection_view.json, public_site HTML, and club active_person_uids / get_club_roster.
- ENG-294-1-E2: is_active_player_record must return True for active returning PERS-HIST-* players
  with non-empty current_club (subject to retired/non-PLAYER exclusions), while continuing to
  return False for historical-only or cancelled PERS-HIST-* players and all PERS-GRASS-* /
  PERS-COACH-* / PERS-STAFF-* records.
- Version decision (matching all historical .post* releases including v2.9.3.post1 PR #398):
  pyproject.toml == cba_kb.__version__ as 3-part integer semver >= (2, 9, 4), zero dependencies,
  15-tool lock, v2.9.4 impl version prefix, and Wire Contract v3.6.0 0-byte freeze.
"""
from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any, Dict, List

import cba_kb
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.definitions import TIERED_TOOL_DEFINITIONS
from cba_kb.mcp_domains.fact_unit_helpers import is_active_player_record
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.refresh_stages.incremental_invariant_memo import INVARIANT_MEMO_IMPL_VERSION
from cba_kb.refresh_stages.materialized_views import MATERIALIZED_VIEWS_IMPL_VERSION

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACT_V36_PATH = REPO_ROOT / "docs" / "contracts" / "cross_repo_contract_v3_6.json"
CONTRACT_V36_SHA256 = "7a9c92de2a8b8447268e3e85656bfe1e3cf540a65c9545355cd9f17774d20401"

SZ_ORG = "ORG-CBA-SHENZHEN"
SC_ORG = "ORG-CBA-SICHUAN"

SEASON_1920 = "2019-2020"
SEASON_2425 = "2024-2025"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"

RETURNING_UID = "PERS-HIST-8a64c801b3575cc4"
RETURNING_NAME = "邹昀轩"
CONTROL_UID = "PERS-HIST-245ce4e87cb0fb9f"
CONTROL_NAME = "卢艺文"
CANCELLED_UID = "PERS-HIST-c4a91e0b7f235d11"
CANCELLED_NAME = "周明远"

PUBLIC_AUTH = AuthContext("public", "test-req294-post1", "test:public", True)


def _parse_semver_tuple(ver: str) -> tuple[int, int, int]:
    parts = ver.strip().split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts), f"Non-3-part semver: {ver!r}"
    return (int(parts[0]), int(parts[1]), int(parts[2]))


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
                "seasons": [SEASON_1920] if spec.status == "HISTORICAL_DISSOLVED" else [SEASON_2425, SEASON_2526, SEASON_2627],
            }
        )
    return orgs


def _build_base_batch(tmp_path: Path, name: str) -> tuple[Path, Path, str, str]:
    batch = tmp_path / f"batch-{name}"
    seed_dir = tmp_path / f"seed-{name}"
    seed_dir.mkdir(parents=True, exist_ok=True)
    ts = "2026-12-25T00:00:00Z"

    ev_sha = _write_evidence(batch, "合成2026-2027官方注册变更公告原文")
    hist_sha = _write_evidence(seed_dir, "合成十年历史注册总表底表原文")

    _write_json(batch / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload(ts))
    _write_jsonl(
        batch / "runs.jsonl",
        [{"run_id": f"run-{name}", "observed_until": ts, "status": "SUCCEEDED"}],
    )
    _write_jsonl(batch / "foreign_roster.jsonl", [])
    _write_jsonl(batch / "season_stats.jsonl", [])
    _write_jsonl(batch / "game_logs.jsonl", [])
    _write_jsonl(batch / "club_season_roster_ledger.jsonl", [])
    _write_jsonl(batch / "negative_receipts.jsonl", [])
    _write_jsonl(batch / "story_records.jsonl", [])
    _write_jsonl(batch / "social_accounts.jsonl", [])
    _write_jsonl(batch / "social_posts.jsonl", [])
    _write_json(batch / "social_profiles.json", {"profiles": []})
    _write_json(
        seed_dir / "seed_manifest.json",
        {
            "schema": "cba-kb.seed-manifest.v1",
            "attested_history_shas": [hist_sha],
        },
    )
    return batch, seed_dir, ev_sha, hist_sha


def test_req294_post1_returning_pers_hist_active_registration_symmetry(tmp_path: Path) -> None:
    """Replicate returning PERS-HIST-8a64c801b3575cc4 (2026-2027 Sichuan) vs pure historical control."""
    batch, seed_dir, ev_sha, hist_sha = _build_base_batch(tmp_path, "returning_hist")

    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": RETURNING_UID,
                    "canonical_name": RETURNING_NAME,
                    "provider_player_id": "100054735",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "status": "ACTIVE",
                    "current_club": None,
                    "primary_organization_id": SZ_ORG,
                    "role_tenures": [
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳马可波罗",
                            "season": SEASON_2425,
                            "season_start": SEASON_2425,
                            "season_end": SEASON_2425,
                            "role": "PLAYER",
                            "status": "HISTORICAL",
                        }
                    ],
                },
                {
                    "person_uid": CONTROL_UID,
                    "canonical_name": CONTROL_NAME,
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "status": "ACTIVE",
                    "current_club": None,
                    "primary_organization_id": SZ_ORG,
                    "role_tenures": [
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳马可波罗",
                            "season": SEASON_1920,
                            "season_start": SEASON_1920,
                            "season_end": SEASON_1920,
                            "role": "PLAYER",
                            "status": "HISTORICAL",
                        }
                    ],
                },
            ],
        },
    )
    _write_json(
        batch / "person_bio_profiles.json",
        {
            "profiles": [
                {
                    "person_uid": RETURNING_UID,
                    "canonical_name": RETURNING_NAME,
                    "current_club": "四川锦城",
                    "current_club_season": SEASON_2627,
                }
            ]
        },
    )
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_key": f"{SEASON_2627}|sichuan_jincheng|{RETURNING_NAME}",
                "person_uid": RETURNING_UID,
                "canonical_name": RETURNING_NAME,
                "organization_id": SC_ORG,
                "club": "四川锦城",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "registration_status_raw": "注册完成",
                "contract_category": "C类",
                "published_at": "2026-12-21T10:00:00+08:00",
                "effective_at": "2026-12-21T10:00:00+08:00",
                "source_url": "https://server.cbaleague.com/news_register/detail?id=165a1ee8fd",
                "raw_sha256": ev_sha,
                "current_snapshot_evidence": False,
                "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
                "visibility": "public_safe",
            }
        ],
    )
    _write_jsonl(
        batch / "master_rows.jsonl",
        [
            {
                "record_key": f"{SEASON_2425}|shenzhen_xinshiji|{RETURNING_NAME}",
                "season": SEASON_2425,
                "organization_id": SZ_ORG,
                "club": "深圳新世纪",
                "player_name": RETURNING_NAME,
                "canonical_name": RETURNING_NAME,
                "person_uid": None,
                "raw_sha256": hist_sha,
            },
            {
                "record_key": f"{SEASON_1920}|shenzhen_xinshiji|{CONTROL_NAME}",
                "season": SEASON_1920,
                "organization_id": SZ_ORG,
                "club": "深圳新世纪",
                "player_name": CONTROL_NAME,
                "canonical_name": CONTROL_NAME,
                "person_uid": None,
                "raw_sha256": hist_sha,
            },
        ],
    )
    _write_jsonl(
        seed_dir / "resolver_decisions.jsonl",
        [
            {
                "decision_id": "DEC-SZ-B1-af19bfbd35",
                "bridge_scope": "TEN_YEAR_MASTER_ROW",
                "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
                "class": "B1",
                "record_key": f"{SEASON_2425}|shenzhen_xinshiji|{RETURNING_NAME}",
                "player_name": RETURNING_NAME,
                "season": SEASON_2425,
                "organization_id": SZ_ORG,
                "target_uid": RETURNING_UID,
                "evidence_sha256": hist_sha,
                "signed_by": "human_reviewer_a",
                "signed_at": "2026-12-21T00:00:00Z",
            },
            {
                "decision_id": "DEC-SZ-B1-ctrl-lu01",
                "bridge_scope": "TEN_YEAR_MASTER_ROW",
                "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
                "class": "B1",
                "record_key": f"{SEASON_1920}|shenzhen_xinshiji|{CONTROL_NAME}",
                "player_name": CONTROL_NAME,
                "season": SEASON_1920,
                "organization_id": SZ_ORG,
                "target_uid": CONTROL_UID,
                "evidence_sha256": hist_sha,
                "signed_by": "human_reviewer_a",
                "signed_at": "2026-12-21T00:00:00Z",
            },
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_returning_hist"
    rec = refresh_instance_shards(
        batch,
        out_dir,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        enforce_production_floors=False,
        build_single_bundle=False,
    )
    assert rec["semantic_invariants_passed"] is True, rec
    assert rec["semantic_invariant_violations"] == 0, rec

    report = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert report["invariants"]["INV-03"]["violations"] == 0, report["invariants"]["INV-03"]
    assert report["invariants"]["INV-07"]["violations"] == 0, report["invariants"]["INV-07"]

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    dossier = ds.tool_get_person_dossier({"person_uid": RETURNING_UID}, PUBLIC_AUTH)
    assert (dossier.get("summary") or {}).get("current_club") in {"四川", "四川锦城"}, dossier.get("summary")
    assert (dossier.get("bio") or {}).get("current_club") in {"四川", "四川锦城"}, dossier.get("bio")

    ppv = json.loads((out_dir / "published_projection_view.json").read_text(encoding="utf-8"))
    ppv_by_uid = {
        str(p["person_uid"]): p
        for p in (ppv.get("persons") or ())
        if isinstance(p, dict) and p.get("person_uid")
    }
    assert ppv_by_uid[RETURNING_UID].get("current_club") in {"四川", "四川锦城"}, ppv_by_uid[RETURNING_UID]
    sc_active = set(ppv["club_cards_by_org"][SC_ORG]["active_person_uids"])
    assert RETURNING_UID in sc_active, sc_active

    html_path = out_dir / "public_site" / "persons" / f"{RETURNING_UID.lower()}.html"
    assert html_path.is_file(), f"Missing person HTML: {html_path}"
    assert "四川" in html_path.read_text(encoding="utf-8")

    srv = TieredKnowledgeMCPServer(ds)
    sc_roster = _rpc_call(srv, "get_club_roster", {"club": SC_ORG, "season": SEASON_2627})
    dom_uids = {str(p.get("person_uid") or "") for p in (sc_roster.get("active_roster") or {}).get("domestic") or ()}
    assert RETURNING_UID in dom_uids, dom_uids

    assert is_active_player_record(RETURNING_UID, ds.by_person_uid, season=SEASON_2627) is True

    # Pure historical control remains inactive and absent from all club active_person_uids
    ctrl_dossier = ds.tool_get_person_dossier({"person_uid": CONTROL_UID}, PUBLIC_AUTH)
    assert (ctrl_dossier.get("summary") or {}).get("current_club") is None
    assert ppv_by_uid[CONTROL_UID].get("current_club") is None
    for oid, cc in (ppv.get("club_cards_by_org") or {}).items():
        assert CONTROL_UID not in set(cc.get("active_person_uids") or ()), oid
    assert is_active_player_record(CONTROL_UID, ds.by_person_uid, season=SEASON_2627) is False


def test_req294_post1_cancelled_pers_hist_and_guardrails(tmp_path: Path) -> None:
    """Cancelled PERS-HIST-* remains inactive & symmetric; helper & governance locks hold."""
    batch, seed_dir, ev_sha, hist_sha = _build_base_batch(tmp_path, "cancelled_hist")
    active_dom_uid = "PERS-SYN-SC01"
    active_dom_name = "合成四川现役"

    _write_json(
        batch / "person_registry.json",
        {
            "schema": "cba-kb.person-registry.v1",
            "persons": [
                {
                    "person_uid": active_dom_uid,
                    "canonical_name": active_dom_name,
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "status": "ACTIVE",
                    "current_club": "四川锦城",
                    "current_organization_id": SC_ORG,
                    "primary_organization_id": SC_ORG,
                    "role_tenures": [
                        {
                            "organization_id": SC_ORG,
                            "organization_name": "四川锦城",
                            "season": SEASON_2627,
                            "season_start": SEASON_2627,
                            "season_end": SEASON_2627,
                            "role": "PLAYER",
                            "status": "ACTIVE",
                        }
                    ],
                },
                {
                    "person_uid": CANCELLED_UID,
                    "canonical_name": CANCELLED_NAME,
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "status": "ACTIVE",
                    "current_club": None,
                    "primary_organization_id": SZ_ORG,
                    "role_tenures": [
                        {
                            "organization_id": SZ_ORG,
                            "organization_name": "深圳马可波罗",
                            "season": SEASON_2425,
                            "season_start": SEASON_2425,
                            "season_end": SEASON_2425,
                            "role": "PLAYER",
                            "status": "HISTORICAL",
                        }
                    ],
                },
            ],
        },
    )
    _write_json(batch / "person_bio_profiles.json", {"profiles": []})
    _write_jsonl(
        batch / "registration_roster.jsonl",
        [
            {
                "record_key": f"{SEASON_2627}|sichuan_jincheng|{active_dom_name}",
                "person_uid": active_dom_uid,
                "canonical_name": active_dom_name,
                "organization_id": SC_ORG,
                "club": "四川锦城",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "registration_status_raw": "注册完成",
                "contract_category": "C类",
                "published_at": "2026-12-10T10:00:00+08:00",
                "effective_at": "2026-12-10T10:00:00+08:00",
                "source_url": "https://server.cbaleague.com/news_register/detail?id=active-sc01",
                "raw_sha256": ev_sha,
                "current_snapshot_evidence": True,
                "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
                "visibility": "public_safe",
            },
            {
                "record_key": f"{SEASON_2627}|sichuan_jincheng|{CANCELLED_NAME}",
                "person_uid": CANCELLED_UID,
                "canonical_name": CANCELLED_NAME,
                "organization_id": SC_ORG,
                "club": "四川锦城",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "REGISTERED",
                "registration_status_raw": "注册完成",
                "contract_category": "C类",
                "published_at": "2026-12-20T10:00:00+08:00",
                "effective_at": "2026-12-20T10:00:00+08:00",
                "source_url": "https://server.cbaleague.com/news_register/detail?id=cancel-test-01",
                "raw_sha256": ev_sha,
                "current_snapshot_evidence": False,
                "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
                "visibility": "public_safe",
            },
            {
                "record_key": f"{SEASON_2627}|sichuan_jincheng|{CANCELLED_NAME}|cancel",
                "person_uid": CANCELLED_UID,
                "canonical_name": CANCELLED_NAME,
                "organization_id": SC_ORG,
                "club": "四川锦城",
                "season": SEASON_2627,
                "role": "PLAYER",
                "registration_type": "DOMESTIC",
                "status": "CANCELLED",
                "registration_status_raw": "取消注册",
                "published_at": "2026-12-22T10:00:00+08:00",
                "effective_at": "2026-12-22T10:00:00+08:00",
                "source_url": "https://server.cbaleague.com/news_register/detail?id=cancel-test-02",
                "raw_sha256": ev_sha,
                "current_snapshot_evidence": False,
                "rights": {"classification": "PUBLIC_FACT", "public_export_allowed": True},
                "visibility": "public_safe",
            },
        ],
    )
    _write_jsonl(
        batch / "master_rows.jsonl",
        [
            {
                "record_key": f"{SEASON_2425}|shenzhen_xinshiji|{CANCELLED_NAME}",
                "season": SEASON_2425,
                "organization_id": SZ_ORG,
                "club": "深圳新世纪",
                "player_name": CANCELLED_NAME,
                "canonical_name": CANCELLED_NAME,
                "person_uid": None,
                "raw_sha256": hist_sha,
            }
        ],
    )
    _write_jsonl(
        seed_dir / "resolver_decisions.jsonl",
        [
            {
                "decision_id": "DEC-SZ-B1-cancel-01",
                "bridge_scope": "TEN_YEAR_MASTER_ROW",
                "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
                "class": "B1",
                "record_key": f"{SEASON_2425}|shenzhen_xinshiji|{CANCELLED_NAME}",
                "player_name": CANCELLED_NAME,
                "season": SEASON_2425,
                "organization_id": SZ_ORG,
                "target_uid": CANCELLED_UID,
                "evidence_sha256": hist_sha,
                "signed_by": "human_reviewer_a",
                "signed_at": "2026-12-21T00:00:00Z",
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_cancelled_hist"
    rec = refresh_instance_shards(
        batch,
        out_dir,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        enforce_production_floors=False,
        build_single_bundle=False,
    )
    assert rec["semantic_invariants_passed"] is True, rec
    report = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert report["invariants"]["INV-03"]["violations"] == 0, report["invariants"]["INV-03"]
    assert report["invariants"]["INV-07"]["violations"] == 0, report["invariants"]["INV-07"]

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    cancel_dossier = ds.tool_get_person_dossier({"person_uid": CANCELLED_UID}, PUBLIC_AUTH)
    assert (cancel_dossier.get("summary") or {}).get("current_club") is None

    ppv = json.loads((out_dir / "published_projection_view.json").read_text(encoding="utf-8"))
    for oid, cc in (ppv.get("club_cards_by_org") or {}).items():
        assert CANCELLED_UID not in set(cc.get("active_person_uids") or ()), oid
    assert is_active_player_record(CANCELLED_UID, ds.by_person_uid, season=SEASON_2627) is False

    # Direct behavioral checks on is_active_player_record
    synthetic_map = {
        "PERS-HIST-1111111111111111": {"current_club": "四川锦城", "is_retired": True, "primary_role": "PLAYER"},
        "PERS-HIST-2222222222222222": {"current_club": "四川锦城", "primary_role": "HEAD_COACH"},
        "PERS-GRASS-0001": {"current_club": "四川锦城", "primary_role": "PLAYER"},
        "PERS-COACH-0001": {"current_club": "四川锦城", "primary_role": "PLAYER"},
        "PERS-STAFF-0001": {"current_club": "四川锦城", "primary_role": "PLAYER"},
    }
    for blocked_uid in synthetic_map:
        assert is_active_player_record(blocked_uid, synthetic_map, season=SEASON_2627) is False, blocked_uid

    # Governance & contract freeze locks (3-part semver matching historical .post* precedent)
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == cba_kb.__version__
    assert _parse_semver_tuple(cba_kb.__version__) >= (2, 9, 4)
    assert pyproject["project"]["dependencies"] == []
    assert len(TIERED_TOOL_DEFINITIONS) == 15
    assert INVARIANT_MEMO_IMPL_VERSION.startswith("v2.9.4")
    assert MATERIALIZED_VIEWS_IMPL_VERSION.startswith("v2.9.4")
    raw_contract = CONTRACT_V36_PATH.read_bytes()
    assert len(raw_contract) == 3071
    assert hashlib.sha256(raw_contract).hexdigest() == CONTRACT_V36_SHA256
