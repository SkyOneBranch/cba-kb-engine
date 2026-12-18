"""Optional v3.1..v3.4 snapshot domain loaders, core file parser, foreign roster bridging & pinyin indexing (REQ-282).

Pre-split from ``dataset.py`` & ``roster_and_origins.py`` (ENG-282-E0) to enforce ``mcp_domains/*.py <= 950``
lines while ensuring 100% identity between SQLite ``mode=ro`` queries and pure-memory ``KnowledgeDataset`` fallback.
"""
from __future__ import annotations

import copy
import re
import io
from pathlib import Path, PurePosixPath
import tarfile
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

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
    _normalize_text,
    _parse_csv_bytes,
    _parse_json_bytes,
    _parse_json_or_jsonl_bytes,
    _validate_tar_member_name,
)


def parse_core_dataset_files(files: Mapping[str, bytes]) -> Dict[str, Any]:
    """Parse core snapshot JSON/JSONL/CSV members into normalized Python collections."""
    persons: List[Dict[str, Any]] = []
    bio_profiles: Dict[str, Dict[str, Any]] = {}
    organizations: List[Dict[str, Any]] = []
    master_rows: List[Dict[str, Any]] = []
    foreign_rows: List[Dict[str, Any]] = []
    season_stats: List[Dict[str, Any]] = []
    game_logs: List[Dict[str, Any]] = []
    stories: List[Dict[str, Any]] = []
    roster_ledger: List[Dict[str, Any]] = []
    registration_time_slices: List[Dict[str, Any]] = []
    coach_role_facets: Dict[str, Any] = {}
    overseas_tenures: List[Dict[str, Any]] = []
    youth_tenures: List[Dict[str, Any]] = []
    coverage_ledger: Dict[str, Any] = {}
    operational_checkpoint: Dict[str, Any] = {}
    shenzhen_pilot_context: Dict[str, Any] = {}
    club_contexts: Dict[str, Dict[str, Any]] = {}
    social_profiles: List[Dict[str, Any]] = []
    social_posts: List[Dict[str, Any]] = []
    pinyin_lookup: Dict[str, Any] = {}
    club_season_standings: List[Dict[str, Any]] = []
    club_honors: Dict[str, Any] = {}
    evidence_docs: Optional[List[Dict[str, Any]]] = None
    changes_ledger: Optional[Dict[str, Any]] = None
    match_results: List[Dict[str, Any]] = []
    physical_combine_metrics: List[Dict[str, Any]] = []
    content_envelopes: List[Dict[str, Any]] = []
    news_articles: List[Dict[str, Any]] = []

    for rel_path in sorted(files.keys()):
        data = files[rel_path]
        posix = PurePosixPath(rel_path.replace("\\", "/"))
        fname_low = posix.name.lower()
        parent_names = {p.lower() for p in posix.parts[:-1]}

        if fname_low == "person_registry.json":
            parsed = _parse_json_bytes(data)
            items = parsed.get("persons") if isinstance(parsed, dict) and isinstance(parsed.get("persons"), list) else parsed
            if isinstance(items, list):
                persons.extend(p for p in items if isinstance(p, dict))
        elif fname_low == "person_bio_profiles.json":
            parsed = _parse_json_bytes(data)
            raw_profiles = parsed.get("profiles") if isinstance(parsed, dict) and "profiles" in parsed else parsed
            if isinstance(raw_profiles, dict):
                for uid, prof in raw_profiles.items():
                    if isinstance(prof, dict):
                        bio_profiles[str(uid)] = prof
            elif isinstance(raw_profiles, list):
                for prof in raw_profiles:
                    if isinstance(prof, dict) and prof.get("person_uid"):
                        bio_profiles[str(prof["person_uid"])] = prof
        elif fname_low == "organization_profiles.json":
            parsed = _parse_json_bytes(data)
            items = parsed.get("organizations") if isinstance(parsed, dict) and isinstance(parsed.get("organizations"), list) else parsed
            if isinstance(items, list):
                organizations.extend(o for o in items if isinstance(o, dict))
        elif fname_low in ("master_rows.jsonl", "master_rows.json"):
            master_rows.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("foreign_rows.jsonl", "foreign_rows.json"):
            foreign_rows.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low == "master.csv" or (fname_low.endswith(".csv") and ("domestic" in fname_low or "foreign" in fname_low)):
            master_rows.extend(_parse_csv_bytes(data))
        elif "game_logs" in parent_names and (fname_low.endswith(".json") or fname_low.endswith(".jsonl")):
            game_logs.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low.startswith("season_stats") and (fname_low.endswith(".json") or fname_low.endswith(".jsonl")):
            season_stats.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("story_records.jsonl", "story_records.json"):
            stories.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("club_season_roster_ledger.jsonl", "club_season_roster_ledger.json"):
            roster_ledger.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("registration_time_slices.jsonl", "registration_time_slices.json"):
            registration_time_slices.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low == "coach_role_facets.json":
            parsed = _parse_json_bytes(data)
            if isinstance(parsed, dict):
                coach_role_facets = parsed
        elif fname_low in ("person_overseas_tenures.jsonl", "person_overseas_tenures.json"):
            overseas_tenures.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("youth_national_tenures.jsonl", "youth_national_tenures.json"):
            youth_tenures.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low == "coverage_ledger.json":
            parsed = _parse_json_bytes(data)
            if isinstance(parsed, dict):
                coverage_ledger = parsed
        elif fname_low == "operational_checkpoint.json":
            parsed = _parse_json_bytes(data)
            if isinstance(parsed, dict):
                operational_checkpoint = parsed
        elif fname_low == "shenzhen_pilot_context.json":
            parsed = _parse_json_bytes(data)
            if isinstance(parsed, dict):
                shenzhen_pilot_context = parsed
                oid = str(parsed.get("organization_id") or "ORG-CBA-SHENZHEN")
                club_contexts.setdefault(oid, {}).update(parsed)
        elif fname_low in ("club_context.json", "club_pack.json"):
            parsed = _parse_json_bytes(data)
            if isinstance(parsed, dict):
                oid = str(parsed.get("organization_id") or "").strip() or (posix.parts[-2] if len(posix.parts) >= 2 else "")
                if oid:
                    club_contexts.setdefault(oid, {}).update(parsed)
        elif fname_low == "social_profiles.json":
            parsed = _parse_json_bytes(data)
            items = parsed.get("profiles") if isinstance(parsed, dict) and isinstance(parsed.get("profiles"), list) else parsed
            if isinstance(items, list):
                social_profiles.extend(p for p in items if isinstance(p, dict))
        elif fname_low in ("social_posts.jsonl", "social_posts.json"):
            social_posts.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("content_envelopes.jsonl", "content_envelopes.json"):
            content_envelopes.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("news_articles.jsonl", "news_articles.json"):
            news_articles.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low == "pinyin_lookup.json":
            try:
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    pinyin_lookup = parsed
            except (ValueError, UnicodeDecodeError):
                pinyin_lookup = {}
        elif fname_low in ("club_season_standings.jsonl", "club_season_standings.json"):
            club_season_standings.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low == "club_honors.json":
            try:
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    club_honors = parsed
            except (ValueError, UnicodeDecodeError):
                club_honors = {}
        elif fname_low in ("evidence_corpus.jsonl", "evidence_corpus.json"):
            evidence_docs = _parse_json_or_jsonl_bytes(data)
        elif fname_low == "changes_ledger.json":
            try:
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    changes_ledger = parsed
            except (ValueError, UnicodeDecodeError):
                changes_ledger = {}
        elif fname_low in ("match_results.jsonl", "match_results.json"):
            match_results.extend(_parse_json_or_jsonl_bytes(data))
        elif fname_low in ("physical_combine_metrics.jsonl", "physical_combine_metrics.json"):
            physical_combine_metrics.extend(_parse_json_or_jsonl_bytes(data))

    return {
        "persons": persons,
        "bio_profiles": bio_profiles,
        "organizations": organizations,
        "master_rows": master_rows,
        "foreign_rows": foreign_rows,
        "season_stats": season_stats,
        "game_logs": game_logs,
        "stories": stories,
        "roster_ledger": roster_ledger,
        "registration_time_slices": registration_time_slices,
        "coach_role_facets": coach_role_facets,
        "overseas_tenures": overseas_tenures,
        "youth_tenures": youth_tenures,
        "coverage_ledger": coverage_ledger,
        "operational_checkpoint": operational_checkpoint,
        "shenzhen_pilot_context": shenzhen_pilot_context,
        "club_contexts": club_contexts,
        "social_profiles": social_profiles,
        "social_posts": social_posts,
        "pinyin_lookup": pinyin_lookup,
        "club_season_standings": club_season_standings,
        "club_honors": club_honors,
        "evidence_docs": evidence_docs,
        "changes_ledger": changes_ledger,
        "match_results": match_results,
        "physical_combine_metrics": physical_combine_metrics,
        "content_envelopes": content_envelopes,
        "news_articles": news_articles,
    }


