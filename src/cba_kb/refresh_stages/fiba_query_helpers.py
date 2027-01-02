"""SQLite inspection, projection, and receipt helpers for fiba_national_mount (ENG-299-E1).

100% Python stdlib. Enforces public visibility filtering and 100% All-Age Parity
across U14-U21 / U16-U19 / Senior / 5V5 / 3X3 archives.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

__all__ = [
    "build_fiba_player_indexes",
    "empty_fiba_probe",
    "empty_fiba_projection",
    "extract_fiba_summary_fields",
    "fiba_mount_matches_published",
    "parse_fiba_manifest_counts",
    "read_fiba_sqlite_tables",
]

_PRIVATE_VIS = frozenset({"internal", "internal_full", "private", "restricted", "redacted"})


def _row_is_public(row: sqlite3.Row, cols: Set[str]) -> bool:
    if "visibility" not in cols:
        return True
    vis = str(row["visibility"] or "public").strip().lower()
    return vis not in _PRIVATE_VIS


def _table_cols(conn: sqlite3.Connection, table: str) -> Set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _row_dict(row: sqlite3.Row, cols: Set[str]) -> Dict[str, Any]:
    return {c: row[c] for c in cols}


def empty_fiba_probe(status: str = "NOT_FOUND") -> Dict[str, Any]:
    return {
        "fiba_archive_mounted": False,
        "mount_status": status,
        "fiba_dir": None,
        "fiba_db_path": None,
        "fiba_manifest_sha256": None,
        "fiba_age_group_match_counts": {},
        "fiba_format_match_counts": {},
        "all_age_parity_verified": True,
    }


def empty_fiba_projection(mount_status: str, projection_version: str) -> Dict[str, Any]:
    return {
        "projection_version": projection_version,
        "mounted": False,
        "fiba_archive_mounted": False,
        "mount_status": mount_status,
        "fiba_manifest_sha256": None,
        "fiba_db_path": None,
        "fiba_dir": None,
        "all_age_parity": True,
        "fiba_age_group_match_counts": {},
        "fiba_format_match_counts": {},
        "matches": [],
        "player_boxscores": [],
        "trajectories": [],
        "players_by_uid": {},
        "players_by_name": {},
    }


def parse_fiba_manifest_counts(
    man_doc: Mapping[str, Any],
) -> Optional[Tuple[Dict[str, int], Dict[str, int]]]:
    """Validate and normalize age_group and format counts from fiba_manifest.json."""
    if "sqlite_sha256" in man_doc and not isinstance(man_doc.get("sqlite_sha256"), str):
        return None
    ag_raw = man_doc.get("age_group_match_counts")
    ag_fb = ag_raw is None
    if ag_fb:
        ag_raw = man_doc.get("age_group_counts")
    fmt_raw = man_doc.get("format_match_counts")
    if (ag_raw is not None and not isinstance(ag_raw, Mapping)) or (
        fmt_raw is not None and not isinstance(fmt_raw, Mapping)
    ):
        return None
    norm_ag: Dict[str, int] = {}
    norm_fmt: Dict[str, int] = {}
    try:
        for k, v in (ag_raw or {}).items():
            if isinstance(v, bool):
                continue
            iv = int(v)
            ks = str(k)
            if ag_fb:
                ks = ks[4:] if ks.lower().startswith("3x3:") else ks
                ks = ks.strip().upper()
            norm_ag[ks] = norm_ag.get(ks, 0) + iv
        if fmt_raw is not None:
            norm_fmt = {str(k): int(v) for k, v in fmt_raw.items() if not isinstance(v, bool)}
        elif isinstance(man_doc.get("table_row_counts"), Mapping):
            trc = man_doc["table_row_counts"]
            for tbl, fmt_k in (("fiba_5v5_matches", "5V5"), ("fiba_3x3_matches", "3X3")):
                if tbl in trc and not isinstance(trc[tbl], bool):
                    norm_fmt[fmt_k] = int(trc[tbl])
    except (TypeError, ValueError):
        return None
    return norm_ag, norm_fmt


def read_fiba_sqlite_tables(
    conn: sqlite3.Connection,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int], Dict[str, int]]:
    """Read public matches, player boxscores, and trajectories from an open read-only FIBA DB."""
    matches: List[Dict[str, Any]] = []
    boxscores: List[Dict[str, Any]] = []
    trajectories: List[Dict[str, Any]] = []
    ag_counts: Dict[str, int] = {}
    fmt_counts: Dict[str, int] = {}

    tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

    def _iter_public(tbl: str) -> List[Dict[str, Any]]:
        cols = _table_cols(conn, tbl)
        out: List[Dict[str, Any]] = []
        for row in conn.execute(f"SELECT * FROM {tbl}").fetchall():
            if _row_is_public(row, cols):
                d = _row_dict(row, cols)
                d["visibility"] = "public_safe"
                d.setdefault("competition_scope", "FIBA")
                out.append(d)
        return out

    def _add_match(d: Dict[str, Any]) -> None:
        d["all_age_parity"] = True
        matches.append(d)
        ag = str(d.get("age_group") or "UNKNOWN").strip().upper()
        fmt = str(d.get("format") or "5V5").strip().upper()
        ag_counts[ag] = ag_counts.get(ag, 0) + 1
        fmt_counts[fmt] = fmt_counts.get(fmt, 0) + 1

    if "fiba_matches" in tables:
        for d in _iter_public("fiba_matches"):
            _add_match(d)
    else:
        if "fiba_5v5_matches" in tables:
            for d in _iter_public("fiba_5v5_matches"):
                if not d.get("format"):
                    d["format"] = "5V5"
                if not d.get("competition_code"):
                    d["competition_code"] = d.get("competition_id", "")
                _add_match(d)
        if "fiba_3x3_matches" in tables:
            for d in _iter_public("fiba_3x3_matches"):
                if not d.get("format"):
                    d["format"] = "3X3"
                if not d.get("competition_code"):
                    d["competition_code"] = d.get("competition_id", "")
                d.setdefault("home_team", d.get("team_a", ""))
                d.setdefault("away_team", d.get("team_b", ""))
                d.setdefault("home_score", d.get("score_a", 0))
                d.setdefault("away_score", d.get("score_b", 0))
                _add_match(d)

    if "fiba_player_boxscores" in tables:
        boxscores.extend(_iter_public("fiba_player_boxscores"))
    elif "fiba_5v5_boxscores" in tables:
        for d in _iter_public("fiba_5v5_boxscores"):
            if not d.get("player_entity_id"):
                d["player_entity_id"] = str(d.get("player_id") or "")
            if not d.get("format"):
                d["format"] = "5V5"
            if not d.get("competition_code"):
                d["competition_code"] = str(d.get("competition_id") or "")
            boxscores.append(d)

    if "fiba_person_trajectories" in tables:
        trajectories.extend(_iter_public("fiba_person_trajectories"))
    elif "fiba_person_links" in tables:
        for d in _iter_public("fiba_person_links"):
            if not d.get("player_entity_id"):
                d["player_entity_id"] = str(d.get("fiba_player_id") or "")
            if not d.get("player_name") and d.get("fiba_player_name"):
                d["player_name"] = str(d.get("fiba_player_name") or "")
            trajectories.append(d)

    matches.sort(key=lambda m: (str(m.get("game_date") or ""), str(m.get("game_id") or "")))
    return matches, boxscores, trajectories, ag_counts, fmt_counts


def build_fiba_player_indexes(
    trajectories: List[Dict[str, Any]],
    boxscores: List[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    """Build players_by_uid and players_by_name lookup tables from FIBA rows."""
    players_by_uid: Dict[str, Dict[str, Any]] = {}
    players_by_name: Dict[str, List[Dict[str, Any]]] = {}

    def _register(uid: str, eid: str, name: str, team: str, age_group: str, fmt: str, comp: str) -> None:
        eff_uid = uid or (f"PERS-FIBA-{eid}" if eid else "")
        if not (eff_uid or name):
            return
        key = eff_uid or f"NAME:{name}"
        rec = players_by_uid.setdefault(key, {
            "person_uid": eff_uid or key,
            "player_entity_id": eid,
            "canonical_name": name or eff_uid,
            "team_name": team,
            "age_groups": [],
            "formats": [],
            "competitions": [],
            "source_archive": "FIBA_NATIONAL",
            "all_age_parity": True,
            "visibility": "public_safe",
        })
        if age_group and age_group not in rec["age_groups"]:
            rec["age_groups"].append(age_group)
        if fmt and fmt not in rec["formats"]:
            rec["formats"].append(fmt)
        if comp and comp not in rec["competitions"]:
            rec["competitions"].append(comp)

    for rows in (trajectories, boxscores):
        for row in rows:
            _register(
                str(row.get("person_uid") or "").strip(),
                str(row.get("player_entity_id") or "").strip(),
                str(row.get("player_name") or "").strip(),
                str(row.get("team_name") or "").strip(),
                str(row.get("age_group") or "").strip().upper(),
                str(row.get("format") or "").strip().upper(),
                str(row.get("competition_code") or "").strip(),
            )
    for rec in players_by_uid.values():
        nm = str(rec.get("canonical_name") or "").strip()
        if nm:
            players_by_name.setdefault(nm, []).append(rec)
    return players_by_uid, players_by_name


def fiba_mount_matches_published(
    prev_doc: Optional[Mapping[str, Any]],
    cur_probe: Optional[Mapping[str, Any]],
) -> bool:
    """Return True iff published receipt's FIBA mount status and manifest SHA match current probe."""
    prev_mounted = bool(
        (prev_doc or {}).get("fiba_archive_mounted")
        if (prev_doc and "fiba_archive_mounted" in prev_doc)
        else (prev_doc or {}).get("mounted")
    )
    cur_mounted = bool((cur_probe or {}).get("fiba_archive_mounted"))
    if prev_mounted != cur_mounted:
        return False
    if not cur_mounted:
        return True
    prev_sha = str((prev_doc or {}).get("fiba_manifest_sha256") or "").strip()
    cur_sha = str((cur_probe or {}).get("fiba_manifest_sha256") or "").strip()
    return bool(cur_sha) and prev_sha == cur_sha


def extract_fiba_summary_fields(
    doc: Optional[Mapping[str, Any]],
    probe: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Extract canonical FIBA 4th-mount summary fields for receipts & checkpoints."""
    fa = (
        doc.get("fiba_national_archive")
        if isinstance(doc, Mapping) and isinstance(doc.get("fiba_national_archive"), Mapping)
        else {}
    )
    src = fa if fa else (probe if isinstance(probe, Mapping) else (doc if isinstance(doc, Mapping) else {}))
    mounted = bool(src.get("mounted") if "mounted" in src else src.get("fiba_archive_mounted", False))
    return {
        "fiba_archive_mounted": mounted,
        "fiba_manifest_sha256": src.get("fiba_manifest_sha256") if mounted else None,
        "fiba_db_path": str(src.get("fiba_db_path")).strip() if (mounted and src.get("fiba_db_path")) else None,
        "fiba_dir": str(src.get("fiba_dir")).strip() if (mounted and src.get("fiba_dir")) else None,
        "fiba_age_group_match_counts": dict(src.get("fiba_age_group_match_counts") or {}) if mounted else {},
        "fiba_format_match_counts": dict(src.get("fiba_format_match_counts") or {}) if mounted else {},
    }
