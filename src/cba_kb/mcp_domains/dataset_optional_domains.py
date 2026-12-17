"""Optional v3.1..v3.3 snapshot domain loaders, pure-memory/SQLite homologous injury queries & tarball extraction (REQ-281).

Pre-split from ``dataset.py`` to enforce ``mcp_domains/*.py <= 1,200`` lines while ensuring
100% identity between SQLite ``mode=ro`` queries and pure-memory ``KnowledgeDataset`` fallback.
"""
from __future__ import annotations

import io
from pathlib import Path, PurePosixPath
import tarfile
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .availability_and_injuries import (
    annotate_injury_events_with_appearances,
    fuse_injury_and_official_events,
    injury_event_visible_to_tier,
    parse_iso_ymd_strict,
    project_injury_event_for_tier,
)
from .definitions import (
    DEFAULT_MAX_COMPRESSED_BYTES,
    DEFAULT_MAX_EXTRACTED_BYTES,
    DEFAULT_MAX_MEMBERS,
)
from .stats_bridge import (
    _parse_json_bytes,
    _parse_json_or_jsonl_bytes,
    _validate_tar_member_name,
)


def extract_optional_domain_rows(
    files: Mapping[str, bytes],
    *,
    official_events: Any = None,
) -> Dict[str, Any]:
    """Extract optional v3.1..v3.3 extension domains safely (always using row.get('person_uid'))."""
    grassroots_registrations_2025: List[Dict[str, Any]] = []
    ext_ids_map: Dict[str, Dict[str, Any]] = {}
    rce_rows: List[Dict[str, Any]] = []
    raw_injury_rows: List[Dict[str, Any]] = []
    cross_season_game_logs: List[Dict[str, Any]] = []
    person_relationships: List[Dict[str, Any]] = []
    resolver_decisions: List[Dict[str, Any]] = []
    unmerge_rows: List[Dict[str, Any]] = []
    withheld_anomalies: List[Dict[str, Any]] = []
    rev_rows: List[Dict[str, Any]] = []
    del_rows: List[Dict[str, Any]] = []
    active_status_reconcile_signals: Dict[str, Any] = {}
    has_v33_injury_extension = False

    for rel_path in sorted(files.keys()):
        data = files[rel_path]
        posix = PurePosixPath(rel_path.replace("\\", "/"))
        fname_low = posix.name.lower()
        parent_names = {p.lower() for p in posix.parts[:-1]}

        if fname_low in ("grassroots_registrations_2025.jsonl", "grassroots_registrations_2025.json"):
            grassroots_registrations_2025.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low == "external_entity_ids.jsonl":
            for _er in _parse_json_or_jsonl_bytes(data):
                if isinstance(_er, Mapping):
                    _euid = str(_er.get("person_uid") or "").strip()
                    if _euid:
                        ext_ids_map[_euid] = dict(_er)
        elif fname_low == "roster_change_events.jsonl":
            rce_rows.extend(dict(_rr) for _rr in _parse_json_or_jsonl_bytes(data) if isinstance(_rr, Mapping))
        elif fname_low in ("injury_availability_events.jsonl", "injury_availability_events.json"):
            for _ir in _parse_json_or_jsonl_bytes(data):
                if isinstance(_ir, Mapping):
                    row_copy = dict(_ir)
                    if str(row_copy.get("source_table") or "injury_availability_events") != "official_events":
                        has_v33_injury_extension = True
                    raw_injury_rows.append(row_copy)
        elif fname_low in ("public_rights_revocations.jsonl", "revocations.jsonl"):
            rev_rows.extend(dict(_rv) for _rv in _parse_json_or_jsonl_bytes(data) if isinstance(_rv, Mapping))
        elif fname_low in ("source_deletions.jsonl", "deletions.jsonl"):
            del_rows.extend(dict(_dl) for _dl in _parse_json_or_jsonl_bytes(data) if isinstance(_dl, Mapping))
        elif "game_logs_by_season" in parent_names and fname_low.endswith(".jsonl"):
            cross_season_game_logs.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("person_relationships.jsonl", "person_relationships.json"):
            person_relationships.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("resolver_decisions.jsonl", "resolver_decisions.json"):
            resolver_decisions.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("identity_unmerge_ledger.jsonl", "identity_unmerge_ledger.json"):
            unmerge_rows.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("withheld_anomalies.jsonl", "withheld_anomalies.json"):
            withheld_anomalies.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low == "active_status_reconcile_signals.json":
            try:
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    active_status_reconcile_signals = parsed
            except (ValueError, UnicodeDecodeError):
                active_status_reconcile_signals = {}

    official_rows_for_fusion: List[Dict[str, Any]] = []
    if official_events is not None and hasattr(official_events, "select"):
        try:
            sel_pub, _ = official_events.select({}, "public", None)
            pub_ids = {str(r.get("event_id") or "") for r in sel_pub if isinstance(r, Mapping)}
            sel_all, _ = official_events.select({}, "owner", None)
            for r in sel_all:
                if not isinstance(r, Mapping):
                    continue
                rc = dict(r)
                if str(rc.get("event_id") or "") in pub_ids:
                    rc.setdefault("visibility", "public_safe")
                    rc.setdefault("public_export_allowed", True)
                else:
                    rc.setdefault("visibility", "internal_full")
                    rc["public_export_allowed"] = False
                official_rows_for_fusion.append(rc)
        except Exception:
            official_rows_for_fusion = []

    fused_injury_events = fuse_injury_and_official_events(
        raw_injury_rows,
        official_rows_for_fusion,
        revocations=rev_rows,
        deletions=del_rows,
    )
    return {
        "grassroots_registrations_2025": grassroots_registrations_2025,
        "external_entity_ids": ext_ids_map,
        "roster_change_events": rce_rows,
        "raw_injury_availability_events": raw_injury_rows,
        "injury_availability_events": fused_injury_events,
        "has_v33_injury_extension": has_v33_injury_extension,
        "cross_season_game_logs": cross_season_game_logs,
        "person_relationships": person_relationships,
        "resolver_decisions": resolver_decisions,
        "unmerge_rows": unmerge_rows,
        "withheld_anomalies": withheld_anomalies,
        "active_status_reconcile_signals": active_status_reconcile_signals,
    }