def extract_optional_domain_rows(
    files: Mapping[str, bytes],
    *,
    official_events: Any = None,
) -> Dict[str, Any]:
    """Extract optional v3.1..v3.4 extension domains safely (always using row.get('person_uid'))."""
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
    *,
    club_registry: Any = None,
) -> None:
    """Index registered PERS-* identities by both pinyin_lookup.json and built-in stdlib syllables."""
    from ..club_registry import ClubRegistry

    reg = club_registry if club_registry is not None else ClubRegistry.builtin()
    uids_by_name: Dict[str, List[str]] = {}
    for p in persons:
        uid = str(p.get("person_uid") or "").strip()
        if not uid or uid.upper().startswith("PERS-GRASS-"):
            continue
        for nm in (p.get("canonical_name"), *(p.get("aliases") or ())):
            norm_nm = _normalize_text(nm)
            if norm_nm:
                uids_by_name.setdefault(norm_nm, [])
                if uid not in uids_by_name[norm_nm]:
                    uids_by_name[norm_nm].append(uid)
            if isinstance(nm, str) and len(norm_nm) >= 2 and not norm_nm.isascii():
                for fp in reg.derive_pinyin_candidates(nm):
                    if len(fp) >= 2:
                        lst = person_by_pinyin.setdefault(fp, [])
                        if uid not in lst:
                            lst.append(uid)
                # Derive first-letter initials from built-in char syllables
                char_inits: List[Set[str]] = []
                ok_ini = True
                for ch in norm_nm:
                    syls = getattr(reg, "_char_syllables", {}).get(ch)
                    if not syls:
                        ok_ini = False
                        break
                    char_inits.append({sy[0] for sy in syls if sy})
                if ok_ini and char_inits:
                    combos = [""]
                    for opts in char_inits:
                        combos = [pfx + c for pfx in combos for c in sorted(opts)][:16]
                    for ini_c in combos:
                        if len(ini_c) >= 2:
                            lst_i = person_by_initials.setdefault(ini_c, [])
                            if uid not in lst_i:
                                lst_i.append(uid)

    persons_pl = pinyin_lookup.get("persons") if isinstance(pinyin_lookup, Mapping) else None
    if not isinstance(persons_pl, Mapping):
        return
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


