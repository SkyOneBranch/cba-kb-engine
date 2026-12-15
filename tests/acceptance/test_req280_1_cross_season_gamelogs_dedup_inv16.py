from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import tarfile
from pathlib import Path

import cba_kb
from cba_kb import instance_refresh
from cba_kb.mcp_domains.dataset import KnowledgeDataset
from cba_kb.mcp_domains.definitions import TIERED_TOOL_DEFINITIONS
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from tests.acceptance.test_req280_phase3_stage3_career_shotzones_b2clusters_and_v32 import (
    GD_ORG,
    PUBLIC_AUTH,
    SEASON_2526,
    SZ_ORG,
    _build_req280_batch,
    _call_jsonrpc,
    _init_seed,
    _ver_tuple,
    _write_jsonl,
)


def _refresh_manifest_hashes(batch_dir: Path) -> None:
    manifest_path = batch_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files_sha = dict(manifest.get("files_sha256") or {})
    for rel in ("game_logs/game_logs.jsonl", "game_logs_by_season/2025-2026.jsonl", "game_logs_by_season/2023-2024.jsonl"):
        fp = batch_dir / rel
        if fp.is_file():
            files_sha[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()
    manifest["files_sha256"] = files_sha
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_req280_1_refresh_pipeline_dedups_game_logs_and_bridges_historical_inv16(tmp_path: Path) -> None:
    """REQ-280-1 T1: Overlapping game_logs/ & game_logs_by_season/ never trigger INV-16; historical rows bridge person_uid."""
    assert _ver_tuple(cba_kb.__version__) >= (2, 8, 0)

    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req280_batch(tmp_path / "batch")

    # Copy the 2025-2026 game_logs into game_logs/game_logs.jsonl so BOTH directories contain G-280-01 and G-280-02
    g2526 = [
        json.loads(line)
        for line in (batch_dir / "game_logs_by_season" / "2025-2026.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    _write_jsonl(batch_dir / "game_logs" / "game_logs.jsonl", g2526)

    # Add a historical-only 2023-2024 row in game_logs_by_season/2023-2024.jsonl requiring provider_player_id -> person_uid bridge
    hist_row = {
        "game_id": "G-280-HIST-2324",
        "season": "2023-2024",
        "game_date": "2024-01-15",
        "provider_player_id": "28000001",
        "player_name": "合成鹏城核芯甲",
        "team_id": SZ_ORG,
        "club": "深圳马可波罗",
        "opponent": "广东东阳光",
        "opponent_org_id": GD_ORG,
        "home_away": "HOME",
        "visibility": "public_safe",
        "metrics": {
            "minutes_played": 32,
            "points": 21,
            "rebounds": 6,
            "assists": 4,
            "turnovers": 2,
            "field_goals_made": 8,
            "field_goals_attempted": 15,
            "three_point_made": 2,
            "three_point_attempted": 5,
            "free_throws_made": 3,
            "free_throws_attempted": 4,
        },
    }
    _write_jsonl(batch_dir / "game_logs_by_season" / "2023-2024.jsonl", [hist_row])
    _refresh_manifest_hashes(batch_dir)

    out = tmp_path / "out"
    instance_refresh.refresh_instance_shards(
        batch_dir,
        out,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
    )

    # 1. INV-01..18 == 0 (specifically INV-16 == 0)
    inv_report = json.loads((out / "semantic_invariant_report.json").read_text(encoding="utf-8"))
    assert inv_report.get("passed") is True and int(inv_report.get("total_violations", -1)) == 0, (
        f"Unexpected invariant violations: {inv_report}"
    )

    # 2. PublishedProjectionView recent_games must have 0 duplicate game_ids and include bridged 2023-2024 row
    ppv = json.loads((out / "published_projection_view.json").read_text(encoding="utf-8"))
    p1_ppv = next(p for p in ppv["persons"] if p["person_uid"] == "PERS-280000000001")
    ppv_gids = [g["game_id"] for g in p1_ppv["recent_games"]]
    assert len(ppv_gids) == len(set(ppv_gids)) == 3
    assert set(ppv_gids) == {"G-280-01", "G-280-02", "G-280-HIST-2324"}

    # 3. runtime_index.sqlite3 game_logs_indexed must have 0 duplicate (person_uid, game_id)
    conn = sqlite3.connect(str(out / "runtime_index.sqlite3"))
    try:
        rows = conn.execute(
            "SELECT person_uid, game_id FROM game_logs_indexed WHERE person_uid = ?",
            ("PERS-280000000001",),
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == len(set(rows)) == 3
    assert {r[1] for r in rows} == {"G-280-01", "G-280-02", "G-280-HIST-2324"}


def test_req280_1_in_memory_dataset_from_sharded_dir_dedups_game_logs_and_player_form(tmp_path: Path) -> None:
    """REQ-280-1 T2: In-memory KnowledgeDataset.from_sharded_dir (without SQLite) dedups game_logs & game_logs_by_season."""
    assert len(TIERED_TOOL_DEFINITIONS) == 15

    # Build a clean sharded output first, then inject overlapping game_logs/ + game_logs_by_season/ without SQLite
    seed_dir = _init_seed(tmp_path / "seed")
    batch_dir = _build_req280_batch(tmp_path / "batch")
    out = tmp_path / "out"
    instance_refresh.refresh_instance_shards(
        batch_dir,
        out,
        history_dirs=[seed_dir],
        reject_synthetic_stubs=False,
    )

    sharded_dir = tmp_path / "in_mem_shards"
    sharded_dir.mkdir(parents=True, exist_ok=True)
    for item in (out / "shards").iterdir():
        if item.name == "shards":
            (sharded_dir / "shards").mkdir(exist_ok=True)
            for sub in item.iterdir():
                (sharded_dir / "shards" / sub.name).write_bytes(sub.read_bytes())
        elif item.is_file():
            (sharded_dir / item.name).write_bytes(item.read_bytes())

    # Inject overlapping game_logs/game_logs.jsonl AND game_logs_by_season/2025-2026.jsonl into shared_core.tar.gz
    overlapping_gl = [
        {
            "game_id": "G-280-01",
            "season": SEASON_2526,
            "game_date": "2026-03-10",
            "person_uid": "PERS-280000000001",
            "player_name": "合成鹏城核芯甲",
            "team_id": SZ_ORG,
            "organization_id": SZ_ORG,
            "club": "深圳马可波罗",
            "opponent": "广东东阳光",
            "opponent_org_id": GD_ORG,
            "home_away": "HOME",
            "visibility": "public_safe",
            "metrics": {"minutes_played": 34, "points": 24, "rebounds": 8, "assists": 5, "turnovers": 2},
        },
        {
            "game_id": "G-280-02",
            "season": SEASON_2526,
            "game_date": "2026-03-14",
            "person_uid": "PERS-280000000001",
            "player_name": "合成鹏城核芯甲",
            "team_id": SZ_ORG,
            "organization_id": SZ_ORG,
            "club": "深圳马可波罗",
            "opponent": "广东东阳光",
            "opponent_org_id": GD_ORG,
            "home_away": "AWAY",
            "visibility": "public_safe",
            "metrics": {"minutes_played": 35, "points": 26, "rebounds": 7, "assists": 6, "turnovers": 1},
        },
    ]
    core_tar = sharded_dir / "shared_core.tar.gz"
    old_entries: list[tuple[tarfile.TarInfo, bytes]] = []
    with tarfile.open(core_tar, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            if member.name.startswith("game_logs/") or member.name.startswith("game_logs_by_season/"):
                continue
            fobj = tf.extractfile(member)
            old_entries.append((member, fobj.read() if fobj else b""))

    gl_bytes = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in overlapping_gl).encode("utf-8")
    with tarfile.open(core_tar, "w:gz") as tf:
        for member, payload in old_entries:
            info = tarfile.TarInfo(name=member.name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        for arc_name in ("game_logs/game_logs.jsonl", "game_logs_by_season/2025-2026.jsonl"):
            info = tarfile.TarInfo(name=arc_name)
            info.size = len(gl_bytes)
            tf.addfile(info, io.BytesIO(gl_bytes))

    sm_path = sharded_dir / "shard_manifest.json"
    sm_doc = json.loads(sm_path.read_text(encoding="utf-8"))
    sm_doc["shared_core"]["sha256"] = hashlib.sha256(core_tar.read_bytes()).hexdigest()
    sm_path.write_text(json.dumps(sm_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Remove SQLite path influence by loading directly with KnowledgeDataset.from_sharded_dir (no runtime_index.sqlite3)
    ds = KnowledgeDataset.from_sharded_dir(sharded_dir, load_internal_overlay=False)
    p1_logs = [g for g in ds.game_logs if g.get("person_uid") == "PERS-280000000001"]
    p1_gids = [g.get("game_id") for g in p1_logs]
    assert len(p1_gids) == len(set(p1_gids)) == 2, f"Expected 2 deduped games, got {p1_gids}"

    server = TieredKnowledgeMCPServer(ds)
    form_res = _call_jsonrpc(
        server,
        "get_player_form",
        {"person_uid": "PERS-280000000001", "window_games": 5},
        auth_context=PUBLIC_AUTH,
    )
    assert form_res["rolling_5"]["games_played"] == 2
    assert form_res["season_avg"]["games_played"] == 2

    dossier_res = _call_jsonrpc(
        server,
        "get_person_dossier",
        {"person_uid": "PERS-280000000001"},
        auth_context=PUBLIC_AUTH,
    )
    d_gids = [g["game_id"] for g in dossier_res["recent_games"]]
    assert len(d_gids) == len(set(d_gids)) == 2