def query_dataset_injury_events(
    dataset: Any,
    *,
    person_uid: Optional[str] = None,
    organization_id: Optional[str] = None,
    season: Optional[str] = None,
    as_of_ymd: Optional[str] = None,
    as_of_game: Optional[Tuple[str, str]] = None,
    played_game_rows: Sequence[Mapping[str, Any]] = (),
    match_results: Optional[Sequence[Mapping[str, Any]]] = None,
    tier: str = "public",
) -> List[Dict[str, Any]]:
    """Query injury events via runtime_index.sqlite3 (mode=ro) or pure-memory fallback identically."""
    uid_s = str(person_uid or "").strip() or None
    oid_s = str(organization_id or "").strip() or None
    sea_s = str(season or "").strip() or None
    eff_ymd = parse_iso_ymd_strict(as_of_ymd) or (
        parse_iso_ymd_strict(as_of_game[0]) if as_of_game is not None else None
    )
    eff_tier = str(tier or "public").strip().lower()
    eff_matches = match_results if match_results is not None else getattr(dataset, "match_results", None)

    sq_path = getattr(dataset, "_runtime_sqlite_path", None)
    # runtime_index.sqlite3 stores strictly PUBLIC_SAFE non-revoked/non-deleted injury events;
    # higher tiers merge authorized overlay rows from in-memory dataset.injury_availability_events.
    if eff_tier == "public" and sq_path is not None and Path(sq_path).is_file():
        from ..runtime_sqlite import query_injury_events_ro

        raw_candidates = query_injury_events_ro(
            Path(sq_path),
            person_uid=uid_s,
            organization_id=oid_s,
            season=sea_s,
            expected_sha256=getattr(dataset, "_runtime_sqlite_sha256", None),
        )
        base_rows = [
            project_injury_event_for_tier(r, eff_tier)
            for r in raw_candidates
            if injury_event_visible_to_tier(r, eff_tier)
        ]
    else:
        mem_rows = getattr(dataset, "injury_availability_events", ()) or ()
        base_rows = []
        for raw in mem_rows:
            if not isinstance(raw, Mapping) or not injury_event_visible_to_tier(raw, eff_tier):
                continue
            r_uid = str(raw.get("person_uid") or "").strip()
            r_oid = str(raw.get("organization_id") or "").strip()
            r_sea = str(raw.get("season") or "").strip()
            if uid_s and r_uid != uid_s:
                continue
            if oid_s and r_oid != oid_s:
                continue
            if sea_s and r_sea and r_sea != sea_s:
                continue
            base_rows.append(project_injury_event_for_tier(raw, eff_tier))
        base_rows.sort(key=lambda r: str(r.get("event_id") or ""))
        base_rows.sort(key=lambda r: str(r.get("event_date") or ""), reverse=True)

    if uid_s:
        annotated, _, _ = annotate_injury_events_with_appearances(
            base_rows,
            played_game_rows,
            as_of_ymd=eff_ymd,
            as_of_game=as_of_game,
            match_results=eff_matches,
        )
        return annotated

    filtered: List[Dict[str, Any]] = []
    for ev in base_rows:
        ed = parse_iso_ymd_strict(ev.get("event_date")) or ""
        if eff_ymd and ed and ed > eff_ymd:
            continue
        item = dict(ev)
        item["mutates_registration_status"] = False
        item.setdefault(
            "resolution_status",
            "SUPERSEDED_BY_APPEARANCE" if str(item.get("availability_code") or "").upper() == "RETURNED_TO_PLAY" else "ACTIVE",
        )
        filtered.append(item)
    return filtered


