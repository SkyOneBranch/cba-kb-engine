"""REQ-265-1 (v2.6.5-1) frozen acceptance tests for 4 live-portal regressions.

Targets (baseline main @ 1f421cae0712310d76ec062e2bfa0ae6af9ec87e):
1. Prevent false REGISTRATION_CONFLICT / 0-active wipeout when un-manifested
   history dirs carry unpacked shared_core.tar.gz or public=False copies.
2. Unify missing foreign roster fields to '—' and fill height_cm/birth_year
   from bio_m (including birth_date[:4]).
3. Never escape '<p class="deck">...</p>' into visible HTML brackets, and
   detect literal '<p class=' / '</p>' leakage in INV-14.
4. Preserve Shenzhen 郑永刚 2026-2027 club_appointed_role='总教练' and
   institutional discrepancy across team_staff_snapshots + shenzhen_pilot_context
   merges, and lock PRODUCTION_COUNTER_BASELINES floors.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
from pathlib import Path
from typing import Any, Dict, List

import pytest

from cba_kb.club_card_builder import build_club_panorama_card
from cba_kb.club_registry import _CLUB_SPECS
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_tools import KnowledgeDataset
from cba_kb.refresh_inputs import read_input, registration_projection, registration_rows
from cba_kb.semantic_invariants import PRODUCTION_COUNTER_BASELINES, run_semantic_invariants
from cba_kb.static_site_builder import _markdown_to_html


SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
SEASON_2526 = "2025-2026"
SEASON_2627 = "2026-2027"
SOURCE_URL_BASE = "https://records.req2651.test/official"
OWNER_AUTH = AuthContext("owner", "test-req265-1", "test:owner", True)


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


def _write_shared_core_tar(dest_dir: Path, members: Dict[str, bytes]) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, payload in members.items():
            info = tarfile.TarInfo(name=rel)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    (dest_dir / "shared_core.tar.gz").write_bytes(buf.getvalue())


def _domain_coverage_payload(ts: str) -> Dict[str, Any]:
    sources = {
        k: {"status": "SUCCEEDED", "stale": False, "last_attempt_at": ts, "last_success_at": ts}
        for k in ("domestic", "coaches", "notices", "national_games", "fiba_reports")
    }
    return {
        "schema": "cba-kb.domain-coverage.v1",
        "freshness": {"last_attempt_at": ts, "last_success_at": ts, "stale": False, "sources": sources},
    }


def _all_21_orgs() -> List[Dict[str, Any]]:
    return [
        {
            "organization_id": spec.organization_id,
            "canonical_name": spec.canonical_name,
            "short_name": spec.short_name,
            "aliases": list(dict.fromkeys([spec.canonical_name, spec.short_name, *spec.short_names])),
            "status": spec.status,
            "seasons": [SEASON_2526, SEASON_2627] if spec.status == "ACTIVE" else ["2017-2018", "2018-2019", "2019-2020"],
        }
        for spec in _CLUB_SPECS
    ]


def _init_seed(root: Path, *, observed_until: str = "2026-12-03") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": "seed-265-1",
            "observed_until": observed_until,
            "target_season": SEASON_2627,
            "schema_version": "2.6.5",
        },
    )
    _write_json(root / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(root / "person_registry.json", {"persons": []})
    _write_json(root / "person_bio_profiles.json", {"profiles": []})
    _write_json(root / "club_season_roster_ledger.json", {"records": []})
    _write_json(root / "registration_time_slices.json", {"records": []})
    _write_json(root / "staff_snapshots.json", {"records": []})
    _write_json(root / "story_records.json", {"records": []})
    return root


# ---------------------------------------------------------------------------
# Defect 1 & 3a: Un-manifested shared_core.tar.gz / public=False copy must NEVER
# trigger false REGISTRATION_CONFLICT wiping out all clubs' active counts & foreigns
# ---------------------------------------------------------------------------


def test_req265_1_no_false_registration_conflict_from_unmanifested_shared_core_or_history(tmp_path: Path) -> None:
    # Unit check 1: registration_rows on un-manifested dir must not expand shared_core.tar.gz
    unmanifested_hist = tmp_path / "hist_unmanifested"
    ev_u = _write_evidence(unmanifested_hist, "historical roster row evidence")
    roster_copy = [
        {
            "person_uid": "PERS-a265100000000001",
            "canonical_name": "合成国内甲",
            "organization_id": SZ_ORG,
            "registration_type": "DOMESTIC",
            "role": "PLAYER",
            "season": SEASON_2627,
            "status": "REGISTERED",
            "published_at": "2026-08-31T10:00:00+08:00",
            "effective_at": "2026-08-31T10:00:00+08:00",
            "source_url": f"{SOURCE_URL_BASE}/sz/dom",
            "raw_sha256": ev_u,
            "visibility": "public_safe",
            "rights": {"public_export_allowed": True},
        }
    ]
    _write_shared_core_tar(
        unmanifested_hist,
        {
            "registration_roster.jsonl": (json.dumps(roster_copy[0], ensure_ascii=False) + "\n").encode("utf-8"),
        },
    )
    q_hist = {"REGISTRATION_PUBLIC_RIGHTS_UNVERIFIED": 0, "REGISTRATION_CONFLICT": 0}
    hist_src = read_input(unmanifested_hist)
    assert hist_src.manifest_sha is None
    assert registration_rows(
        hist_src,
        {"PERS-a265100000000001": {"person_uid": "PERS-a265100000000001", "canonical_name": "合成国内甲"}},
        {SZ_ORG},
        q_hist,
    ) == []

    # Unit check 2: registration_projection prefers verified public=True over public=False when canonical_name matches
    base_fact = {
        "person_uid": "PERS-a265100000000001",
        "canonical_name": "合成国内甲",
        "organization_id": SZ_ORG,
        "registration_type": "DOMESTIC",
        "role": "PLAYER",
        "season": SEASON_2627,
        "status": "REGISTERED",
        "display_status": "注册完成",
        "status_code": "REGISTERED",
        "published_at": "2026-08-31T10:00:00+08:00",
        "effective_at": "2026-08-31T10:00:00+08:00",
        "source_priority": 100,
    }
    q_proj: Dict[str, int] = {"REGISTRATION_CONFLICT": 0, "STAFF_ASSERTION_REPLAY": 0}
    _, cur, blocked = registration_projection(
        [dict(base_fact, public=False)],
        [dict(base_fact, public=True)],
        [],
        [],
        "2026-12-04",
        q_proj,
    )
    assert q_proj["REGISTRATION_CONFLICT"] == 0
    assert not blocked
    assert len(cur) == 1 and next(iter(cur.values()))["public"] is True

    # End-to-end refresh with signed source + un-manifested shared_core history + all 4 SZ foreign players
    seed_dir = _init_seed(tmp_path / "seed_1", observed_until="2026-12-03")
    hist_staging = tmp_path / "hist_v264_staging"
    batch_dir = tmp_path / "batch_1"
    out_dir = tmp_path / "out_1"

    ev_reg = _write_evidence(batch_dir, "2026-2027 SZ domestic & 4 foreign official registrations")
    foreign_specs = [
        ("PERS-a265100000000002", "伊布·巴吉", "IBOU BADJI", "中锋"),
        ("PERS-a265100000000003", "马凯尔·约翰逊", "MARKELL JOHNSON", "后卫"),
        ("PERS-a265100000000004", "特奎维恩·史密斯", "TERQUAVION SMITH", "后卫"),
        ("PERS-a265100000000005", "贾巴里·帕克", "JABARI PARKER", "前锋"),
    ]
    persons = [
        {"person_uid": "PERS-a265100000000001", "canonical_name": "贺希宁", "entity_role": "PLAYER", "roles": ["PLAYER"], "current_club": "深圳马可波罗"},
        *[
            {"person_uid": u, "canonical_name": zh, "aliases": [en], "entity_role": "PLAYER", "roles": ["PLAYER"], "current_club": "深圳马可波罗"}
            for u, zh, en, _ in foreign_specs
        ],
    ]
    roster_rows = [
        {
            "person_uid": "PERS-a265100000000001",
            "canonical_name": "贺希宁",
            "organization_id": SZ_ORG,
            "registration_type": "DOMESTIC",
            "role": "PLAYER",
            "season": SEASON_2627,
            "status": "REGISTERED",
            "registration_status_raw": "注册完成",
            "contract_category": "D",
            "published_at": "2026-08-31T10:00:00+08:00",
            "effective_at": "2026-08-31T10:00:00+08:00",
            "source_url": f"{SOURCE_URL_BASE}/sz/2026-2027/dom",
            "raw_sha256": ev_reg,
            "visibility": "public_safe",
            "rights": {"public_export_allowed": True},
        },
        *[
            {
                "person_uid": u,
                "canonical_name": zh,
                "player_zh": zh,
                "player_en": en,
                "position": pos,
                "organization_id": SZ_ORG,
                "registration_type": "FOREIGN",
                "role": "PLAYER",
                "season": SEASON_2627,
                "status": "REGISTERED",
                "registration_status_raw": "注册在册",
                "published_at": "2026-12-03T10:00:00+08:00",
                "effective_at": "2026-12-03T10:00:00+08:00",
                "source_url": f"{SOURCE_URL_BASE}/sz/2026-2027/foreign",
                "raw_sha256": ev_reg,
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            }
            for u, zh, en, pos in foreign_specs
        ],
    ]

    # Put identical roster rows inside un-manifested history shared_core.tar.gz!
    _write_shared_core_tar(
        hist_staging,
        {
            "registration_roster.jsonl": "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in roster_rows).encode("utf-8"),
        },
    )

    _write_json(batch_dir / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(batch_dir / "person_registry.json", {"persons": persons})
    _write_json(batch_dir / "person_bio_profiles.json", {"profiles": []})
    _write_jsonl(batch_dir / "registration_roster.jsonl", roster_rows)
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-04T05:00:00Z"))
    _write_manifest(batch_dir)

    receipt = refresh_instance_shards(
        batch_dir,
        out_dir,
        history_dirs=[seed_dir, hist_staging],
        reject_synthetic_stubs=False,
        enforce_production_floors=False,
    )
    quarantined = receipt.get("input_rows_quarantined") or {}
    assert quarantined.get("REGISTRATION_CONFLICT", 0) == 0, f"False REGISTRATION_CONFLICT wipeout: {quarantined}"

    sz_html = (out_dir / "public_site" / "clubs" / SZ_ORG.lower() / "index.html").read_text(encoding="utf-8")
    for _, zh, en, _ in foreign_specs:
        assert zh in sz_html and en in sz_html, f"Missing SZ foreign player {zh}/{en} in club HTML"
    assert "当季在册</div><div class=\"signal-val\">5</div>" in sz_html

    ds = KnowledgeDataset.from_sharded_dir(out_dir / "shards")
    roster = ds.call_tool("get_club_roster", {"club": SZ_ORG, "season": SEASON_2627}, auth_context=OWNER_AUTH)
    assert len(roster["active_roster"]["foreign"]) == 4
    expected_floors = {
        "enabled_invariants": 15,
        "ppv_persons_count": 330,
        "html_persons_count": 400,
        "active_20_clubs_registered_total": 250,
        "total_club_hyperlinks": 7300,
        "coach_discrepancy_count": 1,
        "overseas_tenures_count": 22,
        "pages_with_lead_stats_summary": 300,
        "html_career_stats_persons": 300,
        "mcp_sharded_career_stats_persons": 300,
        "pre2025_bound_registration_rows": 1050,
        "bio_positions_count": 300,
        "bio_int_heights_count": 300,
    }
    for k_floor, v_floor in expected_floors.items():
        if k_floor == "enabled_invariants":
            assert (PRODUCTION_COUNTER_BASELINES.get(k_floor) or 0) >= v_floor, (k_floor, PRODUCTION_COUNTER_BASELINES.get(k_floor))
        else:
            assert PRODUCTION_COUNTER_BASELINES.get(k_floor) == v_floor, (k_floor, PRODUCTION_COUNTER_BASELINES.get(k_floor))


# ---------------------------------------------------------------------------
# Defect 3b: Foreign roster missing placeholders unified to '—' + bio_m fill
# ---------------------------------------------------------------------------


def test_req265_1_foreign_roster_em_dash_and_bio_birth_date_height_fill() -> None:
    card = build_club_panorama_card(
        "深圳新世纪",
        seasons=[SEASON_2627],
        organization_profile={"organization_id": SZ_ORG, "canonical_name": "深圳新世纪烈豹篮球俱乐部", "short_name": "深圳", "status": "ACTIVE"},
        master_rows=[],
        foreign_rows=[
            {
                "record_key": "FOR-2651-1",
                "person_uid": "PERS-a265100000000006",
                "player_zh": "伊布·巴吉",
                "player_en": "IBOU BADJI",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "registration_status": "REGISTERED",
                "source_url": f"{SOURCE_URL_BASE}/sz/for-bio",
            }
        ],
        person_bio_profiles={
            "profiles": [
                {
                    "person_uid": "PERS-a265100000000006",
                    "canonical_name": "伊布·巴吉",
                    "height_cm": "211cm",
                    "birth_date": "2002-10-13",
                }
            ]
        },
        card_style="wiki_v241",
    )
    md = card["markdown"]
    assert "| 伊布·巴吉 | IBOU BADJI | — | — | — | 211cm | 2002 |" in md, (
        f"Expected unified '—' + bio height/birth_date fill in foreign table:\n{md}"
    )
    assert "| - |" not in md


# ---------------------------------------------------------------------------
# Defect 2: Escaped '<p class="deck">' must never appear in HTML + INV-14 guard
# ---------------------------------------------------------------------------


def test_req265_1_club_deck_never_escaped_and_inv14_catches_literal_p_tags(tmp_path: Path) -> None:
    standalone_html = _markdown_to_html("# 深圳马可波罗\n\n<p class=\"deck\">深圳马可波罗导语文本</p>\n\n## 俱乐部概况\n")
    assert '&lt;p class=&quot;deck&quot;&gt;' not in standalone_html
    assert '<p class="deck">深圳马可波罗导语文本</p>' in standalone_html

    seed_dir = _init_seed(tmp_path / "seed_2", observed_until="2026-12-03")
    batch_dir = tmp_path / "batch_2"
    out_dir = tmp_path / "out_2"
    ev_reg = _write_evidence(batch_dir, "deck check evidence")
    _write_json(batch_dir / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(
        batch_dir / "person_registry.json",
        {"persons": [{"person_uid": "PERS-a265100000000007", "canonical_name": "贺希宁", "entity_role": "PLAYER", "roles": ["PLAYER"], "current_club": "深圳马可波罗"}]},
    )
    _write_json(batch_dir / "person_bio_profiles.json", {"profiles": []})
    _write_jsonl(
        batch_dir / "registration_roster.jsonl",
        [
            {
                "person_uid": "PERS-a265100000000007",
                "canonical_name": "贺希宁",
                "organization_id": SZ_ORG,
                "registration_type": "DOMESTIC",
                "role": "PLAYER",
                "season": SEASON_2627,
                "status": "REGISTERED",
                "published_at": "2026-08-31T10:00:00+08:00",
                "effective_at": "2026-08-31T10:00:00+08:00",
                "source_url": f"{SOURCE_URL_BASE}/sz/deck",
                "raw_sha256": ev_reg,
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            }
        ],
    )
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-04T05:00:00Z"))
    _write_manifest(batch_dir)

    refresh_instance_shards(
        batch_dir,
        out_dir,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        enforce_production_floors=False,
    )
    sz_html = (out_dir / "public_site" / "clubs" / SZ_ORG.lower() / "index.html").read_text(encoding="utf-8")
    assert '&lt;p class=' not in sz_html and '&lt;/p&gt;' not in sz_html
    assert sz_html.count('<p class="deck">') == 1

    # Negative tamper test: injecting '&lt;p class=&quot;deck&quot;&gt;' must fail INV-14
    club_index = out_dir / "public_site" / "clubs" / SZ_ORG.lower() / "index.html"
    club_index.write_text(
        sz_html.replace("</header>", '</header><p>&lt;p class=&quot;deck&quot;&gt;leak&lt;/p&gt;'),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="INV-14"):
        run_semantic_invariants(out_dir, fail_closed=True)

    # Restore & test '&lt;div&gt;', '&lt;span&gt;', body '<p class="deck">', and index '当季在册 0 人'
    club_index.write_text(
        sz_html.replace("</header>", "</header><p>&lt;div&gt;leak&lt;/div&gt;</p>"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="INV-14"):
        run_semantic_invariants(out_dir, fail_closed=True)

    club_index.write_text(
        sz_html.replace("</header>", "</header><p>&lt;div class=&quot;x&quot;&gt;leak</p>"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="INV-14"):
        run_semantic_invariants(out_dir, fail_closed=True)

    club_index.write_text(
        sz_html.replace("</header>", "</header><p>&lt;span&gt;leak&lt;/span&gt;</p>"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="INV-14"):
        run_semantic_invariants(out_dir, fail_closed=True)

    club_index.write_text(
        sz_html.replace("</header>", '</header><p class="deck">body leak</p>'),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="INV-14"):
        run_semantic_invariants(out_dir, fail_closed=True)

    club_index.write_text(
        sz_html.replace("</header>", "</header><p class='deck'>single-quote leak</p>"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="INV-14"):
        run_semantic_invariants(out_dir, fail_closed=True)

    club_index.write_text(sz_html, encoding="utf-8")

    # Root index checks: Bayi historical dissolved label & active zero-roster guard in INV-14
    root_index = out_dir / "public_site" / "index.html"
    root_html = root_index.read_text(encoding="utf-8")
    assert "历史解散球队 · 历年在档" in root_html
    assert 'clubs/org-cba-bayi/index.html' in root_html
    assert 'org-cba-bayi/index.html">八一富邦</a>（当季在册 0 人）' not in root_html
    assert re.search(r'clubs/org-cba-shenzhen/index\.html">[^<]+</a>（当季在册 1 人）', root_html)

    tampered_root = re.sub(
        r'(href="clubs/org-cba-shenzhen/index\.html">[^<]+</a>)（当季在册 \d+ 人）',
        r"\1（当季在册 0 人）",
        root_html,
    )
    assert "当季在册 0 人" in tampered_root
    root_index.write_text(tampered_root, encoding="utf-8")
    with pytest.raises(ValueError, match="INV-14"):
        run_semantic_invariants(out_dir, fail_closed=True)


def test_req265_1_foreign_roster_cross_season_inheritance() -> None:
    card = build_club_panorama_card(
        "深圳新世纪",
        seasons=[SEASON_2526, SEASON_2627],
        organization_profile={"organization_id": SZ_ORG, "canonical_name": "深圳新世纪烈豹篮球俱乐部", "short_name": "深圳", "status": "ACTIVE"},
        master_rows=[],
        foreign_rows=[
            {
                "record_key": "FOR-2526-PARK",
                "person_uid": "PERS-a265100000000010",
                "player_zh": "贾巴里·帕克",
                "player_en": "JABARI PARKER",
                "position": "前锋",
                "jersey_number": "1",
                "nationality": "美国",
                "height_cm": 203,
                "birth_year": 1995,
                "organization_id": GD_ORG,
                "season": SEASON_2526,
                "registration_status": "REGISTERED",
                "source_url": f"{SOURCE_URL_BASE}/gd/for-2526",
            },
            {
                "record_key": "FOR-2627-PARK",
                "person_uid": "PERS-a265100000000010",
                "player_zh": "贾巴里·帕克",
                "player_en": "JABARI PARKER",
                "position": "-",
                "jersey_number": "",
                "height_cm": "-",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "registration_status": "REGISTERED",
                "source_url": f"{SOURCE_URL_BASE}/sz/for-2627",
            },
        ],
        person_bio_profiles={"profiles": []},
        card_style="wiki_v241",
    )
    md = card["markdown"]
    assert "| 贾巴里·帕克 | JABARI PARKER | 前锋 | 1 | 美国 | 203cm | 1995 |" in md, md


# ---------------------------------------------------------------------------
# Defect 4: Preserve Zheng Yonggang 2026-2027 club_appointed_role='总教练' & floor
# ---------------------------------------------------------------------------


def test_req265_1_zheng_yonggang_club_appointed_general_coach_preserved(tmp_path: Path) -> None:
    # Card builder complementary-facet merge test (split league vs club dicts for same coach+season)
    split_card = build_club_panorama_card(
        "深圳新世纪",
        seasons=[SEASON_2627],
        organization_profile={"organization_id": SZ_ORG, "canonical_name": "深圳新世纪烈豹篮球俱乐部", "short_name": "深圳", "status": "ACTIVE"},
        master_rows=[],
        foreign_rows=[],
        coach_role_facets=[
            {
                "person_uid": "PERS-a265100000000008",
                "person_name": "郑永刚",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "league_listed_role": "助理教练",
            },
            {
                "person_uid": "PERS-a265100000000008",
                "person_name": "郑永刚",
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "club_appointed_role": "总教练",
                "has_institutional_discrepancy": True,
                "discrepancy_code": "LEAGUE_VS_CLUB_ROLE_DISCREPANCY",
                "discrepancy_explanation": "League registration lists role as 助理教练, whereas club appointment lists role as 总教练.",
            },
        ],
        card_style="wiki_v241",
    )
    split_md = split_card["markdown"]
    assert "联赛注册 `助理教练`｜俱乐部任命 `总教练`" in split_md, split_md
    assert "制度口径差异" in split_md, split_md

    # Full refresh test: source team_staff_snapshots (助理教练) + history shenzhen_pilot_context (总教练)
    seed_dir = _init_seed(tmp_path / "seed_4", observed_until="2026-12-03")
    _write_json(
        seed_dir / "shenzhen_pilot_context.json",
        {
            "organization_id": SZ_ORG,
            "coach_role_facets": [
                {
                    "person_uid": "PERS-a265100000000008",
                    "person_name": "郑永刚",
                    "organization_id": SZ_ORG,
                    "season": SEASON_2627,
                    "league_listed_role": "助理教练",
                    "club_appointed_role": "总教练",
                    "gameday_acting_role": "OBSERVED_EMPTY",
                    "has_institutional_discrepancy": True,
                    "discrepancy_code": "LEAGUE_VS_CLUB_ROLE_DISCREPANCY",
                    "discrepancy_explanation": (
                        "League registration lists role as 助理教练, whereas club appointment lists role as 总教练; "
                        "this reflects the institutional governance distinction between league-registered coaching qualification slots and club-appointed operational duties."
                    ),
                }
            ],
        },
    )

    batch_dir = tmp_path / "batch_4"
    out_dir = tmp_path / "out_4"
    ev_staff = _write_evidence(batch_dir, "2026-2027 SZ coaching staff snapshot")
    _write_json(batch_dir / "organization_profiles.json", {"organizations": _all_21_orgs()})
    _write_json(
        batch_dir / "person_registry.json",
        {
            "persons": [
                {"person_uid": "PERS-a265100000000008", "canonical_name": "郑永刚", "entity_role": "COACH", "roles": ["COACH"], "current_club": "深圳马可波罗"},
                {"person_uid": "PERS-a265100000000009", "canonical_name": "贺希宁", "entity_role": "PLAYER", "roles": ["PLAYER"], "current_club": "深圳马可波罗"},
            ]
        },
    )
    _write_json(batch_dir / "person_bio_profiles.json", {"profiles": []})
    _write_jsonl(
        batch_dir / "registration_roster.jsonl",
        [
            {
                "person_uid": "PERS-a265100000000009",
                "canonical_name": "贺希宁",
                "organization_id": SZ_ORG,
                "registration_type": "DOMESTIC",
                "role": "PLAYER",
                "season": SEASON_2627,
                "status": "REGISTERED",
                "published_at": "2026-08-31T10:00:00+08:00",
                "effective_at": "2026-08-31T10:00:00+08:00",
                "source_url": f"{SOURCE_URL_BASE}/sz/pl1",
                "raw_sha256": ev_staff,
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
            {
                "person_uid": "PERS-a265100000000008",
                "canonical_name": "郑永刚",
                "organization_id": SZ_ORG,
                "registration_type": "STAFF",
                "role": "ASSISTANT_COACH",
                "season": SEASON_2627,
                "status": "REGISTERED",
                "published_at": "2026-08-31T10:00:00+08:00",
                "effective_at": "2026-08-31T10:00:00+08:00",
                "source_url": f"{SOURCE_URL_BASE}/sz/staff",
                "raw_sha256": ev_staff,
                "visibility": "public_safe",
                "rights": {"public_export_allowed": True},
            },
        ],
    )
    _write_jsonl(
        batch_dir / "team_staff_snapshots.jsonl",
        [
            {
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "person_uid": "PERS-a265100000000008",
                "person_name": "郑永刚",
                "role": "ASSISTANT_COACH",
                "listed_role_raw": "助理教练",
                "source_url": f"{SOURCE_URL_BASE}/sz/staff-snap",
            }
        ],
    )
    _write_json(batch_dir / "domain_coverage.json", _domain_coverage_payload("2026-12-04T05:00:00Z"))
    _write_manifest(batch_dir)

    refresh_instance_shards(
        batch_dir,
        out_dir,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
        enforce_production_floors=False,
    )
    inv = json.loads((out_dir / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert inv["counter_metrics"]["coach_discrepancy_count"] >= 1
    sz_html = (out_dir / "public_site" / "clubs" / SZ_ORG.lower() / "index.html").read_text(encoding="utf-8")
    plain_sz = re.sub(r"<[^>]+>|`", " ", sz_html)
    plain_sz = re.sub(r"\s+", " ", plain_sz)
    assert "俱乐部任命 总教练" in plain_sz, "Missing '俱乐部任命 总教练' in rendered SZ HTML"
    assert "制度口径差异" in plain_sz, "Missing institutional discrepancy explanation in rendered SZ HTML"
    assert PRODUCTION_COUNTER_BASELINES.get("coach_discrepancy_count") == 1


def test_req265_1_apply_staff_projection_never_coalesces_distinct_confirmed_uids(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from cba_kb.instance_refresh import _apply_staff_projection

    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    _write_json(
        staging / "coach_role_facets.json",
        {
            "clubs": {
                SZ_ORG: {
                    "staff": [
                        {
                            "person_uid": "PERS-a265100000000101",
                            "person_name": "同名教练",
                            "organization_id": SZ_ORG,
                            "season": SEASON_2627,
                            "league_listed_role": "助理教练",
                            "club_appointed_role": "总教练",
                            "has_institutional_discrepancy": True,
                            "discrepancy_code": "LEAGUE_VS_CLUB_ROLE_DISCREPANCY",
                        }
                    ]
                }
            }
        },
    )
    _apply_staff_projection(
        staging,
        _all_21_orgs(),
        [
            {
                "organization_id": SZ_ORG,
                "season": SEASON_2627,
                "person_uid": "PERS-a265100000000102",
                "person_name": "同名教练",
                "role": "ASSISTANT_COACH",
                "listed_role_raw": "助理教练",
                "source_url": f"{SOURCE_URL_BASE}/sz/distinct-uid",
            }
        ],
        extra_inputs=(SimpleNamespace(files={}),),
    )
    out_facets = json.loads((staging / "coach_role_facets.json").read_text(encoding="utf-8"))
    sz_staff = out_facets["clubs"][SZ_ORG]["staff"]
    assert len(sz_staff) == 2
    by_uid = {row["person_uid"]: row for row in sz_staff}
    assert by_uid["PERS-a265100000000101"]["club_appointed_role"] == "总教练"
    assert by_uid["PERS-a265100000000101"]["has_institutional_discrepancy"] is True
    assert str(by_uid["PERS-a265100000000102"].get("club_appointed_role") or "") in ("", "OBSERVED_EMPTY")
    assert not by_uid["PERS-a265100000000102"].get("has_institutional_discrepancy")
