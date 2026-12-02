"""REQ-261-1 (v2.6.1-1) Stage A frozen T1 acceptance tests (pure synthetic, cleanroom).

Covers v0.7.9 handoff wiring:
- AC-261-1-P1: ClubRegistry direct intake of `pinyin_lookup.json["clubs"]`, syllable-derived
  homophone typo correction, strict/search isolation, and multi-org collision AMBIGUOUS guard.
- AC-261-1-P2: KnowledgeDataset person search via `pinyin_lookup.json["persons"]` (full_pinyin,
  initials, homophones) with correction_notice and multi-PERS-* collision AMBIGUOUS guard +
  club_hint disambiguation.
- AC-261-1-F1: Exact `domain_coverage.json["freshness"]["sources"]` key mapping (`domestic` not
  `domestic_registration`), top-level OK/non-stale on healthy core 3 domains, honest per-domain
  `club_injuries` FAILED/stale exposure.
- AC-261-1-F2: Graceful backward-compatible fallback when `domain_coverage.json` and
  `pinyin_lookup.json` are absent (`v0.7.8` snapshots).
- AC-261-1-K1: Sharded `operational_checkpoint.json` & `tool_kb_status` backfill (`release_id`,
  `code_commit`, `observed_until`, `freshness.domains`).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from cba_kb.club_registry import ClubRegistry
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_tools import KnowledgeDataset

GD_ORG = "ORG-CBA-GUANGDONG"
SZ_ORG = "ORG-CBA-SHENZHEN"
BJ_ORG = "ORG-CBA-BEIJING"
BK_ORG = "ORG-CBA-BEIKONG"
LN_ORG = "ORG-CBA-LIAONING"
GS_ORG = "ORG-CBA-GUANGSHA"
BAYI_ORG = "ORG-CBA-BAYI"
NB_ORG = "ORG-CBA-NINGBO"

SEASON_2627 = "2026-2027"
PUBLIC_AUTH = AuthContext("public", "test", "test:public", True)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _write_evidence(batch: Path, text: str) -> str:
    blob = text.encode("utf-8")
    digest = hashlib.sha256(blob).hexdigest()
    ev = batch / "evidence" / f"{digest}.txt"
    ev.parent.mkdir(parents=True, exist_ok=True)
    ev.write_bytes(blob)
    return digest


def _write_manifest(batch: Path) -> None:
    files_sha = {
        p.relative_to(batch).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(batch.rglob("*"))
        if p.is_file() and p.name != "manifest.json"
    }
    _write_json(
        batch / "manifest.json",
        {
            "contract_version": "0.2.0",
            "batch_id": batch.name,
            "files_sha256": files_sha,
        },
    )


def _init_seed(root: Path, release_id: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "operational_checkpoint.json",
        {
            "release_id": release_id,
            "code_commit": "be2f627fc84f99d357666cf0be6515be23215288",
            "observed_until": "2026-12-02",
            "schema_version": "2.6.1",
        },
    )
    _write_json(
        root / "organization_profiles.json",
        {
            "organizations": [
                {"organization_id": GD_ORG, "canonical_name": "广东东阳光", "short_name": "广东", "aliases": ["广东宏远"], "seasons": [SEASON_2627]},
                {"organization_id": SZ_ORG, "canonical_name": "深圳马可波罗", "short_name": "深圳", "aliases": ["深圳新世纪", "深圳烈豹"], "seasons": [SEASON_2627]},
                {"organization_id": BJ_ORG, "canonical_name": "北京北汽", "short_name": "北京首钢", "aliases": ["首钢"], "seasons": [SEASON_2627]},
                {"organization_id": BK_ORG, "canonical_name": "北京控股", "short_name": "北控", "aliases": ["北京北控"], "seasons": [SEASON_2627]},
                {"organization_id": LN_ORG, "canonical_name": "辽宁本钢", "short_name": "辽宁", "aliases": ["辽篮"], "seasons": [SEASON_2627]},
                {"organization_id": NB_ORG, "canonical_name": "宁波富邦", "short_name": "宁波", "aliases": [], "seasons": [SEASON_2627]},
                {"organization_id": BAYI_ORG, "canonical_name": "八一富邦", "short_name": "八一", "aliases": [], "status": "HISTORICAL_DISSOLVED", "seasons": ["2018-2019"]},
            ]
        },
    )
    _write_json(root / "person_registry.json", {"persons": []})
    _write_json(root / "person_bio_profiles.json", {"profiles": []})
    _write_json(root / "social_profiles.json", {"profiles": []})
    _write_json(root / "career_stats.json", {"season_stats": [], "game_logs": []})
    for fn in (
        "club_season_roster_ledger.json",
        "registration_time_slices.json",
        "staff_snapshots.json",
        "story_records.json",
        "social_posts.json",
        "overseas_tenures.json",
        "youth_national_tenures.json",
        "coverage_ledger.json",
        "coach_role_facets.json",
    ):
        _write_json(root / fn, {"records": []})
    return root


def _synthetic_pinyin_lookup() -> dict:
    """Pure synthetic payload matching exact `cba-kb.pinyin-lookup.v1` schema."""
    return {
        "schema": "cba-kb.pinyin-lookup.v1",
        "clubs": {
            "深圳烈豹": {
                "full_pinyin": "shenzhenliebao",
                "initials": "szlb",
                "syllables": ["shen", "zhen", "lie", "bao"],
            },
            "辽宁飞豹": {
                "full_pinyin": "liaoningfeibao",
                "initials": "lnfb",
                "syllables": ["liao", "ning", "fei", "bao"],
            },
            "广东东阳光": {
                "full_pinyin": "guangdongdongyangguang",
                "initials": "gddyg",
                "syllables": ["guang", "dong", "dong", "yang", "guang"],
            },
            # Intentional collision across two distinct clubs (same initials `fbclub` / full_pinyin `fubangdui`)
            "宁波富邦": {
                "full_pinyin": "fubangdui",
                "initials": "fbd",
                "syllables": ["ning", "bo", "fu", "bang"],
            },
            "八一富邦": {
                "full_pinyin": "fubangdui",
                "initials": "fbd",
                "syllables": ["ba", "yi", "fu", "bang"],
            },
        },
        "persons": {
            "贺希宁": {
                "full_pinyin": "hexining",
                "initials": "hxn",
                "syllables": ["he", "xi", "ning"],
            },
            "刘伟": {
                "full_pinyin": "liuwei",
                "initials": "lw",
                "syllables": ["liu", "wei"],
            },
            "刘威": {
                "full_pinyin": "liuwei",
                "initials": "lw",
                "syllables": ["liu", "wei"],
            },
            # Extra syllable providers so char->pinyin map knows `西`->`xi`, `飞`->`fei`, `非`->`fei`, `保`->`bao`
            "林西保": {
                "full_pinyin": "linxibao",
                "initials": "lxb",
                "syllables": ["lin", "xi", "bao"],
            },
            "张非": {
                "full_pinyin": "zhangfei",
                "initials": "zf",
                "syllables": ["zhang", "fei"],
            },
        },
        "stats": {"clubs": 5, "persons": 5},
    }


def _synthetic_domain_coverage() -> dict:
    """Synthetic `domain_coverage.json` matching exact v0.7.9 freshness.sources contract."""
    return {
        "schema": "cba-kb.domain-coverage.v1",
        "contract_version": "0.7.9",
        "freshness": {
            "last_attempt_at": "2026-12-02T11:21:19Z",
            "last_success_at": "2026-12-02T11:21:19Z",
            "hours_since_last_success": 0.1,
            "stale": False,
            "stale_warn_hours": 48,
            "stale_critical_hours": 168,
            "warning": None,
            "sources": {
                "domestic": {"status": "SUCCEEDED", "stale": False, "last_success_at": "2026-12-02T11:21:19Z"},
                "domestic_registration": {"status": "UNKNOWN", "stale": True, "last_success_at": None},
                "coaches": {"status": "SUCCEEDED", "stale": False, "last_success_at": "2026-12-02T11:21:19Z"},
                "notices": {"status": "SUCCEEDED", "stale": False, "last_success_at": "2026-12-02T11:21:19Z"},
                "national_games": {"status": "SUCCEEDED", "stale": False, "last_success_at": "2026-12-02T11:21:19Z"},
                "fiba_reports": {"status": "SUCCEEDED", "stale": False, "last_success_at": "2026-12-02T11:21:19Z"},
                "club_injuries": {"status": "FAILED", "stale": True, "last_success_at": None},
            },
        },
    }


# ---------------------------------------------------------------------------
# AC-261-1-P1: ClubRegistry direct intake of pinyin_lookup.json + homophone + AMBIGUOUS
# ---------------------------------------------------------------------------


def test_ac261_1_p1_club_registry_v079_pinyin_lookup_homophone_and_collision(tmp_path: Path) -> None:
    """ClubRegistry loads cba-kb.pinyin-lookup.v1, supports syllable homophones, keeps strict clean, refuses collisions."""
    pl_path = tmp_path / "pinyin_lookup.json"
    _write_json(pl_path, _synthetic_pinyin_lookup())

    reg = ClubRegistry(pinyin_lookup_path=pl_path)

    # 1. Full pinyin & initials from pinyin_lookup.json["clubs"]
    res_init = reg.resolve_search("lnfb")
    assert res_init.status == "RESOLVED" and res_init.organization_id == LN_ORG
    assert res_init.correction_notice

    # 2. Syllable-derived Chinese homophone NOT in hardcoded typo table: `辽宁非保` -> `liaoningfeibao` -> ORG-CBA-LIAONING
    res_homo = reg.resolve_search("辽宁非保")
    assert res_homo.status == "RESOLVED" and res_homo.organization_id == LN_ORG, (
        f"Expected syllable-derived homophone '辽宁非保' to resolve to {LN_ORG}, got {res_homo}"
    )
    assert res_homo.correction_notice

    # 3. Existing typo `深圳猎豹` still resolves in search mode with notice
    res_sz = reg.resolve_search("深圳猎豹")
    assert res_sz.status == "RESOLVED" and res_sz.organization_id == SZ_ORG
    assert res_sz.correction_notice

    # 4. Strict mode MUST refuse pinyin and homophone typos
    assert reg.resolve_strict("lnfb").status == "UNRESOLVED"
    assert reg.resolve_strict("辽宁非保").status == "UNRESOLVED"
    assert reg.resolve_strict("深圳猎豹").status == "UNRESOLVED"

    # 5. Multi-org collision (`fubangdui` / `fbd` shared by ORG-CBA-NINGBO & ORG-CBA-BAYI) MUST return AMBIGUOUS
    for colliding_q in ("fubangdui", "fbd"):
        res_col = reg.resolve_search(colliding_q)
        assert res_col.status == "AMBIGUOUS", (
            f"Colliding club pinyin {colliding_q!r} must return AMBIGUOUS, got {res_col}"
        )
        cand_ids = {c.organization_id for c in res_col.candidates}
        assert {NB_ORG, BAYI_ORG}.issubset(cand_ids)


# ---------------------------------------------------------------------------
# AC-261-1-P2: MCP person pinyin / initials / homophone search & collision guard
# ---------------------------------------------------------------------------


def test_ac261_1_p2_mcp_person_pinyin_homophone_and_collision_guard(tmp_path: Path) -> None:
    """KnowledgeDataset resolves unique person pinyin/initials/homophones and refuses colliding keys without club_hint."""
    seed = _init_seed(tmp_path / "seed_p2", "v2.6.1-1-p2")
    batch = tmp_path / "batch_p2"
    out = tmp_path / "out_p2"
    _write_evidence(batch, "p2 person pinyin evidence")

    uid_hxn = "PERS-a26110000001"
    uid_lw1 = "PERS-a26110000002"
    uid_lw2 = "PERS-a26110000003"
    _write_json(
        seed / "person_registry.json",
        {
            "persons": [
                {
                    "person_uid": uid_hxn,
                    "canonical_name": "贺希宁",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "深圳马可波罗",
                    "current_organization_id": SZ_ORG,
                },
                {
                    "person_uid": uid_lw1,
                    "canonical_name": "刘伟",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "广东东阳光",
                    "current_organization_id": GD_ORG,
                },
                {
                    "person_uid": uid_lw2,
                    "canonical_name": "刘威",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "current_club": "辽宁本钢",
                    "current_organization_id": LN_ORG,
                },
            ]
        },
    )
    _write_jsonl(batch / "registration_roster.jsonl", [])
    _write_json(batch / "pinyin_lookup.json", _synthetic_pinyin_lookup())
    _write_manifest(batch)

    refresh_instance_shards(batch, out, history_dirs=[seed], reject_synthetic_stubs=False)
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")

    # 1. Unique initials `hxn`, full_pinyin `hexining`, and homophone `贺西宁` -> RESOLVED + correction_notice
    for q in ("hxn", "hexining", "贺西宁"):
        res = ds.tool_resolve_entity({"query": q, "entity_kind": "person"}, PUBLIC_AUTH)
        assert res.get("status") == "RESOLVED" and res.get("entity_id") == uid_hxn, (
            f"Expected person query {q!r} to resolve to {uid_hxn}, got {res}"
        )
        assert res.get("correction_notice"), f"Expected correction_notice for {q!r}, got {res}"

    # 2. tool_get_person_dossier also supports pinyin/homophone and propagates correction_notice
    dos = ds.tool_get_person_dossier({"name": "hxn"}, PUBLIC_AUTH)
    assert dos.get("status") == "FOUND" and dos.get("person_uid") == uid_hxn
    assert dos.get("correction_notice"), f"Expected correction_notice on dossier for 'hxn', got {dos}"

    # 3. Colliding initials `lw` and full_pinyin `liuwei` without club_hint MUST return AMBIGUOUS
    for col_q in ("lw", "liuwei"):
        res_amb = ds.tool_resolve_entity({"query": col_q, "entity_kind": "person"}, PUBLIC_AUTH)
        assert res_amb.get("status") == "AMBIGUOUS", f"Colliding person key {col_q!r} must be AMBIGUOUS, got {res_amb}"
        assert res_amb.get("clarification_needed") is True
        m_ids = {m.get("entity_id") for m in res_amb.get("matches", [])}
        assert {uid_lw1, uid_lw2}.issubset(m_ids)

    # 4. Colliding key WITH matching club_hint disambiguates cleanly to RESOLVED
    res_disamb = ds.tool_resolve_entity({"query": "lw", "entity_kind": "person", "club_hint": "辽宁"}, PUBLIC_AUTH)
    assert res_disamb.get("status") == "RESOLVED" and res_disamb.get("entity_id") == uid_lw2


# ---------------------------------------------------------------------------
# AC-261-1-F1 & AC-261-1-K1: domain_coverage.json freshness mapping & kb_status backfill
# ---------------------------------------------------------------------------


def test_ac261_1_f1_and_k1_domain_coverage_freshness_and_kb_status_backfill(tmp_path: Path) -> None:
    """domain_coverage.json maps `domestic` (not `domestic_registration`), keeps top OK, exposes club_injuries FAILED, and backfills kb_status."""
    seed = _init_seed(tmp_path / "seed_f1", "v2.6.1-1-release")
    batch = tmp_path / "batch_f1"
    out = tmp_path / "out_f1"
    _write_evidence(batch, "f1 freshness evidence")
    _write_jsonl(batch / "registration_roster.jsonl", [])
    _write_json(batch / "domain_coverage.json", _synthetic_domain_coverage())
    _write_json(batch / "pinyin_lookup.json", _synthetic_pinyin_lookup())
    _write_manifest(batch)

    refresh_instance_shards(batch, out, history_dirs=[seed], reject_synthetic_stubs=False)

    # 1. PublishedProjectionView freshness reflects exact domain mapping
    ppv = json.loads((out / "published_projection_view.json").read_text(encoding="utf-8"))
    fr = ppv.get("freshness") or {}
    assert fr.get("source_health") == "OK", f"Expected top-level source_health='OK', got {fr}"
    assert fr.get("is_stale") is False, f"Expected top-level is_stale=False, got {fr}"
    domains = fr.get("domains") or {}
    assert (domains.get("domestic") or {}).get("status") == "SUCCEEDED"
    assert (domains.get("domestic") or {}).get("stale") is False
    assert (domains.get("coaches") or {}).get("status") == "SUCCEEDED"
    assert (domains.get("notices") or {}).get("status") == "SUCCEEDED"
    assert (domains.get("club_injuries") or {}).get("status") == "FAILED"
    assert (domains.get("club_injuries") or {}).get("stale") is True

    # 2. Sharded KnowledgeDataset tool_kb_status backfills real metadata + freshness.domains
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    kb = ds.tool_kb_status({}, PUBLIC_AUTH)
    assert kb.get("release_id") and kb.get("release_id") != "unknown", f"kb_status release_id not backfilled: {kb}"
    assert kb.get("code_commit") and kb.get("code_commit") != "unknown", f"kb_status code_commit not backfilled: {kb}"
    assert kb.get("observed_until") and kb.get("observed_until") != "unknown", f"kb_status observed_until not backfilled: {kb}"
    kb_fr = kb.get("freshness") or {}
    assert kb_fr.get("source_health") == "OK"
    assert kb_fr.get("is_stale") is False
    assert (kb_fr.get("domains") or {}).get("domestic", {}).get("status") == "SUCCEEDED"
    assert (kb_fr.get("domains") or {}).get("club_injuries", {}).get("status") == "FAILED"


# ---------------------------------------------------------------------------
# AC-261-1-F2: Graceful backward-compatible fallback on v0.7.8 snapshots
# ---------------------------------------------------------------------------


def test_ac261_1_f2_graceful_fallback_without_v079_files(tmp_path: Path) -> None:
    """When domain_coverage.json and pinyin_lookup.json are absent (v0.7.8), engine falls back cleanly with 0 errors."""
    seed = _init_seed(tmp_path / "seed_f2", "v2.6.1-1-v078-fallback")
    batch = tmp_path / "batch_f2"
    out = tmp_path / "out_f2"
    _write_evidence(batch, "f2 v078 fallback evidence")
    _write_jsonl(batch / "registration_roster.jsonl", [])
    _write_jsonl(
        batch / "runs.jsonl",
        [{"batch_id": batch.name, "checked_at": "2026-12-01T08:00:00Z", "downstream_status": "OK"}],
    )
    _write_manifest(batch)

    refresh_instance_shards(batch, out, history_dirs=[seed], reject_synthetic_stubs=False)
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")

    # Built-in static pinyin/typo still works
    res = ds.tool_resolve_entity({"query": "深圳猎豹", "entity_kind": "organization"}, PUBLIC_AUTH)
    assert res.get("status") == "RESOLVED" and res.get("entity_id") == SZ_ORG

    # kb_status still backfills checkpoint & runs.jsonl freshness cleanly
    kb = ds.tool_kb_status({}, PUBLIC_AUTH)
    assert kb.get("release_id") and kb.get("release_id") != "unknown"
    assert kb.get("observed_until") and kb.get("observed_until") != "unknown"
    assert (kb.get("freshness") or {}).get("as_of") == "2026-12-01"