TRACKED_DATASET_ATTRS = frozenset({
    "persons", "bio_profiles", "organizations", "master_rows", "foreign_rows",
    "season_stats", "game_logs", "match_results", "club_season_standings",
    "content_envelopes", "social_posts", "news_articles", "roster_ledger",
    "raw_injury_availability_events", "injury_availability_events", "official_events",
})


class _TrackedDict(dict):
    """Dict subclass bumping a shared dataset epoch counter on any in-place mutation (REQ-282 P2-01)."""
    __slots__ = ("_epoch_cell",)

    def __init__(self, *args: Any, _epoch_cell: Optional[List[int]] = None, **kwargs: Any) -> None:
        object.__setattr__(self, "_epoch_cell", _epoch_cell if _epoch_cell is not None else [0])
        super().__init__(*args, **kwargs)

    def __setitem__(self, k: Any, v: Any) -> None:
        super().__setitem__(k, wrap_tracked_container(v, self._epoch_cell))
        self._epoch_cell[0] += 1

    def __delitem__(self, k: Any) -> None:
        super().__delitem__(k)
        self._epoch_cell[0] += 1

    def pop(self, *args: Any) -> Any:
        res = super().pop(*args)
        self._epoch_cell[0] += 1
        return res

    def popitem(self) -> Any:
        res = super().popitem()
        self._epoch_cell[0] += 1
        return res

    def clear(self) -> None:
        if len(self) > 0:
            super().clear()
            self._epoch_cell[0] += 1

    def setdefault(self, k: Any, default: Any = None) -> Any:
        if k not in self:
            self[k] = default
        return self[k]

    def update(self, *args: Any, **kwargs: Any) -> None:
        other = dict(*args, **kwargs)
        for k, v in other.items():
            super().__setitem__(k, wrap_tracked_container(v, self._epoch_cell))
        if other:
            self._epoch_cell[0] += 1

    def copy(self) -> Dict[str, Any]:
        return dict(self)

    def __deepcopy__(self, memo: Any) -> Dict[str, Any]:
        return {copy.deepcopy(k, memo): copy.deepcopy(v, memo) for k, v in self.items()}


