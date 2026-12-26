"""Round 1 independent audit remediation acceptance tests for REQ-295 (v2.9.5).

Covers P1-1..P1-5 + defense-in-depth hardening:
- P1-1: Fail-closed metric_coverage_bounds validation (missing, truncated to_season, late start, partial/malformed).
- P1-2: Malformed JSON field types in history_manifest.json gracefully degrade to CORRUPT without TypeError.
- P1-3: Same-day causal pre-game cutoff compares tipoff/scheduled timestamps (missing timestamps fail-closed).
- P1-4: WAL-mode SQLite databases (header or sidecars) are blocked pre-connect with zero -wal/-shm creation;
        URL-reserved characters (?/#) in snapshot paths work via immutable percent-encoded file URI.
- P1-5: Incremental hot-only updates in build_materialized_analytics reuse historical_archive without scanning cold tables.
- Hardening: order-independent curated_person_links poisoning & cold visibility/public_export_allowed filtering.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import cba_kb
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.franchise_h2h_and_records import (
    compute_franchise_leaderboard_chase,
    compute_historical_h2h_summary,
)
from cba_kb.refresh_stages.historical_mount_bridge import (
    HISTORICAL_PROJECTION_VERSION,
    build_historical_archive_projection,
    open_history_sqlite_ro,
    probe_approved_history_mount,
)
from cba_kb.refresh_stages.materialized_views import build_materialized_analytics

SZ_ORG = "ORG-CBA-SHENZHEN"
GD_ORG = "ORG-CBA-GUANGDONG"
_PUB_AUTH = AuthContext(
    effective_tier="public",
    client_kind="test-req295-r1",
    principal_masked="test:req295-r1",
    authenticated=True,
)


def _write_history_bundle(
    leaf: Path,
    *,
    matches: Optional[List[Mapping[str, Any]]] = None,
    links: Optional[List[Mapping[str, Any]]] = None,
    pstats: Optional[List[Mapping[str, Any]]] = None,
    manifest_overrides: Optional[Mapping[str, Any]] = None,
    journal_mode: str = "DELETE",
    extra_match_cols: bool = False,
) -> Path:
    leaf.mkdir(parents=True, exist_ok=True)
    db_p = leaf / "history_index_1995_2025.sqlite3"
    if db_p.exists():
        db_p.unlink()
    conn = sqlite3.connect(str(db_p))
    try:
        conn.execute(f"PRAGMA journal_mode={journal_mode}")
        vis_cols = ", visibility TEXT, public_export_allowed INTEGER" if extra_match_cols else ""
        conn.execute(
            f"""
            CREATE TABLE historical_matches (
                game_id TEXT PRIMARY KEY,
                season TEXT,
                date TEXT,
                tipoff_at TEXT,
                match_type TEXT,
                home_org_id TEXT,
                away_org_id TEXT,
                home_team_id TEXT,
                away_team_id TEXT,
                home_team_name TEXT,
                away_team_name TEXT,
                home_score INTEGER,
                away_score INTEGER,
                boxscore_quality TEXT,
                exclude_from_score_extremes INTEGER{vis_cols}
            )
            """
        )
        for m in matches or ():
            vals = [
                m["game_id"], m.get("season", "2018-2019"), m.get("date", "2019-01-10"),
                m.get("tipoff_at", ""), m.get("match_type", "REGULAR"),
                m.get("home_org_id", SZ_ORG), m.get("away_org_id", GD_ORG),
                m.get("home_team_id", "29131"), m.get("away_team_id", "20001"),
                m.get("home_team_name", "深圳新世纪"), m.get("away_team_name", "广东宏远"),
                m.get("home_score", 100), m.get("away_score", 95),
                m.get("boxscore_quality", "CONSERVED"), m.get("exclude_from_score_extremes", 0),
            ]
            if extra_match_cols:
                vals.extend([m.get("visibility", "public_safe"), m.get("public_export_allowed", 1)])
            placeholders = ",".join("?" for _ in vals)
            conn.execute(f"INSERT INTO historical_matches VALUES ({placeholders})", vals)

        conn.execute(
            """
            CREATE TABLE curated_person_links (
                provider_player_id TEXT,
                person_uid TEXT,
                link_status TEXT,
                is_revoked INTEGER,
                historical_name TEXT
            )
            """
        )
        for lk in links or ():
            conn.execute(
                "INSERT INTO curated_person_links VALUES (?, ?, ?, ?, ?)",
                (
                    lk["provider_player_id"], lk.get("person_uid", ""),
                    lk.get("link_status", "UNMERGED_ISOLATED"), lk.get("is_revoked", 0),
                    lk.get("historical_name", ""),
                ),
            )

        conn.execute(
            """
            CREATE TABLE historical_player_season_stats (
                provider_player_id TEXT,
                organization_id TEXT,
                team_id TEXT,
                team_name TEXT,
                season TEXT,
                player_name TEXT,
                points_total INTEGER,
                rebounds_total INTEGER,
                assists_total INTEGER,
                tpm_total INTEGER
            )
            """
        )
        for st in pstats or ():
            conn.execute(
                "INSERT INTO historical_player_season_stats VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    st["provider_player_id"], st.get("organization_id", SZ_ORG),
                    st.get("team_id", "29131"), st.get("team_name", "深圳新世纪"),
                    st.get("season", "2018-2019"), st.get("player_name", "顾全"),
                    st.get("points_total", 0), st.get("rebounds_total", 0),
                    st.get("assists_total", 0), st.get("tpm_total", 0),
                ),
            )
        conn.commit()
        if journal_mode.upper() == "WAL":
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    db_sha = hashlib.sha256(db_p.read_bytes()).hexdigest()
    manifest: Dict[str, Any] = {
        "schema_version": "1.0",
        "cutoff_season": "2024-2025",
        "sqlite_sha256": db_sha,
        "quality_counts": {"CONSERVED": len(matches or ())},
        "metric_coverage_bounds": {
            "points": {"from_season": "1995-1996", "to_season": "2024-2025", "complete_for_franchise_since": "2005-2006"},
            "rebounds": {"from_season": "1995-1996", "to_season": "2024-2025", "complete_for_franchise_since": "2005-2006"},
            "assists": {"from_season": "1995-1996", "to_season": "2024-2025", "complete_for_franchise_since": "2005-2006"},
            "three_point_made": {"from_season": "2005-2006", "to_season": "2024-2025", "complete_for_franchise_since": "2005-2006"},
        },
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    (leaf / "history_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return leaf


def _write_minimal_staging(
    staging: Path,
    *,
    hot_matches: List[Mapping[str, Any]],
    hot_logs: Optional[List[Mapping[str, Any]]] = None,
) -> None:
    staging.mkdir(parents=True, exist_ok=True)
    orgs = [
        {"organization_id": SZ_ORG, "org_type": "CLUB", "name_zh": "深圳新世纪", "aliases": ["深圳", "东莞"]},
        {"organization_id": GD_ORG, "org_type": "CLUB", "name_zh": "广东宏远", "aliases": ["广东"]},
    ]
    persons = [
        {"person_uid": "PERS-GU-QUAN", "name_zh": "顾全", "current_club": SZ_ORG, "primary_organization_id": SZ_ORG, "visibility": "public_safe"},
    ]
    cp = {"schema": "cba_kb_operational_checkpoint_v1", "target_season": "2025-2026", "observed_until": "2026-03-15"}
    (staging / "organization_profiles.json").write_text(
        json.dumps({"schema": "cba-kb.organization-profiles.v1", "organizations": orgs}, ensure_ascii=False),
        encoding="utf-8",
    )
    (staging / "person_registry.json").write_text(
        json.dumps({"schema": "cba-kb.person-registry.v1", "persons": persons}, ensure_ascii=False),
        encoding="utf-8",
    )
    (staging / "operational_checkpoint.json").write_text(json.dumps(cp, ensure_ascii=False), encoding="utf-8")
    (staging / "match_results.jsonl").write_text(
        "\n".join(json.dumps(m, ensure_ascii=False) for m in hot_matches) + ("\n" if hot_matches else ""),
        encoding="utf-8",
    )
    (staging / "game_logs").mkdir(parents=True, exist_ok=True)
    (staging / "game_logs" / "game_logs.jsonl").write_text(
        "\n".join(json.dumps(g, ensure_ascii=False) for g in (hot_logs or ())) + ("\n" if hot_logs else ""),
        encoding="utf-8",
    )
    (staging / "season_stats.jsonl").write_text("", encoding="utf-8")


def _dummy_ds(staging: Path, hist_dir: Path) -> KnowledgeDataset:
    files = {}
    for p in staging.rglob("*"):
        if p.is_file():
            files[p.relative_to(staging).as_posix()] = p.read_bytes()
    ds = KnowledgeDataset._from_file_map(files, audited_shards=True, from_engine_shard=True)
    ds._history_snapshot_dir = hist_dir  # type: ignore[attr-defined]
    return ds


def test_p1_1_coverage_bounds_fail_closed_across_incomplete_and_missing(tmp_path: Path) -> None:
    links = [{"provider_player_id": "P-GU", "person_uid": "PERS-GU-QUAN", "link_status": "LINK_APPROVED_HUMAN"}]
    pstats = [{"provider_player_id": "P-GU", "points_total": 5000, "rebounds_total": 1200, "assists_total": 400, "tpm_total": 700}]
    staging = tmp_path / "staging"
    _write_minimal_staging(staging, hot_matches=[])

    # 1) Truncated to_season ("2018-2019" < cutoff "2024-2025") -> MUST fail-closed for rank claims
    h_trunc = _write_history_bundle(
        tmp_path / "h_trunc",
        links=links,
        pstats=pstats,
        manifest_overrides={
            "metric_coverage_bounds": {
                "points": {"from_season": "1995-1996", "to_season": "2018-2019", "complete_for_franchise_since": "2005-2006"},
            }
        },
    )
    ds_trunc = _dummy_ds(staging, h_trunc)
    chase_trunc = compute_franchise_leaderboard_chase(ds_trunc, SZ_ORG, active_person_uids=["PERS-GU-QUAN"])
    pts_trunc = next(c for c in chase_trunc if c["metric"] == "points")
    assert pts_trunc["rank_claim_allowed"] is False
    assert pts_trunc["verified_franchise_rank"] is None
    assert "Unknown != 0" in pts_trunc["coverage_note_zh"]

    # 2) Empty metric_coverage_bounds {} -> MUST fail-closed (no fake "1995-1996" default)
    h_empty = _write_history_bundle(
        tmp_path / "h_empty",
        links=links,
        pstats=pstats,
        manifest_overrides={"metric_coverage_bounds": {}},
    )
    ds_empty = _dummy_ds(staging, h_empty)
    chase_empty = compute_franchise_leaderboard_chase(ds_empty, SZ_ORG, active_person_uids=["PERS-GU-QUAN"])
    assert all(not c["rank_claim_allowed"] and c["verified_franchise_rank"] is None for c in chase_empty)

    # 3) Explicit partial / is_complete=False flag or malformed season -> MUST fail-closed
    h_partial = _write_history_bundle(
        tmp_path / "h_partial",
        links=links,
        pstats=pstats,
        manifest_overrides={
            "metric_coverage_bounds": {
                "points": {
                    "from_season": "1995-1996",
                    "to_season": "2024-2025",
                    "complete_for_franchise_since": "2005-2006",
                    "partial": True,
                },
                "rebounds": {"from_season": "bad", "to_season": "2024-2025", "complete_for_franchise_since": "2005-2006"},
            }
        },
    )
    ds_partial = _dummy_ds(staging, h_partial)
    chase_partial = compute_franchise_leaderboard_chase(ds_partial, SZ_ORG, active_person_uids=["PERS-GU-QUAN"])
    assert all(not c["rank_claim_allowed"] and c["verified_franchise_rank"] is None for c in chase_partial)

    # 4) Complete verified bounds -> rank claim allowed (#1)
    h_ok = _write_history_bundle(tmp_path / "h_ok", links=links, pstats=pstats)
    ds_ok = _dummy_ds(staging, h_ok)
    chase_ok = compute_franchise_leaderboard_chase(ds_ok, SZ_ORG, active_person_uids=["PERS-GU-QUAN"])
    pts_ok = next(c for c in chase_ok if c["metric"] == "points")
    assert pts_ok["rank_claim_allowed"] is True
    assert pts_ok["verified_franchise_rank"] == 1


def test_p1_2_corrupt_manifest_field_types_graceful_degradation(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    _write_minimal_staging(staging, hot_matches=[])
    for idx, bad_ov in enumerate((
        {"quality_counts": 42},
        {"metric_coverage_bounds": ["not", "a", "dict"]},
        {"cutoff_season": 2025},
        {"sqlite_sha256": 12345},
    )):
        h_bad = _write_history_bundle(tmp_path / f"bad_{idx}", manifest_overrides=bad_ov)
        probe = probe_approved_history_mount(history_snapshot_dir=h_bad)
        assert probe["historical_archive_mounted"] is False
        assert probe["mount_status"] == "CORRUPT"
    # Full materialized refresh also degrades gracefully without raising TypeError
    summary, _ = build_materialized_analytics(staging, history_snapshot_dir=tmp_path / "bad_0")
    assert summary["historical_archive_mounted"] is False


def test_p1_3_same_day_tipoff_cutoff_and_missing_ts_fail_closed(tmp_path: Path) -> None:
    h_dir = _write_history_bundle(
        tmp_path / "hist",
        links=[{"provider_player_id": "P-GU", "person_uid": "PERS-GU-QUAN", "link_status": "LINK_APPROVED_AUTO"}],
        pstats=[{"provider_player_id": "P-GU", "points_total": 5000}],
    )
    staging = tmp_path / "staging"
    # Note game_id ordering intentionally inverted relative to tipoff_at:
    # "G9" > "G2" alphabetically, yet G9 tips off EARLIER (15:00 < 19:35).
    # "G1" < "G2" alphabetically, yet G1 tips off LATER (21:00 > 19:35).
    # "G0" has NO tipoff timestamp on the same day -> fail-closed excluded.
    hot_matches = [
        {
            "game_id": "G9", "season": "2025-2026", "game_date": "2026-03-15",
            "tipoff_at": "2026-03-15T15:00:00+08:00", "status": "FINAL",
            "home_org_id": SZ_ORG, "away_org_id": GD_ORG,
            "home_score": 102, "away_score": 99, "visibility": "public_safe",
        },
        {
            "game_id": "G2", "season": "2025-2026", "game_date": "2026-03-15",
            "tipoff_at": "2026-03-15T19:35:00+08:00", "status": "SCHEDULED",
            "home_org_id": SZ_ORG, "away_org_id": GD_ORG,
            "visibility": "public_safe",
        },
        {
            "game_id": "G1", "season": "2025-2026", "game_date": "2026-03-15",
            "tipoff_at": "2026-03-15T21:00:00+08:00", "status": "FINAL",
            "home_org_id": SZ_ORG, "away_org_id": GD_ORG,
            "home_score": 115, "away_score": 88, "visibility": "public_safe",
        },
        {
            "game_id": "G0", "season": "2025-2026", "game_date": "2026-03-15",
            "status": "FINAL",
            "home_org_id": SZ_ORG, "away_org_id": GD_ORG,
            "home_score": 90, "away_score": 80, "visibility": "public_safe",
        },
    ]
    hot_logs = [
        {"game_id": "G9", "season": "2025-2026", "game_date": "2026-03-15", "person_uid": "PERS-GU-QUAN", "organization_id": SZ_ORG, "points": 30, "visibility": "public_safe"},
        {"game_id": "G1", "season": "2025-2026", "game_date": "2026-03-15", "person_uid": "PERS-GU-QUAN", "organization_id": SZ_ORG, "points": 25, "visibility": "public_safe"},
        {"game_id": "G0", "season": "2025-2026", "game_date": "2026-03-15", "person_uid": "PERS-GU-QUAN", "organization_id": SZ_ORG, "points": 20, "visibility": "public_safe"},
    ]
    _write_minimal_staging(staging, hot_matches=hot_matches, hot_logs=hot_logs)
    ds = _dummy_ds(staging, h_dir)
    dossier = ds.tool_get_game_dossier({"game_id": "G2"}, _PUB_AUTH)
    h2h = dossier["historical_h2h_summary"]
    seen_ids = [g["game_id"] for g in h2h["last_5_meetings"]]
    assert seen_ids == ["G9"], f"Expected only earlier tipoff G9, got {seen_ids}"
    pts_chase = next(c for c in dossier["franchise_leaderboard_chase"] if c["metric"] == "points")
    assert pts_chase["current_total"] == 5030, f"Expected 5000 + G9(30) only, got {pts_chase['current_total']}"


def test_p1_4_wal_db_blocked_and_url_reserved_chars_supported(tmp_path: Path) -> None:
    # 1) WAL-mode SQLite MUST be rejected before creating any -wal/-shm sidecars
    wal_leaf = _write_history_bundle(tmp_path / "wal_hist", journal_mode="WAL")
    db_p = wal_leaf / "history_index_1995_2025.sqlite3"
    # Even if orphaned sidecars are removed while header bytes [18..19] remain WAL (2, 2),
    # probe & open_history_sqlite_ro MUST block it and never create new -wal/-shm!
    for ext in ("-wal", "-shm"):
        side = Path(f"{db_p}{ext}")
        if side.exists():
            side.unlink()
    raw_hdr = db_p.read_bytes()[:20]
    assert raw_hdr[18] == 2 or raw_hdr[19] == 2
    try:
        conn = open_history_sqlite_ro(db_p)
        conn.close()
        raise AssertionError("WAL-mode SQLite must be rejected pre-connect")
    except sqlite3.Error:
        pass
    assert not Path(f"{db_p}-wal").exists()
    assert not Path(f"{db_p}-shm").exists()
    assert probe_approved_history_mount(history_snapshot_dir=wal_leaf)["mount_status"] == "CORRUPT"
    assert not Path(f"{db_p}-wal").exists()
    assert not Path(f"{db_p}-shm").exists()

    # 2) Path with URL-reserved characters (?, #, space) MUST mount cleanly with 0 sidecars
    special_leaf = _write_history_bundle(
        tmp_path / "dir?v=1#frag with space",
        matches=[{"game_id": "COLD-1", "date": "2018-11-11"}],
        journal_mode="DELETE",
    )
    sp_probe = probe_approved_history_mount(history_snapshot_dir=special_leaf)
    assert sp_probe["historical_archive_mounted"] is True
    assert sp_probe["mount_status"] == "MOUNTED"
    sp_proj = build_historical_archive_projection(history_snapshot_dir=special_leaf)
    assert sp_proj["mounted"] is True
    assert sp_proj["total_cold_matches"] == 1
    assert not Path(f"{special_leaf / 'history_index_1995_2025.sqlite3'}-wal").exists()
    assert not Path(f"{special_leaf / 'history_index_1995_2025.sqlite3'}-shm").exists()


def test_p1_5_incremental_same_version_zero_cold_match_scans_via_materialized_views(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cold_matches = [{"game_id": f"COLD-{i:03d}", "date": "2020-01-01", "season": "2019-2020"} for i in range(12)]
    h_dir = _write_history_bundle(tmp_path / "hist", matches=cold_matches)

    s1 = tmp_path / "s1"
    _write_minimal_staging(
        s1,
        hot_matches=[
            {
                "game_id": "HOT-1", "season": "2025-2026", "game_date": "2026-03-14",
                "tipoff_at": "2026-03-14T19:35:00+08:00", "status": "FINAL",
                "home_org_id": SZ_ORG, "away_org_id": GD_ORG,
                "home_score": 100, "away_score": 90, "visibility": "public_safe",
            }
        ],
    )
    sum1, reused1 = build_materialized_analytics(s1, history_snapshot_dir=h_dir)
    assert reused1 is False
    mat1_p = s1 / "materialized_analytics_v1.json"
    mat1 = json.loads(mat1_p.read_text(encoding="utf-8"))
    assert mat1["engine_version"] == cba_kb.__version__
    assert mat1["historical_archive"]["projection_version"] == HISTORICAL_PROJECTION_VERSION
    assert mat1["historical_archive"]["total_cold_matches"] == 12

    # Incremental update: +1 hot game while history_manifest_sha256 is UNCHANGED.
    s2 = tmp_path / "s2"
    _write_minimal_staging(
        s2,
        hot_matches=[
            {
                "game_id": "HOT-1", "season": "2025-2026", "game_date": "2026-03-14",
                "tipoff_at": "2026-03-14T19:35:00+08:00", "status": "FINAL",
                "home_org_id": SZ_ORG, "away_org_id": GD_ORG,
                "home_score": 100, "away_score": 90, "visibility": "public_safe",
            },
            {
                "game_id": "HOT-2", "season": "2025-2026", "game_date": "2026-03-15",
                "tipoff_at": "2026-03-15T19:35:00+08:00", "status": "FINAL",
                "home_org_id": SZ_ORG, "away_org_id": GD_ORG,
                "home_score": 108, "away_score": 101, "visibility": "public_safe",
            },
        ],
    )

    executed_sql: List[str] = []
    import cba_kb.refresh_stages.historical_mount_bridge as hmb

    orig_open = hmb.open_history_sqlite_ro

    def traced_open(db_path: Path) -> sqlite3.Connection:
        conn = orig_open(db_path)
        conn.set_trace_callback(executed_sql.append)
        return conn

    monkeypatch.setattr(hmb, "open_history_sqlite_ro", traced_open)
    sum2, reused2 = build_materialized_analytics(
        s2,
        previous_mat_path=mat1_p,
        previous_fingerprint=sum1["input_fingerprint"],
        previous_content_sha256=sum1["content_sha256"],
        history_snapshot_dir=h_dir,
    )
    assert reused2 is False  # Hot data changed -> rebuilt materialized artifact
    assert not any("historical_matches" in q or "historical_player_season_stats" in q for q in executed_sql), (
        f"Incremental hot update unexpectedly scanned cold tables: {executed_sql}"
    )
    mat2 = json.loads((s2 / "materialized_analytics_v1.json").read_text(encoding="utf-8"))
    assert mat2["historical_archive"] == mat1["historical_archive"]
    assert mat2["game_dossier"]["HOT-2"]["historical_h2h_summary"]["all_franchise_h2h"]["total_games"] == 14

    # History upgrade MUST re-scan historical_matches and update materialized projection
    executed_sql.clear()
    cold_matches_v2 = cold_matches + [{"game_id": "COLD-NEW", "date": "2020-02-02", "season": "2019-2020"}]
    h_dir_v2 = _write_history_bundle(tmp_path / "hist_v2", matches=cold_matches_v2)
    s3 = tmp_path / "s3"
    _write_minimal_staging(s3, hot_matches=json.loads("[]"))
    _sum3, _ = build_materialized_analytics(
        s3,
        previous_mat_path=s2 / "materialized_analytics_v1.json",
        previous_fingerprint=sum2["input_fingerprint"],
        previous_content_sha256=sum2["content_sha256"],
        history_snapshot_dir=h_dir_v2,
    )
    assert any("historical_matches" in q for q in executed_sql)
    mat3 = json.loads((s3 / "materialized_analytics_v1.json").read_text(encoding="utf-8"))
    assert mat3["historical_archive"]["total_cold_matches"] == 13


def test_hardening_poisoned_links_order_independent_and_cold_visibility_isolated(tmp_path: Path) -> None:
    matches = [
        {"game_id": "C-PUB", "date": "2019-01-01", "visibility": "public_safe", "public_export_allowed": 1},
        {"game_id": "C-PRIV", "date": "2019-01-02", "visibility": "internal", "public_export_allowed": 1},
        {"game_id": "C-NOEXP", "date": "2019-01-03", "visibility": "public_safe", "public_export_allowed": 0},
    ]
    pstats = [{"provider_player_id": "P-POISON", "points_total": 4500}]

    # Order A: approved first, then revoked; Order B: revoked first, then approved -> BOTH isolate!
    for label, links in (
        ("approved_then_revoked", [
            {"provider_player_id": "P-POISON", "person_uid": "PERS-GU-QUAN", "link_status": "LINK_APPROVED_HUMAN", "is_revoked": 0},
            {"provider_player_id": "P-POISON", "person_uid": "PERS-GU-QUAN", "link_status": "LINK_APPROVED_HUMAN", "is_revoked": 1},
        ]),
        ("revoked_then_approved", [
            {"provider_player_id": "P-POISON", "person_uid": "PERS-GU-QUAN", "link_status": "LINK_APPROVED_HUMAN", "is_revoked": 1},
            {"provider_player_id": "P-POISON", "person_uid": "PERS-GU-QUAN", "link_status": "LINK_APPROVED_HUMAN", "is_revoked": 0},
        ]),
        ("conflicting_uids", [
            {"provider_player_id": "P-POISON", "person_uid": "PERS-A", "link_status": "LINK_APPROVED_AUTO", "is_revoked": 0},
            {"provider_player_id": "P-POISON", "person_uid": "PERS-B", "link_status": "LINK_APPROVED_HUMAN", "is_revoked": 0},
        ]),
    ):
        h_dir = _write_history_bundle(
            tmp_path / f"hard_{label}",
            matches=matches,
            links=links,
            pstats=pstats,
            extra_match_cols=True,
        )
        proj = build_historical_archive_projection(history_snapshot_dir=h_dir)
        assert proj["total_cold_matches"] == 1
        pair_games = proj["h2h_pairs"][f"{GD_ORG}|{SZ_ORG}"]["games"]
        assert [g[0] for g in pair_games] == ["C-PUB"]
        sz_cold = proj["franchise_cold_totals"][SZ_ORG]
        assert sz_cold["approved_players"] == [], f"{label} leaked poisoned player"
        assert sz_cold["unmerged_summary"]["count"] == 1
        assert sz_cold["unmerged_summary"]["max_totals"]["points"] == 4500