def extract_verified_bundle_tarball_files(
    tarball_path: Path | str,
    *,
    max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
    max_extracted_bytes: int = DEFAULT_MAX_EXTRACTED_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
) -> Dict[str, bytes]:
    """Safe bounded tarball extraction for KnowledgeDataset.from_bundle_tarball."""
    path = Path(tarball_path)
    if not path.is_file():
        raise ValueError(f"BUNDLE_TARBALL_NOT_FOUND: {path}")
    compressed_size = path.stat().st_size
    if compressed_size > max_compressed_bytes:
        raise ValueError(f"TARBALL_COMPRESSED_SIZE_EXCEEDED: {compressed_size} > {max_compressed_bytes}")

    files: Dict[str, bytes] = {}
    total_extracted = 0
    member_count = 0

    with tarfile.open(path, "r:*") as tf:
        for member in tf:
            member_count += 1
            if member_count > max_members:
                raise ValueError(f"TARBALL_TOO_MANY_MEMBERS: > {max_members}")
            if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
                raise ValueError(f"UNSAFE_TAR_MEMBER_TYPE: {member.name!r}")
            clean_name = _validate_tar_member_name(member.name)
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError(f"UNSUPPORTED_TAR_MEMBER: {member.name!r}")
            if member.size < 0 or member.size > max_extracted_bytes:
                raise ValueError(f"TARBALL_MEMBER_TOO_LARGE: {member.name!r}")
            extracted_stream = tf.extractfile(member)
            if extracted_stream is None:
                continue
            buf = io.BytesIO()
            while True:
                chunk = extracted_stream.read(65536)
                if not chunk:
                    break
                total_extracted += len(chunk)
                if total_extracted > max_extracted_bytes:
                    raise ValueError(f"TARBALL_EXTRACTED_SIZE_EXCEEDED: > {max_extracted_bytes}")
                buf.write(chunk)
            files[clean_name] = buf.getvalue()
    return files


def populate_person_pinyin_indexes(
    persons: Sequence[Mapping[str, Any]],
    pinyin_lookup: Any,
    person_by_pinyin: Dict[str, List[str]],
    person_by_initials: Dict[str, List[str]],
) -> None:
    """Cross-index v0.7.9 pinyin_lookup.json['persons'] against registered PERS-* identities."""
    from .stats_bridge import _normalize_text

    persons_pl = pinyin_lookup.get("persons") if isinstance(pinyin_lookup, Mapping) else None
    if not isinstance(persons_pl, Mapping):
        return
    uids_by_name: Dict[str, List[str]] = {}
    for p in persons:
        uid = str(p.get("person_uid") or "").strip()
        if not uid:
            continue
        for nm in (p.get("canonical_name"), *(p.get("aliases") or ())):
            norm_nm = _normalize_text(nm)
            if norm_nm:
                uids_by_name.setdefault(norm_nm, [])
                if uid not in uids_by_name[norm_nm]:
                    uids_by_name[norm_nm].append(uid)
    for p_name, entry in persons_pl.items():
        if not isinstance(p_name, str) or not isinstance(entry, Mapping):
            continue
        matched_uids = uids_by_name.get(_normalize_text(p_name), [])
        if not matched_uids:
            continue
        fp = _normalize_text(entry.get("full_pinyin"))
        ini = _normalize_text(entry.get("initials"))
        for uid in matched_uids:
            if fp and len(fp) >= 2:
                lst = person_by_pinyin.setdefault(fp, [])
                if uid not in lst:
                    lst.append(uid)
            if ini and len(ini) >= 2:
                lst = person_by_initials.setdefault(ini, [])
                if uid not in lst:
                    lst.append(uid)