class _TrackedList(list):
    """List subclass bumping a shared dataset epoch counter on any in-place mutation (REQ-282 P2-01)."""
    __slots__ = ("_epoch_cell",)

    def __init__(self, iterable: Any = (), *, _epoch_cell: Optional[List[int]] = None) -> None:
        object.__setattr__(self, "_epoch_cell", _epoch_cell if _epoch_cell is not None else [0])
        super().__init__(iterable)

    def __setitem__(self, idx: Any, val: Any) -> None:
        wrapped = [wrap_tracked_container(x, self._epoch_cell) for x in val] if isinstance(idx, slice) else wrap_tracked_container(val, self._epoch_cell)
        super().__setitem__(idx, wrapped)
        self._epoch_cell[0] += 1

    def __delitem__(self, idx: Any) -> None:
        super().__delitem__(idx)
        self._epoch_cell[0] += 1

    def append(self, val: Any) -> None:
        super().append(wrap_tracked_container(val, self._epoch_cell))
        self._epoch_cell[0] += 1

    def extend(self, iterable: Any) -> None:
        items = [wrap_tracked_container(x, self._epoch_cell) for x in iterable]
        super().extend(items)
        if items:
            self._epoch_cell[0] += 1

    def insert(self, idx: int, val: Any) -> None:
        super().insert(idx, wrap_tracked_container(val, self._epoch_cell))
        self._epoch_cell[0] += 1

    def pop(self, *args: Any) -> Any:
        res = super().pop(*args)
        self._epoch_cell[0] += 1
        return res

    def remove(self, val: Any) -> None:
        super().remove(val)
        self._epoch_cell[0] += 1

    def clear(self) -> None:
        if len(self) > 0:
            super().clear()
            self._epoch_cell[0] += 1

    def sort(self, *args: Any, **kwargs: Any) -> None:
        super().sort(*args, **kwargs)
        self._epoch_cell[0] += 1

    def reverse(self) -> None:
        super().reverse()
        self._epoch_cell[0] += 1

    def __iadd__(self, iterable: Any) -> "_TrackedList":
        self.extend(iterable)
        return self

    def copy(self) -> List[Any]:
        return list(self)

    def __deepcopy__(self, memo: Any) -> List[Any]:
        return [copy.deepcopy(x, memo) for x in self]


def wrap_tracked_container(val: Any, epoch_cell: List[int]) -> Any:
    if type(val) is dict or isinstance(val, _TrackedDict):
        td = _TrackedDict(_epoch_cell=epoch_cell)
        for k, v in val.items():
            dict.__setitem__(td, k, wrap_tracked_container(v, epoch_cell))
        return td
    if type(val) is list or isinstance(val, _TrackedList):
        return _TrackedList((wrap_tracked_container(x, epoch_cell) for x in val), _epoch_cell=epoch_cell)
    return val


_INACTIVE_ROSTER_STATUSES = frozenset({
    "DEPARTED",
    "DEPARTED_OR_TRANSFERRED",
    "WAIVED",
    "TRANSFERRED",
    "CANCELLED",
})
_EN_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})


def _expand_season_range(s_start: str, s_end: str) -> List[str]:
    m1 = re.match(r"^(\d{4})-\d{4}$", s_start.strip())
    m2 = re.match(r"^(\d{4})-\d{4}$", s_end.strip())
    if not (m1 and m2):
        return [s for s in (s_start.strip(), s_end.strip()) if s]
    y1, y2 = int(m1.group(1)), int(m2.group(1))
    if y2 < y1 or (y2 - y1) > 25:
        return [s_start.strip(), s_end.strip()]
    return [f"{yr}-{yr + 1}" for yr in range(y1, y2 + 1)]


