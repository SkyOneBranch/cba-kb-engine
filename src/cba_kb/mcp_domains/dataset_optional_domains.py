"""Optional v3.1..v3.4 snapshot domain loaders, core file parser, foreign roster bridging & pinyin indexing (REQ-282).

Pre-split from ``dataset.py`` & ``roster_and_origins.py`` (ENG-282-E0) to enforce ``mcp_domains/*.py <= 950``
lines while ensuring 100% identity between SQLite ``mode=ro`` queries and pure-memory ``KnowledgeDataset`` fallback.
"""
from __future__ import annotations

import copy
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

    for r in out:
        oid = str(r.get("organization_id") or "").strip().upper()
        if not oid.startswith("ORG-CBA-"):
            sea = str(r.get("season") or "").strip() or None
            for ck in ("organization_id", "club_official", "organization_name", "club"):
                cv = str(r.get(ck) or "").strip()
                if cv:
                    cres = reg.resolve_strict(cv, season=sea)
                    if cres.is_resolved and cres.organization_id:
                        r["organization_id"] = cres.organization_id
                        break

    orgs_by_uid: Dict[str, Set[str]] = {}
    valid_persons: Dict[str, Mapping[str, Any]] = {}
    for p in persons:
        if not isinstance(p, Mapping):
            continue
        uid = str(p.get("person_uid") or "").strip()
        u_up = uid.upper()
        if not u_up.startswith("PERS-") or u_up.startswith("PERS-GRASS-") or u_up.startswith("PERS-HIST-"):
            continue
        valid_persons[uid] = p
        p_orgs: Set[str] = set()
        for k in ("primary_organization_id", "organization_id", "current_organization_id"):
            v = str(p.get(k) or "").strip()
            if v.startswith("ORG-"):
                p_orgs.add(v)
        for ck in ("current_club", "primary_club", "last_registered_club"):
            cv = str(p.get(ck) or "").strip()
            if cv:
                cres = reg.resolve_strict(cv)
                if cres.is_resolved and cres.organization_id:
                    p_orgs.add(cres.organization_id)
        for t in p.get("role_tenures") or ():
            if isinstance(t, Mapping):
                for tk in ("organization_id", "organization_name", "club"):
                    tv = str(t.get(tk) or "").strip()
                    if tv.startswith("ORG-"):
                        p_orgs.add(tv)
                    elif tv:
                        cres = reg.resolve_strict(tv)
                        if cres.is_resolved and cres.organization_id:
                            p_orgs.add(cres.organization_id)
        orgs_by_uid[uid] = p_orgs

    for coll in (roster_ledger or (), season_stats or (), game_logs or ()):
        for row in coll:
            if not isinstance(row, Mapping):
                continue
            uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
            if uid not in valid_persons:
                continue
            for ck in ("organization_id", "team_id", "club", "organization_name"):
                cv = str(row.get(ck) or "").strip()
                if cv.startswith("ORG-"):
                    orgs_by_uid.setdefault(uid, set()).add(cv)
                elif cv:
                    cres = reg.resolve_strict(cv)
                    if cres.is_resolved and cres.organization_id:
                        orgs_by_uid.setdefault(uid, set()).add(cres.organization_id)

    def _zh_surname_tok(s: str) -> str:
        s_clean = s.strip()
        for sep in ("·", "•", ".", "・", "-"):
            if sep in s_clean:
                tail = s_clean.split(sep)[-1].strip()
                if len(tail) >= 2:
                    return _cnorm(tail)
        return _cnorm(s_clean) if len(_cnorm(s_clean)) >= 2 else ""

    def _en_surname_tok(s: str) -> str:
        parts = [pt for pt in s.strip().replace(",", " ").split() if len(pt) >= 2 and pt.isalpha()]
        return parts[-1].casefold() if parts else ""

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
        es, zs = _en_surname_tok(en_r), _zh_surname_tok(zh_r)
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
        en_has_full = len([pt for pt in en_r.replace(",", " ").split() if len(pt) >= 2]) >= 2
        club_cands = [u for u, u_orgs in orgs_by_uid.items() if oid in u_orgs]
        if not club_cands:
            continue

        exact_uids = []
        for u in club_cands:
            p = valid_persons[u]
            p_zh, p_en = _cnorm(p.get("canonical_name")), _cnorm(p.get("english_name"))
            p_als = {_cnorm(a) for a in (p.get("aliases") or ()) if a}
            if (zh_n and (zh_n == p_zh or zh_n in p_als)) or (en_has_full and en_n and (en_n == p_en or en_n in p_als)):
                exact_uids.append(u)
        es, zs = _en_surname_tok(en_r), _zh_surname_tok(zh_r)
        surname_collided = (
            (bool(es) and len(en_surname_rows.get((oid, sea, es), ())) > 1)
            or (bool(zs) and len(zh_surname_rows.get((oid, sea, zs), ())) > 1)
        )
        if len(exact_uids) == 1 and (en_has_full or not surname_collided):
            r["person_uid"] = exact_uids[0]
            r["player_uid"] = exact_uids[0]
            r["identity_track"] = "CONFIRMED"
            continue
        if len(exact_uids) > 1 or surname_collided:
            continue

        sur_uids = [
            u for u in club_cands
            if (zs and zs == _zh_surname_tok(str(valid_persons[u].get("canonical_name") or "")))
            or (es and len(es) >= 3 and es == _en_surname_tok(str(valid_persons[u].get("english_name") or "")))
        ]
        if len(sur_uids) == 1:
            r["person_uid"] = sur_uids[0]
            r["player_uid"] = sur_uids[0]
            r["identity_track"] = "CONFIRMED"

    return out
