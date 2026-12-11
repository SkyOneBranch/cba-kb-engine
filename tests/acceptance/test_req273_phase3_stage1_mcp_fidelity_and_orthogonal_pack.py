"""REQ-273 (v2.7.3 · Phase 3 Stage 1.2) Stage A frozen acceptance tests.

100% synthetic/desensitized fixtures. Zero writes to private instance, Oracle, or Google Drive.
Falsifies Release v2.7.2 (2e0619751e4461395f05e302e7a39661df3d4692) across ENG-273-E1 ~ E6:
- T273-01 (E1): get_club_roster full foreign roster (CONFIRMED + UNDECIDED, excluding CANCELLED),
  club_registry sponsor/alias arrays (canonical_name, short_name, current_sponsor_names,
  known_aliases) in get_club_roster & kb_status, real contract_distribution from deduplicated
  active_roster (excluding STAFF), and top-level observed_until/generation_id/freshness_warning_zh.
- T273-02 (E2): Secondary lossless staff deduplication after person_uid backfill (preserving
  LEAGUE_VS_CLUB_ROLE_DISCREPANCY) + active-player concurrent assistant-coach role guard.
- T273-03 (E3): OfficialEvents.FIELDS revision chain + full_text_evidence_id wired to
  read_evidence(evidence_id="official_events:...") across single-dir & sharded_public modes.
- T273-04 (E4): Strictly separated tri-origin geographic projection (native_place, birth_place,
  supplying_unit, origin_claims[]) across get_person_dossier, PPV & static HTML Infobox +
  11-tool-locked batch query modes (get_club_roster club="ALL" + include_player_origins,
  get_person_dossier names=[...] max 30).
- T273-05 (E5): origin_source_key repost folding across get_game_dossier, get_club_roster &
  search_evidence, PREGAME_CONSENSUS_SNAPSHOT REFERENCE_BENCHMARK + <= 80-char public excerpt,
  and verified Shenzhen retired jersey (#7) & historical head coaches tri-surface lighting with
  INV-01..18 == 0 violations.
- T273-06 (E6): Package version >= (2, 7, 3) and modularity / 11-tool hard locks.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tomllib
from typing import Any, Dict, List

import pytest

import cba_kb
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import TIERED_TOOL_DEFINITIONS, KnowledgeDataset

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_PKG = REPO_ROOT / "src" / "cba_kb"

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
GS_ORG = "ORG-CBA-GUANGSHA"
SD_ORG = "ORG-CBA-SHANDONG"
NB_ORG = "ORG-CBA-NINGBO"
SEASON_2627 = "2026-2027"
SOURCE_URL_BASE = "https://records.req273.test/official"
PUBLIC_AUTH = AuthContext("public", "test-req273", "test:public", True)
INTERNAL_AUTH = AuthContext("owner", "test-req273-owner", "test:owner", True)
_T2_FORBIDDEN_SUBSTRINGS = ("release", "schema", "evidence")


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


def _domain_coverage_payload(ts: str, *, stale: bool = False) -> Dict[str, Any]:
    sources = {
        k: {
            "status": "DEGRADED" if stale else "SUCCEEDED",
            "stale": stale,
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
            "stale": stale,
            "sources": sources,
        },
    }


def _all_21_orgs() -> List[Dict[str, Any]]:
    orgs: List[Dict[str, Any]] = []
    for spec in _CLUB_SPECS:
        entry: Dict[str, Any] = {
            "organization_id": spec.organization_id,
            "canonical_name": spec.canonical_name,
            "short_name": spec.short_name,
            "aliases": list(
                dict.fromkeys([spec.canonical_name, spec.short_name, *spec.short_names, *spec.predecessors])
            ),
            "status": spec.status,
            "seasons": [SEASON_2627] if spec.status != "HISTORICAL_DISSOLVED" else ["2019-2020"],
        }
        if spec.organization_id == SZ_ORG:
            entry["cba_team_id"] = "29125"
        elif spec.organization_id == GD_ORG:
            entry["cba_team_id"] = "29124"
        elif spec.organization_id == NB_ORG:
            entry["cba_team_id"] = "29140"
        orgs.append(entry)
    return orgs


def _init_seed(root: Path, *, observed_until: str = "2026-12-01", release_id: str = "seed-273") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "observed_until": observed_until,
            "target_season": SEASON_2627,
            "schema_version": "2.7.3",
        },
    )
    _write_json(root / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(root / "person_registry.json", {"persons": []})
    _write_json(root / "person_bio_profiles.json", {"profiles": []})
    _write_json(root / "club_season_roster_ledger.json", {"records": []})
    _write_json(root / "registration_time_slices.json", {"records": []})
    _write_json(root / "staff_snapshots.json", {"records": []})
    _write_json(root / "story_records.json", {"records": []})
    _write_json(root / "social_profiles.json", {"profiles": []})
    _write_json(root / "social_posts.json", {"records": []})
    _write_json(root / "career_stats.json", {"season_stats": [], "game_logs": []})
    _write_json(root / "overseas_tenures.json", {"records": []})
    _write_json(root / "domain_coverage.json", _domain_coverage_payload(f"{observed_until}T06:00:00Z"))
    return root


def _rpc_call(
    server: TieredKnowledgeMCPServer,
    tool_name: str,
    arguments: Dict[str, Any],
    *,
    auth: AuthContext = PUBLIC_AUTH,
) -> Dict[str, Any]:
    return server.dataset.call_tool(tool_name, arguments, auth_context=auth)


def _parse_version_tuple(ver: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", ver)]
    return tuple(nums[:3])


# ---------------------------------------------------------------------------
# T273-01 (ENG-273-E1): Foreign roster full output, sponsor aliases, real
# contract_distribution (excluding STAFF), and freshness warning envelope.
# ---------------------------------------------------------------------------
def test_t273_01_e1_foreign_roster_aliases_contract_dist_and_freshness() -> None:
    ds = KnowledgeDataset(
        persons=[
            {
                "person_uid": "PERS-273D0001",
                "canonical_name": "合成国内甲",
                "current_club": "浙江广厦",
                "primary_club": "浙江广厦",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "aliases": ["合成国内甲"],
            },
            {
                "person_uid": "PERS-273D0002",
                "canonical_name": "合成国内乙",
                "current_club": "浙江广厦",
                "primary_club": "浙江广厦",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "aliases": ["合成国内乙"],
            },
            {
                "person_uid": "PERS-273F0001",
                "canonical_name": "合成外援甲",
                "english_name": "Synth Import One",
                "current_club": "浙江广厦",
                "primary_club": "浙江广厦",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "aliases": ["合成外援甲", "Synth Import One"],
            },
        ],
        bio_profiles={
            "PERS-273D0001": {
                "person_uid": "PERS-273D0001",
                "canonical_name": "合成国内甲",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            }
        },
        organizations=_all_21_orgs(),
        master_rows=[
            {
                "person_uid": "PERS-273D0001",
                "player_name": "合成国内甲",
                "organization_id": GS_ORG,
                "season": SEASON_2627,
                "contract_category": "D",
                "is_current_active": True,
                "visibility": "public_safe",
            },
            {
                "person_uid": "PERS-273D0002",
                "player_name": "合成国内乙",
                "organization_id": GS_ORG,
                "season": SEASON_2627,
                "contract_category": "A1",
                "is_current_active": True,
                "visibility": "public_safe",
            },
        ],
        foreign_rows=[
            {
                "person_uid": "PERS-273F0001",
                "player_zh": "合成外援甲",
                "player_en": "Synth Import One",
                "organization_id": GS_ORG,
                "season": SEASON_2627,
                "status": "ACTIVE",
                "effective_at": "2026-10-01T00:00:00Z",
                "visibility": "public_safe",
            },
            {
                "person_uid": None,
                "player_zh": "合成首秀前外援乙",
                "player_en": "Synth Predebut Two",
                "organization_id": GS_ORG,
                "season": SEASON_2627,
                "status": "ACTIVE",
                "effective_at": "2026-10-15T00:00:00Z",
                "visibility": "public_safe",
            },
            {
                "person_uid": "PERS-273F0003",
                "player_zh": "合成被取消外援丙",
                "player_en": "Synth Cancelled Three",
                "organization_id": GS_ORG,
                "season": SEASON_2627,
                "status": "ACTIVE",
                "footnote_status": "CANCELLED",
                "effective_at": "2026-10-02T00:00:00Z",
                "visibility": "public_safe",
            },
        ],
        season_stats=[],
        game_logs=[],
        stories=[],
        registration_time_slices=[],
        coach_role_facets={},
        overseas_tenures=[],
        youth_tenures=[],
        coverage_ledger={},
        shenzhen_pilot_context={},
        roster_ledger=[
            # Ledger rows intentionally missing contract_category to reproduce the {"UNKNOWN": N} bug
            {
                "person_uid": "PERS-273D0001",
                "player_name": "合成国内甲",
                "organization_id": GS_ORG,
                "club": "浙江广厦",
                "season": SEASON_2627,
                "movement_category": "RETAINED",
                "registration_type": "DOMESTIC",
                "status": "ACTIVE",
                "contract_category": "D",
                "visibility": "public_safe",
            },
            {
                "person_uid": "PERS-273D0002",
                "player_name": "合成国内乙",
                "organization_id": GS_ORG,
                "club": "浙江广厦",
                "season": SEASON_2627,
                "movement_category": "NEW_SIGNING",
                "registration_type": "DOMESTIC",
                "status": "ACTIVE",
                "contract_category": "A1",
                "visibility": "public_safe",
            },
            {
                "person_uid": "PERS-273STF01",
                "player_name": "合成教练丁",
                "organization_id": GS_ORG,
                "club": "浙江广厦",
                "season": SEASON_2627,
                "movement_category": "STAFF_CHANGE",
                "registration_type": "STAFF",
                "status": "ACTIVE",
                "visibility": "public_safe",
            },
        ],
        operational_checkpoint={
            "release_id": "gen-273-e1",
            "generation_id": "gen-273-e1",
            "observed_until": "2026-12-10",
            "target_season": SEASON_2627,
            "freshness": {
                "as_of": "2026-12-10",
                "source_health": "DEGRADED",
                "is_stale": True,
                "notice_zh": "上游采集存在延迟",
            },
        },
    )
    server = TieredKnowledgeMCPServer(ds)

    # Alias resolution for sponsor names -> ORG-CBA-GUANGSHA & ORG-CBA-SHANDONG
    for alias in ("浙江浙证", "浙江浙商证券", "浙江方兴渡"):
        res = _rpc_call(server, "get_club_roster", {"club": alias, "season": SEASON_2627})
        assert res["organization_id"] == GS_ORG, f"Alias {alias!r} failed to resolve to {GS_ORG}"

    sd_res = _rpc_call(server, "get_club_roster", {"club": "山东山高", "season": SEASON_2627})
    assert sd_res["organization_id"] == SD_ORG

    gs_res = _rpc_call(server, "get_club_roster", {"club": GS_ORG, "season": SEASON_2627})
    assert gs_res["canonical_name"] == "浙江广厦"
    assert gs_res["short_name"] == "广厦"
    assert isinstance(gs_res.get("current_sponsor_names"), list)
    assert "浙江方兴渡" in gs_res["current_sponsor_names"]
    assert isinstance(gs_res.get("known_aliases"), list)
    assert "浙江浙商证券" in gs_res["known_aliases"]

    # Foreign roster: both CONFIRMED and UNDECIDED present, CANCELLED excluded
    foreign_list = gs_res["active_roster"]["foreign"]
    f_by_name = {f.get("player_zh") or f.get("player_name"): f for f in foreign_list}
    assert "合成外援甲" in f_by_name
    assert f_by_name["合成外援甲"]["identity_track"] == "CONFIRMED"
    assert "合成首秀前外援乙" in f_by_name
    assert f_by_name["合成首秀前外援乙"]["identity_track"] == "UNDECIDED"
    assert "合成被取消外援丙" not in f_by_name

    # Real contract_distribution aggregated from active_roster (excluding STAFF)
    cdist = gs_res["contract_distribution"]
    assert cdist == {"D": 1, "A1": 1, "外援": 2}, f"Unexpected contract_distribution: {cdist}"
    # STAFF stripped from player movement_ledger
    all_mv_uids = [
        e.get("person_uid")
        for rows in (gs_res.get("movement_ledger") or {}).values()
        for e in rows
    ]
    assert "PERS-273STF01" not in all_mv_uids

    # Top-level freshness & generation metadata on get_club_roster and get_person_dossier
    assert gs_res.get("observed_until") == "2026-12-10"
    assert gs_res.get("generation_id")
    assert gs_res.get("freshness_warning_zh")

    p_res = _rpc_call(server, "get_person_dossier", {"person_uid": "PERS-273D0001"})
    assert p_res.get("observed_until") == "2026-12-10"
    assert p_res.get("generation_id")
    assert p_res.get("freshness_warning_zh")

    # kb_status exposes available_clubs with alias metadata
    st_res = _rpc_call(server, "kb_status", {})
    avail = st_res.get("available_clubs")
    assert isinstance(avail, list) and len(avail) >= 20
    gs_avail = next((c for c in avail if c.get("organization_id") == GS_ORG), None)
    assert gs_avail is not None
    assert "浙江浙商证券" in (gs_avail.get("known_aliases") or [])
    assert "浙江方兴渡" in (gs_avail.get("current_sponsor_names") or [])


# ---------------------------------------------------------------------------
# T273-02 (ENG-273-E2): Secondary staff deduplication & active-player coach guard
# ---------------------------------------------------------------------------
def test_t273_02_e2_staff_secondary_dedup_and_active_player_coach_guard(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_e2")
    batch = tmp_path / "batch_e2"
    ev_sha = _write_evidence(batch, "合成教练组公示：深圳新世纪与宁波富邦2026-2027赛季教练及注册名单。")
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-273-e2", "observed_until": "2026-12-10", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-10T06:00:00Z"))
    _write_json(
        batch / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": "PERS-273SZC01",
                    "canonical_name": "合成深圳主帅甲",
                    "current_club": "深圳马可波罗",
                    "primary_role": "COACH",
                    "roles": ["COACH"],
                },
                {
                    "person_uid": "PERS-273SZC02",
                    "canonical_name": "合成深圳助教乙",
                    "current_club": "深圳马可波罗",
                    "primary_role": "COACH",
                    "roles": ["COACH"],
                },
                {
                    "person_uid": "PERS-273NB001",
                    "canonical_name": "合成兼职老将",
                    "current_club": "宁波町渥",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                },
            ]
        },
    )
    # Pilot facet with person_uid + OBSERVED_EMPTY + discrepancy tag
    _write_json(
        batch / "coach_role_facets.json",
        {
            "clubs": {
                SZ_ORG: {
                    "season": SEASON_2627,
                    "staff": [
                        {
                            "person_uid": "PERS-273SZC01",
                            "person_name": "合成深圳主帅甲",
                            "organization_id": SZ_ORG,
                            "season": SEASON_2627,
                            "league_listed_role": "OBSERVED_EMPTY",
                            "club_appointed_role": "HEAD_COACH",
                            "gameday_acting_role": "HEAD_COACH",
                            "discrepancy_code": "LEAGUE_VS_CLUB_ROLE_DISCREPANCY",
                            "has_institutional_discrepancy": True,
                        },
                        {
                            "person_uid": "PERS-273SZC02",
                            "person_name": "合成深圳助教乙",
                            "organization_id": SZ_ORG,
                            "season": SEASON_2627,
                            "league_listed_role": "OBSERVED_EMPTY",
                            "club_appointed_role": "ASSISTANT_COACH",
                        },
                    ],
                }
            }
        },
    )
    # Snapshots initially without person_uid + Ningbo active player also listed in staff
    _write_jsonl(
        batch / "team_staff_snapshots.jsonl",
        [
            {
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "person_name": "合成深圳主帅甲",
                "listed_role_raw": "主教练",
                "role": "HEAD_COACH",
                "source_url": f"{SOURCE_URL_BASE}/staff/sz-hc",
                "raw_sha256": ev_sha,
            },
            {
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "person_name": "合成深圳助教乙",
                "listed_role_raw": "助理教练",
                "role": "ASSISTANT_COACH",
                "source_url": f"{SOURCE_URL_BASE}/staff/sz-ac",
                "raw_sha256": ev_sha,
            },
            # Active player in Ningbo with an unappointed HEAD_COACH row and an ASSISTANT_COACH row
            {
                "organization_id": NB_ORG,
                "season": SEASON_2627,
                "person_uid": "PERS-273NB001",
                "person_name": "合成兼职老将",
                "listed_role_raw": "主教练",
                "role": "HEAD_COACH",
                "source_url": f"{SOURCE_URL_BASE}/staff/nb-xzh-1",
                "raw_sha256": ev_sha,
            },
            {
                "organization_id": NB_ORG,
                "season": SEASON_2627,
                "person_uid": "PERS-273NB001",
                "person_name": "合成兼职老将",
                "listed_role_raw": "助理教练",
                "role": "ASSISTANT_COACH",
                "source_url": f"{SOURCE_URL_BASE}/staff/nb-xzh-2",
                "raw_sha256": ev_sha,
            },
        ],
    )
    _write_jsonl(
        batch / "domestic_registrations.jsonl",
        [
            {
                "record_key": "dom:nb:2627:pers-273nb001",
                "person_uid": "PERS-273NB001",
                "player_name": "合成兼职老将",
                "organization_id": NB_ORG,
                "club_official": "宁波町渥",
                "season": SEASON_2627,
                "contract_category": "C",
                "is_current_active": True,
                "status": "ACTIVE",
                "source_url": f"{SOURCE_URL_BASE}/reg/nb-2627",
                "raw_sha256": ev_sha,
                "visibility": "public_safe",
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_e2"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    facets_doc = json.loads((out_dir / "staging" / "coach_role_facets.json").read_text(encoding="utf-8"))
    sz_staff = ((facets_doc.get("clubs") or {}).get(SZ_ORG) or {}).get("staff") or []
    assert len(sz_staff) == 2, f"Expected 2 deduplicated Shenzhen staff entries, got {len(sz_staff)}: {sz_staff}"
    sz_hc = next((s for s in sz_staff if s.get("person_name") == "合成深圳主帅甲"), None)
    assert sz_hc is not None
    assert sz_hc.get("discrepancy_code") == "LEAGUE_VS_CLUB_ROLE_DISCREPANCY"
    assert sz_hc.get("has_institutional_discrepancy") is True

    nb_staff = ((facets_doc.get("clubs") or {}).get(NB_ORG) or {}).get("staff") or []
    nb_player_rows = [s for s in nb_staff if s.get("person_name") == "合成兼职老将"]
    assert len(nb_player_rows) == 1, f"Expected deduplicated single role for active player-coach, got {nb_player_rows}"
    assert str(nb_player_rows[0].get("role") or "").upper() == "ASSISTANT_COACH"
    assert str(nb_player_rows[0].get("league_listed_role") or "") != "主教练"


# ---------------------------------------------------------------------------
# T273-03 (ENG-273-E3): OfficialEvents revision chain & untruncated read_evidence
# ---------------------------------------------------------------------------
def test_t273_03_e3_official_events_revision_chain_and_read_evidence_full_text(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_e3")
    batch = tmp_path / "batch_e3"
    full_notice_text = "\n\n".join(
        [
            "关于公示2026-2027赛季CBA联赛国内球员注册信息表的通知（完整版）。",
            "第一段：广东东阳光、深圳马可波罗、浙江广厦等20家俱乐部已完成首轮国内球员注册提交。",
            "第二段：山东高速与宁波町渥补充提交了新签合同与青训上调球员公示材料。",
            "第三段：公示期满无异议后生效，本表取代早期试行版本。",
        ]
    )
    ev_sha = _write_evidence(batch, full_notice_text)
    prev_sha = hashlib.sha256(b"previous-draft-273").hexdigest()
    content_sha = hashlib.sha256(full_notice_text.encode("utf-8")).hexdigest()

    _write_json(
        batch / "operational_checkpoint.json",
        {
            "release_id": "gen-273-e3",
            "observed_until": "2026-12-10",
            "target_season": SEASON_2627,
            "official_events_enabled": True,
        },
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-10T06:00:00Z"))
    _write_jsonl(
        batch / "official_events.jsonl",
        [
            {
                "schema": "cba-kb.official-event.v1",
                "event_id": "cba-2026-reg-full-001",
                "revision_id": "rev-2",
                "event_domain": "REGISTRATION_NOTICE",
                "season": SEASON_2627,
                "occurred_date": "2026-12-08",
                "known_time": "2026-12-08T10:00:00Z",
                "title": "2026-2027赛季20队国内球员注册信息公示",
                "summary": "20家俱乐部首轮国内球员注册公示摘要...",
                "details": "完整20队注册明细见正文。",
                "source_url": f"{SOURCE_URL_BASE}/notices/cba-2026-reg-full-001",
                "raw_sha256": ev_sha,
                "content_sha256": content_sha,
                "previous_raw_sha256": prev_sha,
                "supersedes_event_id": "cba-2026-reg-draft-000",
                "summary_is_truncated": True,
                "person_uids": [],
                "organization_ids": [GD_ORG, SZ_ORG],
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_e3"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # Check both single-directory staging mode and sharded_public mode
    for mode_label, ds in (
        ("single_dir", KnowledgeDataset.from_data_dir(batch)),
        ("sharded_public", KnowledgeDataset.from_sharded_dir(out_dir / "shards")),
    ):
        server = TieredKnowledgeMCPServer(ds)
        ev_res = _rpc_call(server, "query_official_events", {"organization_id": SZ_ORG, "season": SEASON_2627})
        events = ev_res.get("events") or []
        assert len(events) == 1, f"[{mode_label}] expected 1 event, got {events}"
        ev0 = events[0]
        assert ev0.get("content_sha256") == content_sha
        assert ev0.get("previous_raw_sha256") == prev_sha
        assert ev0.get("supersedes_event_id") == "cba-2026-reg-draft-000"
        assert ev0.get("summary_is_truncated") is True
        assert ev0.get("full_text_evidence_id") == "official_events:cba-2026-reg-full-001"

        read_res = _rpc_call(
            server,
            "read_evidence",
            {
                "evidence_id": "official_events:cba-2026-reg-full-001",
                "paragraph_index": 0,
                "context_window": 5,
            },
        )
        joined = "\n".join(p.get("text", "") for p in (read_res.get("paragraphs") or []))
        assert "20家俱乐部已完成首轮国内球员注册提交" in joined, f"[{mode_label}] missing paragraph 1: {read_res}"
        assert "本表取代早期试行版本" in joined, f"[{mode_label}] truncated full text: {read_res}"


# ---------------------------------------------------------------------------
# T273-04 (ENG-273-E4): Tri-origin projection (dossier + PPV + HTML) and
# 11-tool-locked batch query mode
# ---------------------------------------------------------------------------
def test_t273_04_e4_tri_origin_projection_and_11_tool_batch_mode(tmp_path: Path) -> None:
    assert len(TIERED_TOOL_DEFINITIONS) == 11

    seed_dir = _init_seed(tmp_path / "seed_e4")
    batch = tmp_path / "batch_e4"
    ev_sha = _write_evidence(batch, "合成白皮书第42页：合成三元甲籍贯合成籍贯省，出生地合成出生地市，输送单位合成输送体校。")
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-273-e4", "observed_until": "2026-12-10", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-10T06:00:00Z"))
    _write_json(
        batch / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": "PERS-273OR001",
                    "canonical_name": "合成三元甲",
                    "english_name": "Synth TriOrigin Alpha",
                    "current_club": "深圳马可波罗",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "aliases": ["合成三元甲"],
                },
                {
                    "person_uid": "PERS-273OR002",
                    "canonical_name": "合成缺籍贯乙",
                    "current_club": "深圳马可波罗",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "aliases": ["合成缺籍贯乙"],
                },
                {
                    "person_uid": "PERS-273HM001",
                    "canonical_name": "合成重名甲",
                    "current_club": "深圳马可波罗",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                },
                {
                    "person_uid": "PERS-273HM002",
                    "canonical_name": "合成重名甲",
                    "current_club": "广东东阳光",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                },
            ]
        },
    )
    _write_json(
        batch / "person_bio_profiles.json",
        {
            "profiles": [
                {
                    "person_uid": "PERS-273OR001",
                    "canonical_name": "合成三元甲",
                    "english_name": "Synth TriOrigin Alpha",
                    "native_place": "合成籍贯省",
                    "birth_place": "合成出生地市",
                    "supplying_unit": "合成输送体校",
                    "origin_claims": [
                        {
                            "field": "native_place",
                            "value": "合成籍贯省",
                            "source": "CBA官方白皮书",
                            "source_page": 42,
                        },
                        {
                            "field": "supplying_unit",
                            "value": "合成输送体校",
                            "source": "CBA官方白皮书",
                            "source_page": 42,
                        },
                    ],
                    "visibility": "public_safe",
                    "rights": {"public_export_allowed": True},
                },
                {
                    "person_uid": "PERS-273OR002",
                    "canonical_name": "合成缺籍贯乙",
                    "birth_place": "合成仅出生地市",
                    "visibility": "public_safe",
                    "rights": {"public_export_allowed": True},
                },
            ]
        },
    )
    _write_jsonl(
        batch / "domestic_registrations.jsonl",
        [
            {
                "record_key": "dom:sz:2627:pers-273or001",
                "person_uid": "PERS-273OR001",
                "player_name": "合成三元甲",
                "organization_id": SZ_ORG,
                "club_official": "深圳马可波罗",
                "season": SEASON_2627,
                "contract_category": "B",
                "is_current_active": True,
                "status": "ACTIVE",
                "source_url": f"{SOURCE_URL_BASE}/reg/sz-2627",
                "raw_sha256": ev_sha,
                "visibility": "public_safe",
            },
            {
                "record_key": "dom:sz:2627:pers-273or002",
                "person_uid": "PERS-273OR002",
                "player_name": "合成缺籍贯乙",
                "organization_id": SZ_ORG,
                "club_official": "深圳马可波罗",
                "season": SEASON_2627,
                "contract_category": "A1",
                "is_current_active": True,
                "status": "ACTIVE",
                "source_url": f"{SOURCE_URL_BASE}/reg/sz-2627",
                "raw_sha256": ev_sha,
                "visibility": "public_safe",
            },
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_e4"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    server = TieredKnowledgeMCPServer(ds)

    # Single dossier tri-origin check
    d1 = _rpc_call(server, "get_person_dossier", {"person_uid": "PERS-273OR001"})
    for blk in (d1["summary"], d1["bio"]):
        assert blk.get("native_place") == "合成籍贯省"
        assert blk.get("birth_place") == "合成出生地市"
        assert blk.get("supplying_unit") == "合成输送体校"
        assert isinstance(blk.get("origin_claims"), list) and len(blk["origin_claims"]) >= 2
        assert blk["origin_claims"][0].get("source_page") == 42
    assert d1["summary"].get("primary_club")
    assert d1["summary"].get("english_name") == "Synth TriOrigin Alpha"

    # Counterexample: missing native_place MUST stay None, never conflated with birth_place
    d2 = _rpc_call(server, "get_person_dossier", {"person_uid": "PERS-273OR002"})
    assert d2["summary"].get("birth_place") == "合成仅出生地市"
    assert d2["summary"].get("native_place") is None
    assert d2["bio"].get("native_place") is None

    # Static HTML Infobox tri-origin separation check
    p1_html = (out_dir / "public_site" / "persons" / "pers-273or001" / "index.html").read_text(encoding="utf-8")
    assert "<th>籍贯</th><td>合成籍贯省</td>" in p1_html
    assert "<th>出生地</th><td>合成出生地市</td>" in p1_html
    assert "<th>输送单位</th><td>合成输送体校</td>" in p1_html

    p2_html = (out_dir / "public_site" / "persons" / "pers-273or002" / "index.html").read_text(encoding="utf-8")
    assert "<th>出生地</th><td>合成仅出生地市</td>" in p2_html
    assert "<th>籍贯</th><td>合成仅出生地市</td>" not in p2_html

    # Batch get_club_roster(club="ALL", include_player_origins=True)
    all_res = _rpc_call(
        server,
        "get_club_roster",
        {"club": "ALL", "season": SEASON_2627, "include_player_origins": True},
    )
    assert all_res.get("club") == "ALL"
    clubs_list = all_res.get("clubs") or []
    assert len(clubs_list) == 20, f"Expected 20 active clubs, got {len(clubs_list)}"
    sz_entry = next((c for c in clubs_list if c.get("organization_id") == SZ_ORG), None)
    assert sz_entry is not None
    sz_dom = (sz_entry.get("active_roster") or {}).get("domestic") or []
    p1_row = next((r for r in sz_dom if r.get("person_uid") == "PERS-273OR001"), None)
    assert p1_row is not None
    assert p1_row.get("native_place") == "合成籍贯省"
    assert p1_row.get("supplying_unit") == "合成输送体校"

    # Batch get_person_dossier(names=[...])
    batch_res = _rpc_call(
        server,
        "get_person_dossier",
        {"names": ["合成三元甲", "合成重名甲", "完全不存在合成球员"]},
    )
    assert batch_res.get("mode") == "BATCH"
    items = batch_res.get("items") or []
    assert [it.get("status") for it in items] == ["FOUND", "AMBIGUOUS", "NOT_FOUND"]
    assert items[0]["summary"]["native_place"] == "合成籍贯省"
    assert items[0]["summary"]["supplying_unit"] == "合成输送体校"

    # > 30 names validation error
    with pytest.raises(ValueError, match="30"):
        _rpc_call(server, "get_person_dossier", {"names": [f"球员{i}" for i in range(31)]})


# ---------------------------------------------------------------------------
# T273-05 (ENG-273-E5): origin_source_key repost folding, PREGAME_CONSENSUS_SNAPSHOT
# guardrail, and Shenzhen retired jersey (#7) & historical head coaches lighting
# ---------------------------------------------------------------------------
def test_t273_05_e5_repost_folding_consensus_and_shenzhen_sourced_slots(tmp_path: Path) -> None:
    seed_dir = _init_seed(tmp_path / "seed_e5")
    batch = tmp_path / "batch_e5"
    ev_sha = _write_evidence(
        batch,
        "深圳新世纪官方公告：退役张凯7号球衣；历任主教练档案含2022-2024赛季合成主帅。",
    )
    match_sha = _write_evidence(batch, "合成常规赛：深圳马可波罗105比98战胜广东东阳光。")
    _write_json(
        batch / "operational_checkpoint.json",
        {"release_id": "gen-273-e5", "observed_until": "2026-12-10", "target_season": SEASON_2627},
    )
    _write_json(batch / "domain_coverage.json", _domain_coverage_payload("2026-12-10T06:00:00Z"))
    _write_jsonl(
        batch / "match_results.jsonl",
        [
            {
                "schema": "cba-kb.match-result.v1",
                "record_id": "match:GAME-273-E5:2026-12-10T06:00:00Z",
                "game_id": "GAME-273-E5",
                "competition": "CBA",
                "season": SEASON_2627,
                "match_type": "常规赛",
                "round_label": "第15轮",
                "game_date": "2026-12-09",
                "status": "FINAL",
                "home_org_id": SZ_ORG,
                "away_org_id": GD_ORG,
                "home_team_name": "深圳马可波罗",
                "away_team_name": "广东东阳光",
                "home_score": 105,
                "away_score": 98,
                "venue": "合成深圳球馆",
                "captured_at": "2026-12-10T06:00:00Z",
                "source_url": f"{SOURCE_URL_BASE}/matches/GAME-273-E5",
                "raw_sha256": match_sha,
            }
        ],
    )
    long_consensus_excerpt = "赛前一致预期快照参考基准：" + "综合多家公开预测口径显示深圳主场让分优势与节奏评估指标详情" * 4
    _write_jsonl(
        batch / "content_envelopes.jsonl",
        [
            {
                "envelope_id": "ENV-273-ORIG-1",
                "source_channel": "curated_workbench",
                "account_type": "accredited_media",
                "author_name": "首发记者甲",
                "published_at": "2026-12-09T22:00:00+08:00",
                "title": "深圳主场力克广东收获连胜",
                "short_excerpt": "深圳马可波罗主场105比98击败广东东阳光，末节防守建立优势。",
                "source_url": "https://media.req273.test/orig/1",
                "mentioned_clubs": ["深圳马可波罗", "广东东阳光"],
                "explicit_game_id": "GAME-273-E5",
                "origin_source_key": "orig-key-273-sz-gd",
                "sensitivity_domain": "public",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "envelope_id": "ENV-273-REPOST-2",
                "source_channel": "news_feed",
                "account_type": "media",
                "author_name": "转载账号乙",
                "published_at": "2026-12-09T22:15:00+08:00",
                "title": "转载：深圳主场力克广东收获连胜",
                "short_excerpt": "转载报道：深圳马可波罗主场105比98击败广东东阳光。",
                "source_url": "https://media.req273.test/repost/2",
                "mentioned_clubs": ["深圳马可波罗", "广东东阳光"],
                "explicit_game_id": "GAME-273-E5",
                "origin_source_key": "orig-key-273-sz-gd",
                "sensitivity_domain": "public",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "envelope_id": "ENV-273-REPOST-3",
                "source_channel": "news_feed",
                "account_type": "media",
                "author_name": "转载账号丙",
                "published_at": "2026-12-09T22:30:00+08:00",
                "title": "快讯转载：深圳击败广东",
                "short_excerpt": "二次转载：深圳击败广东收获连胜。",
                "source_url": "https://media.req273.test/repost/3",
                "mentioned_clubs": ["深圳马可波罗", "广东东阳光"],
                "explicit_game_id": "GAME-273-E5",
                "origin_source_key": "orig-key-273-sz-gd",
                "sensitivity_domain": "public",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "envelope_id": "ENV-273-CONSENSUS-PUB",
                "source_channel": "curated_workbench",
                "account_type": "accredited_media",
                "content_kind": "PREGAME_CONSENSUS_SNAPSHOT",
                "usage_rights_stage": "PUBLIC_ALLOWED",
                "author_name": "赛前参考基准组",
                "published_at": "2026-12-09T18:00:00+08:00",
                "title": "赛前公开预期参考基准",
                "short_excerpt": long_consensus_excerpt,
                "source_url": "https://media.req273.test/consensus/pub",
                "mentioned_clubs": ["深圳马可波罗", "广东东阳光"],
                "explicit_game_id": "GAME-273-E5",
                "sensitivity_domain": "public",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "envelope_id": "ENV-273-CONSENSUS-INT",
                "source_channel": "curated_workbench",
                "account_type": "accredited_media",
                "content_kind": "PREGAME_CONSENSUS_SNAPSHOT",
                "usage_rights_stage": "INTERNAL_MODEL_ALLOWED",
                "author_name": "内部模型基准组",
                "published_at": "2026-12-09T17:00:00+08:00",
                "title": "内部模型赛前预期快照",
                "short_excerpt": "仅内部模型可读的赛前基准参考快照。",
                "source_url": "https://media.req273.test/consensus/int",
                "mentioned_clubs": ["深圳马可波罗", "广东东阳光"],
                "explicit_game_id": "GAME-273-E5",
                "sensitivity_domain": "public",
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
        ],
    )
    _write_jsonl(
        batch / "retired_jerseys_sourced.jsonl",
        [
            {
                "record_id": "RJ-SZ-7",
                "organization_id": SZ_ORG,
                "jersey_number": "7",
                "player_name": "张凯",
                "quote_span": "深圳新世纪官方公告：退役张凯7号球衣。",
                "source_url": f"{SOURCE_URL_BASE}/rj/sz-7",
                "raw_sha256": ev_sha,
            }
        ],
    )
    _write_jsonl(
        batch / "historical_head_coaches_sourced.jsonl",
        [
            {
                "record_id": "HHC-SZ-01",
                "organization_id": SZ_ORG,
                "coach_name": "合成深圳历任主帅",
                "tenure_season_start": "2022-2023",
                "tenure_season_end": "2023-2024",
                "role_code": "HEAD_COACH",
                "quote_span": "历任主教练档案含2022-2024赛季合成主帅。",
                "source_url": f"{SOURCE_URL_BASE}/hhc/sz-01",
                "raw_sha256": ev_sha,
            }
        ],
    )
    _write_manifest(batch)

    out_dir = tmp_path / "out_e5"
    refresh_instance_shards(batch, out_dir, history_dirs=[seed_dir], reject_synthetic_stubs=False)

    # INV-01..18 all 0 violations
    report = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert len(report.get("invariants") or {}) == 18
    for inv_id, inv_data in (report.get("invariants") or {}).items():
        assert inv_data.get("violations", 0) == 0, f"{inv_id} violated: {inv_data}"

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    server = TieredKnowledgeMCPServer(ds)

    # get_game_dossier: repost folding + PREGAME_CONSENSUS_SNAPSHOT guardrails
    pub_gd = _rpc_call(server, "get_game_dossier", {"game_id": "GAME-273-E5"}, auth=PUBLIC_AUTH)
    linked = pub_gd.get("linked_content") or []
    folded_orig = [x for x in linked if x.get("origin_source_key") == "orig-key-273-sz-gd"]
    assert len(folded_orig) == 1, f"Expected 1 folded primary record, got {folded_orig}"
    assert folded_orig[0].get("envelope_id") == "ENV-273-ORIG-1"
    assert folded_orig[0].get("corroborating_repost_count") == 2
    assert len(folded_orig[0].get("repost_sources") or []) == 2

    # INTERNAL_MODEL_ALLOWED consensus must NOT leak to public
    assert not any(x.get("envelope_id") == "ENV-273-CONSENSUS-INT" for x in linked)
    pub_cons = next((x for x in linked if x.get("envelope_id") == "ENV-273-CONSENSUS-PUB"), None)
    assert pub_cons is not None
    assert pub_cons.get("epistemic_status") == "REFERENCE_BENCHMARK"
    assert len(pub_cons.get("short_excerpt") or "") <= 80

    # Internal tier sees INTERNAL_MODEL_ALLOWED consensus as REFERENCE_BENCHMARK
    int_gd = _rpc_call(
        server,
        "get_game_dossier",
        {"game_id": "GAME-273-E5", "recipient_tier": "internal_ops"},
        auth=INTERNAL_AUTH,
    )
    int_cons = next(
        (x for x in (int_gd.get("linked_content") or []) if x.get("envelope_id") == "ENV-273-CONSENSUS-INT"),
        None,
    )
    assert int_cons is not None
    assert int_cons.get("epistemic_status") == "REFERENCE_BENCHMARK"

    # get_club_roster folds reposts on linked_content
    sz_roster = _rpc_call(server, "get_club_roster", {"club": SZ_ORG, "season": SEASON_2627})
    sz_linked = [
        x for x in (sz_roster.get("linked_content") or []) if x.get("origin_source_key") == "orig-key-273-sz-gd"
    ]
    assert len(sz_linked) == 1
    assert sz_linked[0].get("corroborating_repost_count") == 2

    # Shenzhen tri-surface lighting (MCP + PPV + HTML) vs Guangdong honest uncollected notice
    assert sz_roster["retired_jerseys"]["coverage_status"] == "SOURCED"
    assert any(
        str(x.get("jersey_number")) == "7" and x.get("player_name") == "张凯"
        for x in sz_roster["retired_jerseys"]["items"]
    )
    assert sz_roster["historical_head_coaches"]["coverage_status"] == "SOURCED"

    gd_roster = _rpc_call(server, "get_club_roster", {"club": GD_ORG, "season": SEASON_2627})
    assert gd_roster["retired_jerseys"]["notice_zh"] == "暂未收录官方出处"

    sz_html = (out_dir / "public_site" / "clubs" / SZ_ORG.lower() / "index.html").read_text(encoding="utf-8")
    assert "张凯" in sz_html and "合成深圳历任主帅" in sz_html
    gd_html = (out_dir / "public_site" / "clubs" / GD_ORG.lower() / "index.html").read_text(encoding="utf-8")
    assert "暂未收录官方出处" in gd_html

    ppv = json.loads((out_dir / "published_projection_view.json").read_text(encoding="utf-8"))
    sz_ppv_md = ((ppv.get("club_cards_by_org") or {}).get(SZ_ORG) or {}).get("markdown") or ""
    assert "张凯" in sz_ppv_md and "合成深圳历任主帅" in sz_ppv_md

    # search_evidence also folds origin_source_key duplicates
    ds_search = KnowledgeDataset(
        persons=[],
        bio_profiles={},
        organizations=_all_21_orgs(),
        roster_ledger=[],
        operational_checkpoint={},
        season_stats=[],
        game_logs=[],
        stories=[],
        registration_time_slices=[],
        coach_role_facets={},
        overseas_tenures=[],
        youth_tenures=[],
        coverage_ledger={},
        shenzhen_pilot_context={},
        evidence_docs=[
            {
                "source_id": "doc:orig-1",
                "title": "深圳力克广东首发战报",
                "published_at": "2026-12-09T22:00:00Z",
                "source_url": "https://media.req273.test/s/1",
                "origin_source_key": "orig-key-273-search",
                "visibility": "public_safe",
                "public_export_allowed": True,
                "paragraphs": ["深圳马可波罗力克广东东阳光收获连胜。"],
            },
            {
                "source_id": "doc:repost-2",
                "title": "转载：深圳力克广东首发战报",
                "published_at": "2026-12-09T22:20:00Z",
                "source_url": "https://media.req273.test/s/2",
                "origin_source_key": "orig-key-273-search",
                "visibility": "public_safe",
                "public_export_allowed": True,
                "paragraphs": ["转载：深圳马可波罗力克广东东阳光收获连胜。"],
            },
        ],
    )
    s_server = TieredKnowledgeMCPServer(ds_search)
    s_res = _rpc_call(s_server, "search_evidence", {"query": "深圳马可波罗力克广东"})
    s_matches = [m for m in (s_res.get("matches") or []) if m.get("origin_source_key") == "orig-key-273-search"]
    assert len(s_matches) == 1
    assert s_matches[0].get("corroborating_repost_count") == 1
    assert len(s_matches[0].get("repost_sources") or []) == 1


# ---------------------------------------------------------------------------
# T273-06 (ENG-273-E6): Version >= (2, 7, 3), 11-tool lock & line ceilings
# ---------------------------------------------------------------------------
def test_t273_06_e6_version_273_and_modularity_ceilings() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert _parse_version_tuple(pyproject["project"]["version"]) >= (2, 7, 3)
    assert _parse_version_tuple(cba_kb.__version__) >= (2, 7, 3)

    assert len(TIERED_TOOL_DEFINITIONS) == 11
    roster_origins = SRC_PKG / "mcp_domains" / "roster_and_origins.py"
    assert roster_origins.is_file(), "Missing mandatory submodule src/cba_kb/mcp_domains/roster_and_origins.py"

    for p in (SRC_PKG / "refresh_stages").glob("*.py"):
        assert len(p.read_text(encoding="utf-8").splitlines()) <= 1500, f"{p.name} exceeds 1500 lines"
        low = p.name.lower()
        assert not low.startswith("drive")
        assert not any(sub in low for sub in _T2_FORBIDDEN_SUBSTRINGS)

    for p in (SRC_PKG / "mcp_domains").glob("*.py"):
        assert len(p.read_text(encoding="utf-8").splitlines()) <= 1200, f"{p.name} exceeds 1200 lines"
        low = p.name.lower()
        assert not low.startswith("drive")
        assert not any(sub in low for sub in _T2_FORBIDDEN_SUBSTRINGS)

    assert len((SRC_PKG / "instance_refresh.py").read_text(encoding="utf-8").splitlines()) <= 250
    assert len((SRC_PKG / "mcp_tools.py").read_text(encoding="utf-8").splitlines()) <= 250