def bridge_active_foreign_rows_to_persons(
    foreign_rows: Sequence[Mapping[str, Any]],
    *,
    persons: Sequence[Mapping[str, Any]],
    organizations: Sequence[Mapping[str, Any]] = (),
    roster_ledger: Sequence[Mapping[str, Any]] = (),
    season_stats: Sequence[Mapping[str, Any]] = (),
    game_logs: Sequence[Mapping[str, Any]] = (),
) -> List[Dict[str, Any]]:
    """Deterministically bridge unanchored foreign_rows to unique club-season PERS-* identities (ENG-282-E2)."""
    from ..club_registry import ClubRegistry, _norm as _cnorm

    reg = ClubRegistry(organizations) if organizations else ClubRegistry.builtin()
    out = [copy.deepcopy(dict(r)) for r in (foreign_rows or ()) if isinstance(r, Mapping)]
    if not out or not persons:
        return out

    def _resolve_oid(val: Any, sea: Optional[str] = None) -> str:
        sv = str(val or "").strip()
        if not sv:
            return ""
        if sv.upper().startswith("ORG-CBA-"):
            return sv.upper()
        cres = reg.resolve_strict(sv, season=sea)
        return cres.organization_id if (cres.is_resolved and cres.organization_id) else ""

    for r in out:
        oid = str(r.get("organization_id") or "").strip().upper()
        if not oid.startswith("ORG-CBA-"):
            sea = str(r.get("season") or "").strip() or None
            for ck in ("organization_id", "club_official", "organization_name", "club"):
                resolved = _resolve_oid(r.get(ck), sea)
                if resolved:
                    r["organization_id"] = resolved
                    break

    dated_org_seasons: Dict[str, Set[Tuple[str, str]]] = {}
    undated_current_orgs: Dict[str, Set[str]] = {}
    valid_persons: Dict[str, Mapping[str, Any]] = {}
    for p in persons:
        if not isinstance(p, Mapping):
            continue
        uid = str(p.get("person_uid") or "").strip()
        u_up = uid.upper()
        if not u_up.startswith("PERS-") or u_up.startswith("PERS-GRASS-") or u_up.startswith("PERS-HIST-"):
            continue
        valid_persons[uid] = p
        cur_orgs: Set[str] = set()
        for ck in ("primary_organization_id", "organization_id", "current_organization_id", "current_club", "primary_club"):
            resolved = _resolve_oid(p.get(ck))
            if resolved:
                cur_orgs.add(resolved)
        undated_current_orgs[uid] = cur_orgs

        d_set: Set[Tuple[str, str]] = set()
        for t in p.get("role_tenures") or ():
            if not isinstance(t, Mapping):
                continue
            t_oid = ""
            for tk in ("organization_id", "organization_name", "club"):
                t_oid = _resolve_oid(t.get(tk))
                if t_oid:
                    break
            if not t_oid:
                continue
            t_sea = str(t.get("season") or "").strip()
            t_st = str(t.get("season_start") or "").strip()
            t_en = str(t.get("season_end") or "").strip()
            if t_sea:
                d_set.add((t_oid, t_sea))
            elif t_st and t_en:
                for s_i in _expand_season_range(t_st, t_en):
                    d_set.add((t_oid, s_i))
            elif t_st:
                d_set.add((t_oid, t_st))
        dated_org_seasons[uid] = d_set

    for row in (roster_ledger or ()):
        if not isinstance(row, Mapping):
            continue
        uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
        if uid not in valid_persons:
            continue
        st_u = str(row.get("status") or "").strip().upper()
        mv_u = str(row.get("movement_category") or "").strip().upper()
        if st_u in _INACTIVE_ROSTER_STATUSES or mv_u in _INACTIVE_ROSTER_STATUSES:
            continue
        r_sea = str(row.get("season") or "").strip()
        if not r_sea:
            continue
        for ck in ("organization_id", "team_id", "club", "organization_name"):
            r_oid = _resolve_oid(row.get(ck), r_sea)
            if r_oid:
                dated_org_seasons[uid].add((r_oid, r_sea))
                break

    for coll in (season_stats or (), game_logs or ()):
        for row in coll:
            if not isinstance(row, Mapping):
                continue
            uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
            if uid not in valid_persons:
                continue
            r_sea = str(row.get("season") or "").strip()
            if not r_sea:
                continue
            for ck in ("organization_id", "team_id", "club", "organization_name"):
                r_oid = _resolve_oid(row.get(ck), r_sea)
                if r_oid:
                    dated_org_seasons[uid].add((r_oid, r_sea))
                    break

    def _split_zh_parts(s: str) -> Tuple[str, str]:
        s_clean = str(s or "").strip()
        for sep in ("·", "•", ".", "・", "-"):
            if sep in s_clean:
                pts = [pt.strip() for pt in s_clean.split(sep) if pt.strip()]
                if len(pts) >= 2:
                    return _cnorm("".join(pts[:-1])), _cnorm(pts[-1])
        norm = _cnorm(s_clean)
        return "", (norm if len(norm) >= 2 else "")

    def _split_en_parts(s: str) -> Tuple[List[str], str]:
        cleaned = re.sub(r"[.,\-_/]+", " ", str(s or "").strip())
        toks = [pt.casefold() for pt in cleaned.split() if pt.isalpha()]
        while len(toks) >= 3 and toks[-1] in _EN_NAME_SUFFIXES:
            toks.pop()
        if not toks:
            return [], ""
        if len(toks) == 1:
            return [], (toks[0] if len(toks[0]) >= 2 else "")
        sur = toks[-1] if len(toks[-1]) >= 2 else ""
        return toks[:-1], sur

    def _has_name_conflict(zh_r: str, en_r: str, p: Mapping[str, Any]) -> bool:
        r_eg, r_es = _split_en_parts(en_r)
        p_eg, p_es = _split_en_parts(str(p.get("english_name") or ""))
        if r_es and p_es and r_es != p_es:
            return True
        if r_eg and p_eg:
            rg0, pg0 = r_eg[0], p_eg[0]
            if len(rg0) == 1 or len(pg0) == 1:
                if rg0[0] != pg0[0]:
                    return True
            elif rg0 != pg0:
                return True
        r_zg, r_zs = _split_zh_parts(zh_r)
        p_zg, p_zs = _split_zh_parts(str(p.get("canonical_name") or ""))
        if r_zs and p_zs and r_zg and p_zg and r_zs != p_zs:
            return True
        if r_zg:
            if r_zg.isascii():
                if p_eg and not p_eg[0].startswith(r_zg[0]):
                    return True
            elif p_zg and not p_zg.isascii() and r_zg != p_zg:
                return True
        return False

    def _eligible_for_club_season(uid: str, oid: str, sea: str) -> Tuple[bool, bool]:
        """Return (eligible, allow_surname_fallback) for (uid, oid, sea)."""
        p_obj = valid_persons[uid]
        if str(p_obj.get("status") or "").strip().upper() in {"RETIRED", "INACTIVE", "HISTORICAL", "DEPARTED"}:
            return False, False
        p_last = str(p_obj.get("last_active_season") or "").strip()
        if sea and p_last and p_last < sea:
            return False, False
        d_set = dated_org_seasons.get(uid) or set()
        if sea:
            if (oid, sea) in d_set:
                return True, True
            if oid not in (undated_current_orgs.get(uid) or set()):
                return False, False
            if not d_set:
                return True, True
            if any(s == sea for _, s in d_set) or any(o == oid and s != sea for o, s in d_set):
                return False, False
            p_act = str(p_obj.get("active_season") or p_obj.get("current_season") or "").strip()
            if p_act:
                return (p_act == sea), False
            m_sea = re.match(r"^(\d{4})-\d{4}$", sea)
            dated_yrs = [int(m.group(1)) for _, s in d_set if (m := re.match(r"^(\d{4})-\d{4}$", s))]
            if m_sea and dated_yrs and (int(m_sea.group(1)) - max(dated_yrs)) > 1:
                return False, False
            return True, False
        return ((not d_set) and (oid in (undated_current_orgs.get(uid) or set()))), False

    en_surname_rows: Dict[Tuple[str, str, str], Set[str]] = {}
    zh_surname_rows: Dict[Tuple[str, str, str], Set[str]] = {}
    for r in out:
        oid = str(r.get("organization_id") or "").strip()
        sea = str(r.get("season") or "").strip()
        if not (oid and sea):
            continue
        zh_r = str(r.get("player_zh") or r.get("canonical_name") or r.get("player_name") or "").strip()
        en_r = str(r.get("player_en") or r.get("player_name_en") or "").strip()
        sig = f"{_cnorm(zh_r)}|{_cnorm(en_r)}"
        _, es = _split_en_parts(en_r)
        _, zs = _split_zh_parts(zh_r)
        if es:
            en_surname_rows.setdefault((oid, sea, es), set()).add(sig)
        if zs:
            zh_surname_rows.setdefault((oid, sea, zs), set()).add(sig)

    for r in out:
        cur_u = str(r.get("person_uid") or r.get("player_uid") or "").strip()
        if cur_u.upper().startswith("PERS-") and str(r.get("identity_track") or "").upper() != "UNDECIDED":
            continue
        oid = str(r.get("organization_id") or "").strip()
        sea = str(r.get("season") or "").strip()
        if not oid:
            continue
        zh_r = str(r.get("player_zh") or r.get("canonical_name") or r.get("player_name") or "").strip()
        en_r = str(r.get("player_en") or r.get("player_name_en") or "").strip()
        zh_n, en_n = _cnorm(zh_r), _cnorm(en_r)
        r_eg, es = _split_en_parts(en_r)
        r_zg, zs = _split_zh_parts(zh_r)
        en_has_full = bool(r_eg and len(r_eg[0]) >= 2 and es)
        zh_has_full = bool(r_zg and not r_zg.isascii() and zs)
        r_has_full_name = en_has_full or zh_has_full

        club_cands: List[str] = []
        sur_allowed_uids: Set[str] = set()
        for u in valid_persons:
            ok_c, ok_sur = _eligible_for_club_season(u, oid, sea)
            if ok_c and not _has_name_conflict(zh_r, en_r, valid_persons[u]):
                club_cands.append(u)
                if ok_sur:
                    sur_allowed_uids.add(u)
        if not club_cands:
            continue

        r_en_canon = "".join([*r_eg, es]) if en_has_full else en_n
        exact_uids = []
        for u in club_cands:
            p = valid_persons[u]
            p_zh, p_en = _cnorm(p.get("canonical_name")), _cnorm(p.get("english_name"))
            p_eg_u, p_es_u = _split_en_parts(str(p.get("english_name") or ""))
            p_en_canon = "".join([*p_eg_u, p_es_u]) if (p_eg_u and p_es_u) else p_en
            p_als = {_cnorm(a) for a in (p.get("aliases") or ()) if a}
            en_match = bool(en_n and (en_n == p_en or en_n in p_als or (r_en_canon and r_en_canon == p_en_canon)))
            zh_exact = bool(zh_n and ((zh_n == p_zh and (not en_has_full or not p_en or en_match)) or (zh_n in p_als and (not en_has_full or en_match))))
            en_exact = bool(en_has_full and en_match)
            if zh_exact or en_exact:
                exact_uids.append(u)

        surname_collided = (
            (bool(es) and len(en_surname_rows.get((oid, sea, es), ())) > 1)
            or (bool(zs) and len(zh_surname_rows.get((oid, sea, zs), ())) > 1)
        )
        if len(exact_uids) == 1 and (r_has_full_name or not surname_collided):
            r["person_uid"] = exact_uids[0]
            r["player_uid"] = exact_uids[0]
            r["identity_track"] = "CONFIRMED"
            continue
        # Never degrade to surname-only fallback when row carries an explicit full name or collides!
        if len(exact_uids) > 1 or surname_collided or r_has_full_name:
            continue

        sur_uids = [
            u for u in club_cands
            if u in sur_allowed_uids and ((zs and zs == _split_zh_parts(str(valid_persons[u].get("canonical_name") or ""))[1])
            or (es and len(es) >= 3 and es == _split_en_parts(str(valid_persons[u].get("english_name") or ""))[1]))
        ]
        if len(sur_uids) == 1:
            r["person_uid"] = sur_uids[0]
            r["player_uid"] = sur_uids[0]
            r["identity_track"] = "CONFIRMED"

    return out
