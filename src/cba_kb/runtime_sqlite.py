"""Immutable per-generation read-only SQLite runtime index (REQ-275 ENG-275-E1).

100% Python stdlib (sqlite3). Enforces:
- Single immutable ``runtime_index.sqlite3`` built with ``PRAGMA journal_mode=DELETE``
  and sealed with ``VACUUM`` so zero ``*-wal`` / ``*-shm`` files remain.
- SHA-256 verification before opening with ``file:...?mode=ro`` URI (fail-closed on tamper).
- Strict pre-scoring tier visibility & usage_rights_stage filtering so ``public`` and
  ``club_media`` NEVER read ``internal_full`` rows (INV-17 == 0).
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

from .evidence_search import (
    _has_sqlite_fts5,
    classify_evidence_grade_and_badge,
    tier_can_access_doc,
    tokenize_zh_basketball,
)
from .mcp_domains.tier_guardrails import stat_visible_to_tier

RUNTIME_SQLITE_FILENAME = "runtime_index.sqlite3"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _cleanup_sqlite_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists() or sidecar.is_symlink():
            try:
                sidecar.unlink()
            except OSError:
                pass


def _extract_doc_text(doc: Mapping[str, Any]) -> str:
    parts: List[str] = []
    for k in ("title", "text", "body", "short_excerpt", "summary"):
        val = doc.get(k)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    paras = doc.get("paragraphs")
    if isinstance(paras, list):
        for p in paras:
            if isinstance(p, Mapping):
                t = str(p.get("text") or "").strip()
                if t:
                    parts.append(t)
            elif isinstance(p, str) and p.strip():
                parts.append(p.strip())
    return "\n".join(parts)


def build_runtime_sqlite_index(
    output_dir: Path,
    *,
    evidence_docs: Sequence[Mapping[str, Any]] = (),
    game_logs: Sequence[Mapping[str, Any]] = (),
    roster_events: Sequence[Mapping[str, Any]] = (),
    season_stats: Sequence[Mapping[str, Any]] = (),
    external_entity_ids: Sequence[Mapping[str, Any]] = (),
    injury_events: Sequence[Mapping[str, Any]] = (),
    runtime_meta: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build immutable runtime_index.sqlite3 in DELETE journal mode, VACUUM, and return metadata."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    db_path = out / RUNTIME_SQLITE_FILENAME
    tmp_path = out / f".{RUNTIME_SQLITE_FILENAME}.tmp.{os.getpid()}"
    if tmp_path.exists() or tmp_path.is_symlink():
        tmp_path.unlink()
    _cleanup_sqlite_sidecars(tmp_path)

    use_fts5 = _has_sqlite_fts5()
    conn: Optional[sqlite3.Connection] = None
    replaced = False
    try:
        conn = sqlite3.connect(str(tmp_path))
        conn.execute("PRAGMA journal_mode=MEMORY;")
        conn.execute("PRAGMA synchronous=OFF;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-64000;")

        conn.execute(
            """
            CREATE TABLE evidence_meta (
                rowid_id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id TEXT NOT NULL,
                origin_source_key TEXT,
                title TEXT,
                visibility TEXT NOT NULL,
                usage_rights_stage TEXT,
                grade TEXT,
                authority_tier TEXT,
                public_export_allowed INTEGER NOT NULL,
                club_ids_json TEXT,
                person_uids_json TEXT,
                doc_json TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX idx_evidence_meta_vis ON evidence_meta(visibility, usage_rights_stage);")
        conn.execute("CREATE INDEX idx_evidence_meta_src ON evidence_meta(source_id);")

        if use_fts5:
            conn.execute(
                """
                CREATE VIRTUAL TABLE evidence_fts USING fts5(
                    source_id UNINDEXED,
                    visibility UNINDEXED,
                    usage_rights_stage UNINDEXED,
                    grade UNINDEXED,
                    authority_tier UNINDEXED,
                    origin_source_key UNINDEXED,
                    tokenized_text
                )
                """
            )
        else:
            conn.execute(
                """
                CREATE TABLE evidence_fts (
                    source_id TEXT,
                    visibility TEXT,
                    usage_rights_stage TEXT,
                    grade TEXT,
                    authority_tier TEXT,
                    origin_source_key TEXT,
                    tokenized_text TEXT
                )
                """
            )

        conn.execute(
            """
            CREATE TABLE game_logs_indexed (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                game_id TEXT,
                person_uid TEXT,
                player_name TEXT,
                season TEXT,
                game_date TEXT,
                team_id TEXT,
                opponent TEXT,
                visibility TEXT,
                points REAL,
                rebounds REAL,
                assists REAL,
                row_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX idx_game_logs_person_season_date ON game_logs_indexed(person_uid, season, game_date);"
        )
        conn.execute("CREATE INDEX idx_game_logs_game_id ON game_logs_indexed(game_id);")

        conn.execute(
            """
            CREATE TABLE roster_events_indexed (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT,
                person_uid TEXT,
                organization_id TEXT,
                season TEXT,
                event_type TEXT,
                event_date TEXT,
                is_historical_backfill INTEGER NOT NULL,
                row_json TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX idx_roster_events_person_date ON roster_events_indexed(person_uid, event_date);")
        conn.execute("CREATE INDEX idx_roster_events_org_season ON roster_events_indexed(organization_id, season);")

        ev_count = 0
        for raw_doc in evidence_docs or ():
            if not isinstance(raw_doc, Mapping):
                continue
            doc = dict(raw_doc)
            src_id = str(doc.get("source_id") or doc.get("chunk_id") or doc.get("story_id") or f"ev-{ev_count}").strip()
            vis = str(doc.get("visibility") or "public_safe").strip().lower()
            urs = str(doc.get("usage_rights_stage") or "").strip().upper()
            auth_tier = str(doc.get("authority_tier") or "").strip().upper()
            origin_key = str(doc.get("origin_source_key") or "").strip()
            grade = str(doc.get("evidence_grade") or doc.get("grade") or "").strip().upper()
            if not grade:
                grade, _, _ = classify_evidence_grade_and_badge(doc)
            pub_flag = 1 if doc.get("public_export_allowed") is True else 0
            club_ids = doc.get("organization_ids") or doc.get("club_ids") or []
            person_uids = doc.get("person_uids") or []
            full_text = _extract_doc_text(doc)
            tok_text = " ".join(tokenize_zh_basketball(full_text))

            conn.execute(
                """
                INSERT INTO evidence_meta (
                    source_id, origin_source_key, title, visibility, usage_rights_stage,
                    grade, authority_tier, public_export_allowed, club_ids_json, person_uids_json, doc_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    src_id,
                    origin_key,
                    str(doc.get("title") or ""),
                    vis,
                    urs,
                    grade,
                    auth_tier,
                    pub_flag,
                    json.dumps(club_ids, ensure_ascii=False),
                    json.dumps(person_uids, ensure_ascii=False),
                    json.dumps(doc, ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                INSERT INTO evidence_fts (
                    source_id, visibility, usage_rights_stage, grade,
                    authority_tier, origin_source_key, tokenized_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (src_id, vis, urs, grade, auth_tier, origin_key, tok_text),
            )
            ev_count += 1

        from .mcp_domains.stats_bridge import _game_log_dedup_key

        gl_batch = []
        seen_gl_keys: set[tuple[str, str, str]] = set()
        for raw_gl in game_logs or ():
            if not isinstance(raw_gl, Mapping):
                continue
            gl = dict(raw_gl)
            gl_key = _game_log_dedup_key(gl)
            if gl_key[0] and gl_key[1]:
                if gl_key in seen_gl_keys:
                    continue
                seen_gl_keys.add(gl_key)
            metrics = gl.get("metrics") if isinstance(gl.get("metrics"), Mapping) else {}
            pts = metrics.get("points") if "points" in metrics else gl.get("points")
            reb = metrics.get("rebounds") if "rebounds" in metrics else gl.get("rebounds")
            ast = metrics.get("assists") if "assists" in metrics else gl.get("assists")
            gl_batch.append(
                (
                    str(gl.get("game_id") or "").strip(),
                    str(gl.get("person_uid") or gl.get("player_uid") or "").strip(),
                    str(gl.get("player_name") or "").strip(),
                    str(gl.get("season") or "").strip(),
                    str(gl.get("game_date") or "").strip(),
                    str(gl.get("team_id") or gl.get("organization_id") or "").strip(),
                    str(gl.get("opponent") or "").strip(),
                    str(gl.get("visibility") or "public_safe").strip().lower(),
                    float(pts) if isinstance(pts, (int, float)) else None,
                    float(reb) if isinstance(reb, (int, float)) else None,
                    float(ast) if isinstance(ast, (int, float)) else None,
                    json.dumps(gl, ensure_ascii=False),
                )
            )
        if gl_batch:
            conn.executemany(
                """
                INSERT INTO game_logs_indexed (
                    game_id, person_uid, player_name, season, game_date,
                    team_id, opponent, visibility, points, rebounds, assists, row_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                gl_batch,
            )
        gl_count = len(gl_batch)

        rce_count = 0
        for raw_ev in roster_events or ():
            if not isinstance(raw_ev, Mapping):
                continue
            ev = dict(raw_ev)
            conn.execute(
                """
                INSERT INTO roster_events_indexed (
                    event_id, person_uid, organization_id, season,
                    event_type, event_date, is_historical_backfill, row_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(ev.get("event_id") or f"rce-{rce_count}").strip(),
                    str(ev.get("person_uid") or "").strip(),
                    str(ev.get("organization_id") or "").strip(),
                    str(ev.get("season") or "").strip(),
                    str(ev.get("event_type") or "").strip(),
                    str(ev.get("event_date") or "").strip(),
                    1 if ev.get("is_historical_backfill") is True else 0,
                    json.dumps(ev, ensure_ascii=False),
                ),
            )
            rce_count += 1

        conn.execute(
            """
            CREATE TABLE season_stats_indexed (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_uid TEXT,
                season TEXT,
                competition_phase TEXT,
                organization_id TEXT,
                games_played INTEGER,
                games_started INTEGER,
                rim_fgm INTEGER,
                rim_fga INTEGER,
                mid_fgm INTEGER,
                mid_fga INTEGER,
                three_point_made INTEGER,
                three_point_attempted INTEGER,
                row_json TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX idx_season_stats_person_season ON season_stats_indexed(person_uid, season, competition_phase);")

        conn.execute(
            """
            CREATE TABLE external_entity_ids_indexed (
                person_uid TEXT PRIMARY KEY,
                wikidata_qid TEXT,
                fiba_id TEXT,
                nationality TEXT,
                birth_place TEXT,
                row_json TEXT NOT NULL
            )
            """
        )

        from .game_analytics import _opt_stat_number, normalize_competition_phase

        for raw_ss in season_stats or ():
            if not isinstance(raw_ss, Mapping):
                continue
            ss = dict(raw_ss)
            m_ss = ss.get("metrics") if isinstance(ss.get("metrics"), Mapping) else {}
            conn.execute(
                """
                INSERT INTO season_stats_indexed (
                    person_uid, season, competition_phase, organization_id,
                    games_played, games_started, rim_fgm, rim_fga, mid_fgm, mid_fga,
                    three_point_made, three_point_attempted, row_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(ss.get("person_uid") or "").strip(),
                    str(ss.get("season") or "").strip(),
                    normalize_competition_phase(ss),
                    str(ss.get("organization_id") or ss.get("team_id") or "").strip(),
                    _opt_stat_number(ss, m_ss, "games_played"),
                    _opt_stat_number(ss, m_ss, "games_started"),
                    _opt_stat_number(ss, m_ss, "rim_fgm"),
                    _opt_stat_number(ss, m_ss, "rim_fga"),
                    _opt_stat_number(ss, m_ss, "mid_fgm"),
                    _opt_stat_number(ss, m_ss, "mid_fga"),
                    _opt_stat_number(ss, m_ss, "three_point_made"),
                    _opt_stat_number(ss, m_ss, "three_point_attempted"),
                    json.dumps(ss, ensure_ascii=False),
                ),
            )

        for raw_ext in external_entity_ids or ():
            if not isinstance(raw_ext, Mapping):
                continue
            puid_e = str(raw_ext.get("person_uid") or "").strip()
            if not puid_e:
                continue
            conn.execute(
                """
                INSERT OR REPLACE INTO external_entity_ids_indexed (
                    person_uid, wikidata_qid, fiba_id, nationality, birth_place, row_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    puid_e,
                    str(raw_ext.get("wikidata_qid") or "").strip() or None,
                    str(raw_ext.get("fiba_id") or "").strip() or None,
                    str(raw_ext.get("nationality") or "").strip() or None,
                    str(raw_ext.get("birth_place") or "").strip() or None,
                    json.dumps(dict(raw_ext), ensure_ascii=False),
                ),
            )

        conn.execute(
            """
            CREATE TABLE injury_availability_events (
                event_id TEXT PRIMARY KEY,
                person_uid TEXT,
                player_name TEXT,
                organization_id TEXT,
                season TEXT,
                event_date TEXT,
                availability_code TEXT,
                epistemic_basis TEXT,
                authority_tier TEXT,
                source_url TEXT,
                raw_sha256 TEXT,
                summary_zh TEXT,
                mutates_registration_status INTEGER NOT NULL DEFAULT 0,
                row_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX idx_injury_events_person_date ON injury_availability_events(person_uid, event_date DESC, event_id ASC);"
        )
        conn.execute(
            "CREATE INDEX idx_injury_events_org_season ON injury_availability_events(organization_id, season, event_date DESC);"
        )

        from .mcp_domains.availability_and_injuries import (
            injury_event_visible_to_tier,
            project_injury_event_for_tier,
        )

        inj_count = 0
        for raw_inj in injury_events or ():
            if not isinstance(raw_inj, Mapping):
                continue
            if not injury_event_visible_to_tier(raw_inj, "public", surface="public_site"):
                continue
            eid_i = str(raw_inj.get("event_id") or "").strip()
            if not eid_i:
                continue
            inj_row = project_injury_event_for_tier(raw_inj, "public")
            inj_row["mutates_registration_status"] = False
            puid_raw = inj_row.get("person_uid")
            puid_i = str(puid_raw).strip() if puid_raw is not None and str(puid_raw).strip() else None
            oid_raw = inj_row.get("organization_id")
            oid_i = str(oid_raw).strip() if oid_raw is not None and str(oid_raw).strip() else None
            conn.execute(
                """
                INSERT OR REPLACE INTO injury_availability_events (
                    event_id, person_uid, player_name, organization_id, season,
                    event_date, availability_code, epistemic_basis, authority_tier,
                    source_url, raw_sha256, summary_zh, mutates_registration_status, row_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    eid_i,
                    puid_i,
                    str(inj_row.get("player_name") or "").strip() or None,
                    oid_i,
                    str(inj_row.get("season") or "").strip() or None,
                    str(inj_row.get("event_date") or "").strip(),
                    str(inj_row.get("availability_code") or "").strip(),
                    str(inj_row.get("epistemic_basis") or "").strip(),
                    str(inj_row.get("authority_tier") or "").strip() or None,
                    str(inj_row.get("source_url") or "").strip() or None,
                    str(inj_row.get("raw_sha256") or "").strip() or None,
                    str(inj_row.get("summary_zh") or "").strip(),
                    json.dumps(inj_row, ensure_ascii=False),
                ),
            )
            inj_count += 1

        conn.execute(
            """
            CREATE TABLE runtime_meta (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            )
            """
        )
        if isinstance(runtime_meta, Mapping):
            meta_rows = [
                (str(k), json.dumps(v, ensure_ascii=False, sort_keys=True))
                for k, v in sorted(runtime_meta.items())
            ]
            if meta_rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO runtime_meta (key, value_json) VALUES (?, ?)",
                    meta_rows,
                )

        conn.commit()
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.execute("VACUUM;")
        conn.commit()
        integrity_rows = conn.execute("PRAGMA integrity_check;").fetchall()
        if integrity_rows != [("ok",)]:
            raise RuntimeError(f"RUNTIME_SQLITE_INTEGRITY_CHECK_FAILED: {integrity_rows!r}")
        conn.close()
        conn = None
        _cleanup_sqlite_sidecars(tmp_path)
        sha256_hex = _sha256_file(tmp_path)
        os.replace(str(tmp_path), str(db_path))
        replaced = True
        _cleanup_sqlite_sidecars(db_path)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if not replaced:
            if tmp_path.exists() or tmp_path.is_symlink():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            _cleanup_sqlite_sidecars(tmp_path)
    return {
        "filename": RUNTIME_SQLITE_FILENAME,
        "runtime_index_sha256": sha256_hex,
        "evidence_count": ev_count,
        "game_logs_count": gl_count,
        "roster_events_count": rce_count,
        "injury_events_count": inj_count,
        "fts5_enabled": use_fts5,
    }


def verify_and_open_runtime_sqlite_ro(
    db_path: Path,
    *,
    expected_sha256: Optional[str] = None,
) -> sqlite3.Connection:
    """Verify SHA-256 (fail-closed on mismatch) and open runtime_index.sqlite3 in mode=ro URI."""
    path = Path(db_path)
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"RUNTIME_INDEX_NOT_FOUND: {path.name}")
    if expected_sha256 is not None:
        actual = _sha256_file(path)
        if actual.lower() != str(expected_sha256).strip().lower():
            raise ValueError("RUNTIME_INDEX_SHA256_MISMATCH")
    uri = f"file:{quote(str(path.resolve()))}?mode=ro"
    return sqlite3.connect(uri, uri=True, check_same_thread=False)


def query_evidence_docs_ro(
    db_path: Path,
    *,
    query: str,
    tier: str,
    expected_sha256: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Pre-filtered read-only SQLite lookup of candidate evidence docs for a query & tier."""
    tokens = [t for t in tokenize_zh_basketball(query) if t.strip()]
    conn = verify_and_open_runtime_sqlite_ro(db_path, expected_sha256=expected_sha256)
    try:
        # Strict visibility pre-filter BEFORE returning any row (INV-17 == 0)
        allow_internal = str(tier or "public").strip().lower() in ("club_scout", "owner")
        vis_clause = "" if allow_internal else "AND LOWER(m.visibility) != 'internal_full'"
        rows: List[Tuple[str, ...]] = []
        if tokens and _has_sqlite_fts5():
            fts_expr = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in tokens[:12])
            try:
                rows = conn.execute(
                    f"""
                    SELECT m.doc_json
                    FROM evidence_fts f
                    JOIN evidence_meta m ON m.source_id = f.source_id
                    WHERE evidence_fts MATCH ?
                    {vis_clause}
                    LIMIT ?
                    """,
                    (fts_expr, max(1, int(limit) * 4)),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
        if not rows:
            rows = conn.execute(
                f"SELECT m.doc_json FROM evidence_meta m WHERE 1=1 {vis_clause} LIMIT ?",
                (max(1, int(limit) * 8),),
            ).fetchall()
        docs: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for (doc_json,) in rows:
            try:
                doc = json.loads(doc_json)
            except ValueError:
                continue
            if not isinstance(doc, Mapping):
                continue
            if not tier_can_access_doc(doc, tier):
                continue
            sid = str(doc.get("source_id") or doc.get("chunk_id") or "")
            if sid and sid in seen:
                continue
            if sid:
                seen.add(sid)
            docs.append(dict(doc))
        return docs
    finally:
        conn.close()


def query_game_logs_ro(
    db_path: Path,
    *,
    person_uid: Optional[str] = None,
    season: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    tier: str = "public",
    expected_sha256: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Read-only SQLite query for game logs filtered by person/season/date & tier."""
    conn = verify_and_open_runtime_sqlite_ro(db_path, expected_sha256=expected_sha256)
    try:
        clauses: List[str] = ["1=1"]
        params: List[Any] = []
        if person_uid:
            clauses.append("person_uid = ?")
            params.append(str(person_uid).strip())
        if season:
            clauses.append("season = ?")
            params.append(str(season).strip())
        if date_from:
            clauses.append("game_date >= ?")
            params.append(str(date_from).strip())
        if date_to:
            clauses.append("game_date <= ?")
            params.append(str(date_to).strip())
        sql = f"SELECT row_json FROM game_logs_indexed WHERE {' AND '.join(clauses)} ORDER BY game_date ASC, game_id ASC"
        out: List[Dict[str, Any]] = []
        for (raw,) in conn.execute(sql, params).fetchall():
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, Mapping) and stat_visible_to_tier(obj, tier):
                out.append(dict(obj))
        return out
    finally:
        conn.close()


def query_roster_events_ro(
    db_path: Path,
    *,
    person_uid: Optional[str] = None,
    organization_id: Optional[str] = None,
    season: Optional[str] = None,
    expected_sha256: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Read-only SQLite query for roster_change_events."""
    conn = verify_and_open_runtime_sqlite_ro(db_path, expected_sha256=expected_sha256)
    try:
        clauses: List[str] = ["1=1"]
        params: List[Any] = []
        if person_uid:
            clauses.append("person_uid = ?")
            params.append(str(person_uid).strip())
        if organization_id:
            clauses.append("organization_id = ?")
            params.append(str(organization_id).strip())
        if season:
            clauses.append("season = ?")
            params.append(str(season).strip())
        sql = f"SELECT row_json FROM roster_events_indexed WHERE {' AND '.join(clauses)} ORDER BY event_date DESC, event_id ASC"
        out: List[Dict[str, Any]] = []
        for (raw,) in conn.execute(sql, params).fetchall():
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, Mapping):
                out.append(dict(obj))
        return out
    finally:
        conn.close()


def _doc_allowed_for_low_tier(doc: Mapping[str, Any]) -> bool:
    """Unified fail-closed visibility gate for public / club_media tiers (INV-17)."""
    urs = str(doc.get("usage_rights_stage") or "").strip().upper()
    if urs == "INTERNAL_MODEL_ALLOWED":
        return False
    if doc.get("explicit_export_denied") is True:
        return False
    rights = doc.get("rights")
    if isinstance(rights, Mapping) and rights.get("public_export_allowed") is False:
        return False
    has_raw_vis = "raw_visibility" in doc and doc.get("raw_visibility") is not None
    src_vis = str(doc.get("raw_visibility") if has_raw_vis else (doc.get("visibility") or "public_safe")).strip().lower()
    if src_vis == "internal_full":
        return False
    if not has_raw_vis and doc.get("public_export_allowed") is False and urs != "METADATA_LINK_ONLY":
        return False
    if urs and urs not in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED", "METADATA_LINK_ONLY"):
        return False
    return True


def load_evidence_meta_ro(
    db_path: Path,
    *,
    expected_sha256: Optional[str] = None,
    allow_internal: bool = False,
) -> List[Dict[str, Any]]:
    """Read evidence docs from runtime_index.sqlite3 in mode=ro with strict tier filtering."""
    conn = verify_and_open_runtime_sqlite_ro(db_path, expected_sha256=expected_sha256)
    try:
        if allow_internal:
            cur = conn.execute("SELECT doc_json FROM evidence_meta ORDER BY rowid_id ASC")
        else:
            cur = conn.execute(
                """
                SELECT doc_json FROM evidence_meta
                WHERE UPPER(COALESCE(usage_rights_stage, '')) != 'INTERNAL_MODEL_ALLOWED'
                ORDER BY rowid_id ASC
                """
            )
        out: List[Dict[str, Any]] = []
        for (raw_json,) in cur.fetchall():
            try:
                obj = json.loads(raw_json)
            except ValueError:
                continue
            if not isinstance(obj, Mapping):
                continue
            if not allow_internal and not _doc_allowed_for_low_tier(obj):
                continue
            d = dict(obj)
            if not allow_internal and str(d.get("usage_rights_stage") or "").strip().upper() == "METADATA_LINK_ONLY":
                for k in ("text", "content", "short_excerpt", "excerpt", "summary", "snippet", "body", "paragraphs"):
                    d.pop(k, None)
            out.append(d)
        return out
    finally:
        conn.close()

def query_injury_events_ro(
    db_path: Path,
    *,
    person_uid: Optional[str] = None,
    organization_id: Optional[str] = None,
    season: Optional[str] = None,
    expected_sha256: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Read-only SQLite query for injury_availability_events."""
    conn = verify_and_open_runtime_sqlite_ro(db_path, expected_sha256=expected_sha256)
    try:
        clauses: List[str] = ["1=1"]
        params: List[Any] = []
        if person_uid:
            clauses.append("person_uid = ?")
            params.append(str(person_uid).strip())
        if organization_id:
            clauses.append("organization_id = ?")
            params.append(str(organization_id).strip())
        if season:
            clauses.append("(season IS NULL OR season = '' OR season = ?)")
            params.append(str(season).strip())
        sql = (
            f"SELECT row_json FROM injury_availability_events "
            f"WHERE {' AND '.join(clauses)} ORDER BY event_date DESC, event_id ASC"
        )
        out: List[Dict[str, Any]] = []
        for (raw,) in conn.execute(sql, params).fetchall():
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, Mapping):
                out.append(dict(obj))
        return out
    finally:
        conn.close()

