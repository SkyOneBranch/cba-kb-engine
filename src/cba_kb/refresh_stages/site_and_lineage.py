"""Person cards, static public site, lineage ledger, sharding, and final audits (REQ-269 M1)."""
from __future__ import annotations

import csv
from collections import Counter, defaultdict
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

from ..club_registry import ClubRegistry
from ..canonical_projection import (
    AtomicContractGroup,
    CanonicalRegistrationFact,
    PublishedProjectionView,
    build_lineage_accounting_ledger,
    classify_person_age_status,
    display_role_zh,
    extract_atomic_contract_group,
    ingest_ten_year_domestic_corpus,
    is_minor_person,
    normalize_coach_role_code,
    normalize_registration_status_zh,
    validate_display_slot_value,
    validate_public_html_visible_text,
)
from ..club_card_builder import build_club_panorama_card
from ..club_sharding import (
    build_sharded_bundle,
    local_public_rights_generation,
    refresh_attestation_key,
    refresh_rights_path,
)
from ..common import atomic, canonical_json_bytes, publish_directory
from ..demand_ledger import ingest_demand_receipts, normalize_demand_receipts
from ..file_handoff import legacy_collector_digest, pin_snapshot, read_member, snapshot_paths, validate_originals
from ..identity_links import EVIDENCE_RECEIPT, IdentityLinks, evidence_row_fingerprint, jsonl_bytes, jsonl_rows, original_verified
from ..kc_visibility import project_bio_without_evidence_digests
from ..mcp_domains.tier_guardrails import HARD_LOCKED_GUARDRAIL_KEYS
from ..mcp_tools import (
    _normalize_and_bridge_stats_records,
    _parse_json_or_jsonl_bytes,
    project_public_stat_row,
    record_visible_to_tier,
    stat_visible_to_tier,
)
from ..official_events import OfficialEvents
from ..phase2_guardrails import count_ten_year_undecided_rows
from ..person_card_builder import _build_candidate_pool, build_person_card
from ..refresh_inputs import (
    COLLECTOR_ROWS,
    CONTROLS,
    OPERATIONAL_METADATA_FILES,
    _url_host,
    assemble_business_files,
    collector_accounts,
    deduplicate_stats,
    inspect_domain_admission,
    json_objects,
    read_input,
    registration_key,
    registration_projection,
    registration_rows,
    resolve_identity_merges,
    rewrite_rows_uid,
    tree_hash,
    trusted_controls,
    verified_evidence,
)
from ..refresh_publish import (
    INVENTORY,
    RECEIPT,
    REGISTRATIONS,
    RefreshPublication,
    applies,
    audit_content,
    digest_tree,
    identifier_hash,
    persist_operations,
    portal_inventory,
    read_json,
    receipt_fields,
    registration_anchoring_merges,
    registration_record_id,
    site_pages,
    story_inventory,
    story_merges,
    utc_now,
    write_json,
)
from ..social_workbench import apply_social_workbench_csv, ingest_social_feed_batch
from ..static_site_builder import _assert_no_redacted_links, build_multi_club_public_site
from ..story_record import cluster_and_merge_stories, is_hollow_story_template
from ..stub_hygiene import assert_no_synthetic_stubs

_FORBIDDEN_MEDIA_EXTS = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".mp3", ".wav", ".m4a", ".aac")
_FORBIDDEN_SECRET_NAMES = ("mcp_acl", ".credentials", "client_secret", "token.json")
_TRACKING_PATTERNS = ("xsec_token=", "utm_", "share_id=", "sec_uid=")
_BARE_PLAYER_RE = re.compile(r"(?:>|\s)PLAYER(?:<|\s|$)")

from .audits_and_gates import (
    _audit_shard_projections,
    _load_table_rows,
    _read_json_if_exists,
    _run_deterministic_audits,
    _run_wiki_ratchet_gates,
    _write_single_bundle_tarball,
)
from .freshness_and_noop import _compute_freshness_summary
from .projections import (
    _append_notices,
    _append_registration_sources,
    _synthesize_historical_head_coaches_into_honors,
    _synthesize_retired_jerseys_into_honors,
    _verified_notices,
)


def _build_site_shards_and_receipt(ctx: Mapping[str, Any]) -> Dict[str, Any]:
    _u = dict(ctx)
    source, out, previous, ledger_previous = _u['source'], _u['out'], _u['previous'], _u['ledger_previous']
    target_season, previous_season, reference_year, observed_until = _u['target_season'], _u['previous_season'], _u['reference_year'], _u['observed_until']
    staging, cards_dir, public_site_root = _u['staging'], _u['cards_dir'], _u['public_site_root']
    reject_synthetic_stubs, build_single_bundle, local_archive_viewer = _u['reject_synthetic_stubs'], _u['build_single_bundle'], _u['local_archive_viewer']
    counter_baselines, enforce_production_floors = _u['counter_baselines'], _u['enforce_production_floors']
    persons, organizations, clubs, club_ids, club_tokens_by_oid = _u['persons'], _u['organizations'], _u['clubs'], _u['club_ids'], _u['club_tokens_by_oid']
    master_rows, foreign_rows, roster_ledger, staff_snapshots = _u['master_rows'], _u['foreign_rows'], _u['roster_ledger'], _u['staff_snapshots']
    identity_registry, bio_profiles, overseas_tenures, youth_tenures = _u['identity_registry'], _u['bio_profiles'], _u['overseas_tenures'], _u['youth_tenures']
    social_profiles_doc, social_posts, stories, shard_stories, story_count = _u['social_profiles_doc'], _u['social_posts'], _u['stories'], _u['shard_stories'], _u['story_count']
    notices, notices_by_person, notices_by_org = _u['notices'], _u['notices_by_person'], _u['notices_by_org']
    shared_notices = _u.get('shared_notices', notices)
    shared_notices_by_org = _u.get('shared_notices_by_org', notices_by_org)
    match_results_list, public_match_results, public_combine_rows, withheld_anomalies_all = _u['match_results_list'], _u['public_match_results'], _u['public_combine_rows'], _u['withheld_anomalies_all']
    managed_registrations, historic_uids_by_org, seed_uids, retired = _u['managed_registrations'], _u['historic_uids_by_org'], _u['seed_uids'], _u['retired']
    _effective_roster_ledger, _person_state_by_uid, _bio_reported_clubs, _player_uids_evidence = _u['_effective_roster_ledger'], _u['_person_state_by_uid'], _u['_bio_reported_clubs'], _u['_player_uids_evidence']
    pre_revocation_person_orgs, undecided_by_org, blocked_ten_year_targets = _u['pre_revocation_person_orgs'], _u['undecided_by_org'], _u['blocked_ten_year_targets']
    verified_ten_year_revocations = _u.get('verified_ten_year_revocations') or ()
    req260_canonical_facts, req260_reg_dispositions, ten_year_lineage_inputs = _u['req260_canonical_facts'], _u['req260_reg_dispositions'], _u['ten_year_lineage_inputs']
    registration_transitions, stats_dispositions, minor_blocked_posts = _u['registration_transitions'], _u['stats_dispositions'], _u['minor_blocked_posts']
    overseas_profile_links_absorbed, youth_placeholders_isolated = _u['overseas_profile_links_absorbed'], _u['youth_placeholders_isolated']
    source_manifest, collector_manifest, checkpoint, files, copied_files = _u['source_manifest'], _u['collector_manifest'], _u['checkpoint'], _u['files'], _u['copied_files']
    history, merges, revocations, unmerge_rows, deletions = _u['history'], _u['merges'], _u['revocations'], _u['unmerge_rows'], _u['deletions']
    quarantine, source_quarantine, contract_admission = _u['quarantine'], _u['source_quarantine'], _u['contract_admission']
    admission_digest, control_digest, business_digest, operational_freshness_digest = _u['admission_digest'], _u['control_digest'], _u['business_digest'], _u['operational_freshness_digest']
    public_rights_generation, attestation_key, broken_links_total, reg_doc = _u['public_rights_generation'], _u['attestation_key'], _u['broken_links_total'], _u['reg_doc']
    norm_season, norm_games = _u['norm_season'], _u['norm_games']
    del _u
    from .dirty_cache import (
        build_person_prebuckets, build_site_display_digest, collect_reusable_person_html,
        compute_person_dirty_hash, compute_public_person_availability_and_injuries,
        finalize_runtime_sqlite_and_manifest, load_previous_dirty_hashes, resolve_public_birth_date,
        save_dirty_hashes, stage_v31_optional_inputs, stage_v33_injury_events,
    )
    _ext_id_rows, _rce_rows, _cross_season_gl, _has_cross_gl_backfill = stage_v31_optional_inputs(files, staging)
    _inj_rows, _pub_site_inj_rows, _has_v33_inj_ext = stage_v33_injury_events(
        files, shared_notices, staging, revocations=revocations, deletions=deletions, person_orgs_by_uid=pre_revocation_person_orgs,
    )
    if _cross_season_gl:
        from ..mcp_domains.stats_bridge import _normalize_and_bridge_stats_records, deduplicate_game_log_rows

        _, _bridged_cross_gl = _normalize_and_bridge_stats_records(
            (),
            _cross_season_gl,
            persons,
            organizations,
        )
        norm_games = deduplicate_game_log_rows(norm_games, _bridged_cross_gl)
    else:
        from ..mcp_domains.stats_bridge import deduplicate_game_log_rows

        norm_games = deduplicate_game_log_rows(norm_games)
    # Collect union of all person queries across person_registry, master_rows, foreign_rows, roster_ledger, staff_snapshots
    person_queries: List[str] = []
    seen_queries: set[str] = set()

    def _add_query(q: Any) -> None:
        sq = str(q or "").strip()
        if sq.upper().startswith("PERS-GRASS-"):
            return
        # Rebuild previously published historical cards from current, audited inputs.
        old_page = previous / "public_site" / "persons" / f"{sq.lower()}.html"
        published = bool(re.fullmatch(r"PERS-[A-Za-z0-9-]+", sq) and old_page.is_file() and not old_page.is_symlink())
        if sq and (sq not in retired or published) and sq.casefold() not in seen_queries:
            seen_queries.add(sq.casefold())
            person_queries.append(sq)

    for p in persons:
        if isinstance(p, Mapping):
            _add_query(p.get("person_uid") or p.get("canonical_name"))
    for row in master_rows:
        if isinstance(row, Mapping) and row.get("identity_track") != "UNDECIDED":
            _add_query(row.get("person_uid") or row.get("player_uid") or row.get("player") or row.get("player_name"))
    for row in foreign_rows:
        if isinstance(row, Mapping) and row.get("identity_track") != "UNDECIDED":
            _add_query(row.get("player_uid") or row.get("player_zh") or row.get("player_en"))
    for row in roster_ledger:
        if isinstance(row, Mapping) and row.get("identity_track") != "UNDECIDED":
            _add_query(row.get("person_uid") or row.get("player_name") or row.get("canonical_name"))
    for row in staff_snapshots:
        if isinstance(row, Mapping) and row.get("identity_track") != "UNDECIDED":
            _add_query(row.get("person_uid") or row.get("person_name") or row.get("canonical_name"))

    all_person_cards: List[Dict[str, Any]] = []
    seen_built_keys: set[str] = set()
    unresolved_person_queries: List[Dict[str, str]] = []
    registry_query_set = {
        str(p.get("person_uid") or p.get("canonical_name") or "").strip().casefold()
        for p in persons
        if isinstance(p, Mapping) and (p.get("person_uid") or p.get("canonical_name"))
    }
    person_registry_arg = {
        **(dict(reg_doc) if isinstance(reg_doc, Mapping) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
        "persons": persons,
    }
    verified_master_for_pool = [r for r in master_rows if not isinstance(r, Mapping) or r.get("identity_track") != "UNDECIDED"]
    shared_candidate_pool = _build_candidate_pool(
        master_rows=verified_master_for_pool, foreign_rows=foreign_rows, identity_registry=identity_registry,
        person_registry=person_registry_arg, season=target_season, roster_ledger=roster_ledger,
    )
    exact_candidates = defaultdict(list)
    for candidate in shared_candidate_pool:
        uid = candidate.get("person_uid")
        if uid:
            exact_candidates[uid].append(candidate)
    registry_by_uid = {row.get("person_uid"): row for row in persons if isinstance(row, Mapping)}
    roster_by_person, roster_by_name = defaultdict(list), defaultdict(list)
    for row in roster_ledger:
        if row.get("person_uid"):
            roster_by_person[row["person_uid"]].append(row)
        else:
            name = str(row.get("player_name") or row.get("canonical_name") or "").strip().casefold()
            roster_by_name[name].append(row)

    public_stats = [project_public_stat_row(row) for row in norm_season if stat_visible_to_tier(row, "public")]
    public_games = [project_public_stat_row(row) for row in norm_games if stat_visible_to_tier(row, "public")]
    _staged_rdec = []
    if (staging / "resolver_decisions.jsonl").is_file():
        for _rln in (staging / "resolver_decisions.jsonl").read_text(encoding="utf-8").splitlines():
            if _rln.strip():
                _staged_rdec.append(json.loads(_rln))
    _club_season_standings_early: List[Dict[str, Any]] = []
    if (staging / "club_season_standings.jsonl").is_file():
        _club_season_standings_early = [
            dict(r) for r in _parse_json_or_jsonl_bytes((staging / "club_season_standings.jsonl").read_bytes()) if isinstance(r, Mapping)
        ]
    _prebuckets = build_person_prebuckets(
        master_rows=master_rows, public_games=public_games, public_stats=public_stats,
        stories=stories, social_posts=social_posts, withheld_anomalies=withheld_anomalies_all,
        external_entity_ids=_ext_id_rows, roster_change_events=_rce_rows,
        injury_events=_pub_site_inj_rows, resolver_decisions=_staged_rdec,
        foreign_rows=foreign_rows, roster_ledger=_effective_roster_ledger,
    )
    _prev_dir_for_cache = ledger_previous if (ledger_previous is not None and ledger_previous.is_dir()) else (previous if previous.is_dir() else None)
    _prev_dirty_hashes = load_previous_dirty_hashes(_prev_dir_for_cache)
    _freshness_summary = _compute_freshness_summary(source, observed_until)
    _site_display_digest = build_site_display_digest(
        persons=persons, clubs=organizations, freshness_notice=_freshness_summary["notice_zh"],
        local_archive_viewer=local_archive_viewer, club_season_standings=_club_season_standings_early,
    )
    _cur_dirty_hashes: Dict[str, str] = {}
    _cur_html_reuse_hashes: Dict[str, str] = {}
    _dirty_cache_reused_persons = 0
    from .. import __version__ as _site_pkg_ver
    from .incremental_card_html_reuse import (
        build_site_entities_digest,
        collect_reusable_person_html_with_stamp_refresh,
        compute_person_html_content_hash,
        load_prior_html_reuse_index,
        save_html_reuse_index,
    )

    _prev_html_reuse_hashes = load_prior_html_reuse_index(_prev_dir_for_cache, current_engine_version=_site_pkg_ver)
    _site_entities_digest = build_site_entities_digest(
        persons=persons, clubs=organizations, local_archive_viewer=local_archive_viewer,
        club_season_standings=_club_season_standings_early,
    )
    _club_active_roster_digests: Dict[str, str] = {}
    if isinstance(_effective_roster_ledger, Sequence):
        _rl_by_oid: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
        for _rl_e in _effective_roster_ledger:
            if isinstance(_rl_e, Mapping) and str(_rl_e.get("season") or "").strip() == target_season:
                _rl_oid = str(_rl_e.get("organization_id") or "").strip().upper()
                _rl_uid = str(_rl_e.get("person_uid") or "").strip()
                _rl_st = str(_rl_e.get("status") or "").strip().upper()
                if _rl_oid and _rl_uid:
                    _rl_by_oid[_rl_oid].append((_rl_uid, _rl_st))
        for _rl_oid, _rl_items in _rl_by_oid.items():
            _rl_items.sort()
            _club_active_roster_digests[_rl_oid] = hashlib.sha256(
                json.dumps(_rl_items, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
    _bio_by_uid: Dict[str, Mapping[str, Any]] = {}
    if isinstance(bio_profiles, Mapping):
        _profs_raw = bio_profiles.get("profiles") if isinstance(bio_profiles.get("profiles"), (list, dict)) else bio_profiles
        if isinstance(_profs_raw, list):
            for _bp in _profs_raw:
                if isinstance(_bp, Mapping) and _bp.get("person_uid"):
                    _bio_by_uid[str(_bp["person_uid"]).strip()] = _bp
        elif isinstance(_profs_raw, Mapping):
            for _bk, _bp in _profs_raw.items():
                if isinstance(_bp, Mapping):
                    _bio_by_uid[str(_bp.get("person_uid") or _bk).strip()] = _bp
    def _has_verified_public_overseas_ref(ot: Mapping[str, Any]) -> bool:
        raw_refs = list(ot.get("evidence_refs") or [])
        if isinstance(ot.get("evidence_ref"), Mapping):
            raw_refs.append(ot["evidence_ref"])
        return any(
            isinstance(_r, Mapping)
            and bool(_r.get("raw_sha256"))
            and _r.get("evidence_verification") != "UNVERIFIED_MISSING_RAW_SHA256"
            for _r in raw_refs
        )

    _public_overseas_tenures = [
        _ot for _ot in overseas_tenures
        if isinstance(_ot, Mapping)
        and _ot.get("rights_verified") is not False
        and _ot.get("rights_tier") == "D01_FACTUAL_INDEX_ONLY"
        and _has_verified_public_overseas_ref(_ot)
    ]
    _avail_cache_by_uid: Dict[str, tuple[Dict[str, Any], List[Dict[str, Any]]]] = {}
    _eff_roster_by_uid = _prebuckets["roster_by_uid"]
    from ..game_analytics import _preindex_match_results as _sl_preindex_matches
    from ..game_stats import build_team_org_resolver as _sl_build_org_resolver
    _sl_org_lookup = _sl_build_org_resolver(organizations)
    _sl_match_index = _sl_preindex_matches(public_match_results, _sl_org_lookup)
    for q in person_queries:
        candidates = exact_candidates.get(q, [])
        resolved = candidates[0] if q.startswith("PERS-") and len(candidates) == 1 else None
        local_registry, local_roster = person_registry_arg, _effective_roster_ledger
        if resolved is not None and q in registry_by_uid:
            local_registry = {**person_registry_arg, "persons": [registry_by_uid[q]]}
            local_roster = list(_eff_roster_by_uid.get(q, ()))
            if not local_roster and q not in managed_registrations:
                name = str(resolved.get("player_name") or "").strip().casefold()
                local_roster = roster_by_name[name]
        _puid_hint = q if q in registry_by_uid else str((resolved or {}).get("person_uid") or "").strip()
        _q_low = q.casefold()
        _b_master = (_prebuckets["master_by_uid"].get(_puid_hint) or _prebuckets["master_by_name"].get(_q_low)) if _puid_hint else master_rows
        _b_stats = (_prebuckets["stats_by_uid"].get(_puid_hint) or _prebuckets["stats_by_name"].get(_q_low)) if _puid_hint else public_stats
        _b_games = (_prebuckets["games_by_uid"].get(_puid_hint) or _prebuckets["games_by_name"].get(_q_low)) if _puid_hint else public_games
        _b_stories = _prebuckets["stories_by_uid"].get(_puid_hint, []) if _puid_hint else stories
        _b_social = _prebuckets["social_by_uid"].get(_puid_hint, []) if _puid_hint else social_posts
        _b_anom = _prebuckets["anomalies_by_uid"].get(_puid_hint, []) if _puid_hint else withheld_anomalies_all
        pcard = build_person_card(
            q, season=target_season, master_rows=_b_master or master_rows, foreign_rows=foreign_rows,
            identity_registry=identity_registry, season_stats_records=_b_stats, game_stats_records=_b_games,
            person_registry=local_registry, story_records=_b_stories,
            person_bio_profiles=bio_profiles if isinstance(bio_profiles, Mapping) else None,
            overseas_tenures=_public_overseas_tenures or None, youth_national_tenures=youth_tenures or None,
            social_profiles=social_profiles_doc if social_profiles_doc else None, social_posts=_b_social or None,
            roster_ledger=local_roster or None, resolved_candidate=resolved,
            managed_current_club=((registry_by_uid.get(_puid_hint) or {}).get("current_club") if _puid_hint in registry_by_uid else ""),
            visibility="public_safe", card_style="wiki_v241", output_dir=cards_dir / "persons",
            precomputed_pool=shared_candidate_pool, match_results=public_match_results or None,
            combine_metrics=None, withheld_anomalies=_b_anom or None,
            data_quality_flags=sorted({str(a.get("flag") or "") for a in _b_anom if a.get("flag")}) or None,
        )
        if pcard.get("status") != "BUILT":
            status_val = str(pcard.get("status") or "UNKNOWN")
            if q.casefold() in registry_query_set:
                raise ValueError("REFRESH_PERSON_CARD_BUILD_FAILED")
            unresolved_person_queries.append({"status": status_val})
            continue
        dedup_key = str(pcard.get("person_uid") or pcard.get("person_name") or "").strip().casefold()
        if dedup_key and dedup_key in seen_built_keys:
            continue
        if dedup_key:
            seen_built_keys.add(dedup_key)
        _append_registration_sources(pcard, roster_by_person.get(pcard.get("person_uid"), ()))
        _append_notices(pcard, notices_by_person.get(pcard.get("person_uid"), []))
        _built_uid = str(pcard.get("person_uid") or "").strip()
        if _built_uid and not _built_uid.upper().startswith("PERS-GRASS-"):
            _bio_rec = _bio_by_uid.get(_built_uid) or {}
            _eff_bday = resolve_public_birth_date(_built_uid, registry_by_uid.get(_built_uid), _bio_rec, _prebuckets, observed_until=observed_until)
            if _eff_bday:
                pcard["birth_date"] = _eff_bday
                if isinstance(pcard.get("bio_profile"), dict):
                    pcard["bio_profile"]["birth_date"] = _eff_bday
            else:
                pcard.pop("birth_date", None)
                if isinstance(pcard.get("bio_profile"), dict):
                    pcard["bio_profile"].pop("birth_date", None)
            if _built_uid in _prebuckets["ext_ids_by_uid"]:
                pcard["external_entity_ids"] = dict(_prebuckets["ext_ids_by_uid"][_built_uid])
            if _built_uid in _prebuckets["rce_by_uid"]:
                pcard["roster_change_events"] = list(_prebuckets["rce_by_uid"][_built_uid])
            _p_avail, _p_inj = compute_public_person_availability_and_injuries(
                _built_uid, person_record=registry_by_uid.get(_built_uid), prebuckets=_prebuckets,
                public_match_results=public_match_results, organizations=organizations,
                roster_ledger=_effective_roster_ledger, checkpoint_target_season=checkpoint.get("target_season"),
                observed_until=observed_until, _lookup=_sl_org_lookup, _match_index=_sl_match_index,
            )
            _avail_cache_by_uid[_built_uid] = (_p_avail, _p_inj)
            pcard["availability_status"] = _p_avail
            pcard["injury_events"] = _p_inj
            _cur_dirty_hashes[_built_uid] = compute_person_dirty_hash(
                _built_uid, person_record=registry_by_uid.get(_built_uid), bio_profile=_bio_rec,
                prebuckets=_prebuckets, observed_until=observed_until, target_season=target_season,
                site_display_digest=_site_display_digest, card_markdown=str(pcard.get("markdown") or ""),
                card_citations=pcard.get("citations"), availability_status=_p_avail, annotated_injury_events=_p_inj,
                person_notices=notices_by_person.get(_built_uid, ()),
            )
            _p_rec_b = registry_by_uid.get(_built_uid)
            _p_oid_b = str((_p_rec_b or {}).get("primary_organization_id") or (_p_rec_b or {}).get("organization_id") or "").strip().upper()
            _cur_html_reuse_hashes[_built_uid] = compute_person_html_content_hash(
                _built_uid, person_record=_p_rec_b, bio_profile=_bio_rec,
                prebuckets=_prebuckets, target_season=target_season,
                site_entities_digest=_site_entities_digest, card_markdown=str(pcard.get("markdown") or ""),
                card_citations=pcard.get("citations"), availability_status=_p_avail, annotated_injury_events=_p_inj,
                person_notices=notices_by_person.get(_built_uid, ()),
                active_club_roster_digest=_club_active_roster_digests.get(_p_oid_b, ""),
            )
        all_person_cards.append(pcard)

    master_seasons_by_org: Dict[str, set[str]] = defaultdict(set)
    for m_row in master_rows:
        if isinstance(m_row, Mapping):
            m_oid = str(m_row.get("organization_id") or "").strip()
            m_s = str(m_row.get("season") or "").strip()
            if m_oid and m_s:
                master_seasons_by_org[m_oid].add(m_s)

    # Load optional institutional coach_role_facets (e.g. club_appointed_role vs league_listed_role)
    facets_by_org: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    _facet_sources: List[Mapping[str, Any]] = []
    _staged_facets_doc = _read_json_if_exists(staging / "coach_role_facets.json", None)
    if isinstance(_staged_facets_doc, Mapping):
        _facet_sources.append(_staged_facets_doc)
    for _hitem in [*history, source]:
        _hfiles = _hitem.expanded_files() if hasattr(_hitem, "expanded_files") else _hitem.files
        _raw_cf_bytes = _hfiles.get("coach_role_facets.json")
        if _raw_cf_bytes:
            try:
                _parsed_cf = json.loads(_raw_cf_bytes.decode("utf-8"))
                if isinstance(_parsed_cf, Mapping):
                    _facet_sources.append(_parsed_cf)
            except (ValueError, UnicodeDecodeError):
                pass
    for _fdoc in _facet_sources:
        for _cf in _fdoc.get("facets") or ():
            if isinstance(_cf, Mapping):
                _coid = str(_cf.get("organization_id") or "").strip()
                if _coid:
                    facets_by_org[_coid].append(dict(_cf))
        _clubs_f = _fdoc.get("clubs")
        if isinstance(_clubs_f, Mapping):
            for _coid_k, _cval in _clubs_f.items():
                if isinstance(_cval, Mapping):
                    for _cf in _cval.get("staff") or ():
                        if isinstance(_cf, Mapping) and _cf.get("has_institutional_discrepancy"):
                            facets_by_org[str(_cf.get("organization_id") or _coid_k)].append(dict(_cf))
    _pilot_ctxs: List[Mapping[str, Any]] = []
    _pilot_staged_ctx = _read_json_if_exists(staging / "shenzhen_pilot_context.json", None)
    if isinstance(_pilot_staged_ctx, Mapping):
        _pilot_ctxs.append(_pilot_staged_ctx)
    for _hitem in [*history, source]:
        _hfiles = _hitem.expanded_files() if hasattr(_hitem, "expanded_files") else _hitem.files
        _raw_pc = _hfiles.get("shenzhen_pilot_context.json")
        if _raw_pc:
            try:
                _parsed_pc = json.loads(_raw_pc.decode("utf-8"))
                if isinstance(_parsed_pc, Mapping):
                    _pilot_ctxs.append(_parsed_pc)
            except (ValueError, UnicodeDecodeError):
                pass
    for _pilot_ctx in _pilot_ctxs:
        for _cf in _pilot_ctx.get("coach_role_facets") or ():
            if isinstance(_cf, Mapping):
                _coid = str(_cf.get("organization_id") or _pilot_ctx.get("organization_id") or "").strip()
                if _coid:
                    facets_by_org[_coid].append(dict(_cf))

    _club_season_standings: List[Dict[str, Any]] = []
    _cs_path = staging / "club_season_standings.jsonl"
    if _cs_path.is_file():
        _club_season_standings = [
            dict(r) for r in _parse_json_or_jsonl_bytes(_cs_path.read_bytes()) if isinstance(r, Mapping)
        ]

    _club_honors_doc: Optional[Dict[str, Any]] = None
    _honors_path = staging / "club_honors.json"
    if _honors_path.is_file():
        try:
            _parsed_honors = json.loads(_honors_path.read_text(encoding="utf-8"))
            if isinstance(_parsed_honors, Mapping):
                _club_honors_doc = dict(_parsed_honors)
        except (ValueError, UnicodeDecodeError):
            _club_honors_doc = None
    _club_honors_doc = _synthesize_retired_jerseys_into_honors(staging, _club_honors_doc, clubs)
    _club_honors_doc = _synthesize_historical_head_coaches_into_honors(staging, _club_honors_doc, clubs)
    _early_verified_shas = {
        Path(_fk).stem.lower()
        for _fk, _fblob in files.items()
        if isinstance(_fk, str) and _fk.startswith("evidence/") and isinstance(_fblob, (bytes, bytearray))
        and len(Path(_fk).stem) == 64 and hashlib.sha256(_fblob).hexdigest() == Path(_fk).stem.lower()
    }
    if isinstance(_club_honors_doc, dict) and isinstance(_club_honors_doc.get("clubs"), dict):
        from ..mcp_domains.comparisons_and_slots import build_club_honest_slots

        _honors_mutated = False
        for _hk, _hv in list(_club_honors_doc["clubs"].items()):
            if not isinstance(_hv, dict):
                continue
            _slots_chk = build_club_honest_slots(_hk, _hv, verified_shas=_early_verified_shas)
            if _hv.get("retired_jerseys") != _slots_chk["retired_jerseys"]["items"]:
                _hv["retired_jerseys"] = _slots_chk["retired_jerseys"]["items"]
                _honors_mutated = True
            if _hv.get("historical_head_coaches") != _slots_chk["historical_head_coaches"]["items"]:
                _hv["historical_head_coaches"] = _slots_chk["historical_head_coaches"]["items"]
                _honors_mutated = True
        if _honors_mutated:
            atomic(staging / "club_honors.json", json.dumps(_club_honors_doc, ensure_ascii=False, indent=2).encode("utf-8"))

    club_entries: List[Dict[str, Any]] = []
    for org in clubs:
        oid = str(org.get("organization_id") or "").strip()
        cname = str(org.get("short_name") or org.get("canonical_name") or oid).strip()
        if not oid:
            continue
        club_ids.append(oid)
        if str(org.get("status") or "").upper() == "HISTORICAL_DISSOLVED":
            club_seasons = sorted(master_seasons_by_org.get(oid) or set(org.get("seasons") or ("2017-2018", "2018-2019", "2019-2020")))
        else:
            club_seasons = sorted({previous_season, target_season, *master_seasons_by_org.get(oid, ())})
        _club_ctx_f = _read_json_if_exists(staging / "clubs" / oid / "club_context.json", {})
        club_coach_facets = list(facets_by_org.get(oid) or ())
        if isinstance(_club_ctx_f, Mapping):
            for _cf in _club_ctx_f.get("coach_role_facets") or ():
                if isinstance(_cf, Mapping):
                    club_coach_facets.append(dict(_cf))
        club_card = build_club_panorama_card(
            cname,
            seasons=club_seasons,
            organization_profile=org,
            master_rows=master_rows,
            foreign_rows=foreign_rows,
            staff_snapshots=staff_snapshots,
            coach_role_facets=club_coach_facets or None,
            story_records=stories,
            roster_ledger=roster_ledger,
            visibility="public_safe",
            card_style="wiki_v241",
            person_registry=person_registry_arg,
            social_profiles=social_profiles_doc if social_profiles_doc else None,
            social_posts=social_posts or None,
            output_dir=cards_dir / oid,
            observed_until=observed_until,
            person_bio_profiles=bio_profiles,
            career_stats=norm_season,
            club_season_standings=_club_season_standings or None,
            club_honors=_club_honors_doc,
            match_results=public_match_results or None,
            game_logs=public_games,
            organizations=organizations,
        )
        _shared_club_probe = {"markdown": str(club_card.get("markdown") or "")}
        _append_notices(_shared_club_probe, shared_notices_by_org.get(oid, []))
        _append_notices(club_card, notices_by_org.get(oid, []))
        org_tokens = club_tokens_by_oid[oid]
        departed_uids: set[str] = set()
        active_uids: set[str] = set()
        for row in roster_ledger:
            if not isinstance(row, Mapping) or not record_visible_to_tier(row, "public"):
                continue
            if str(row.get("season") or "").strip() != target_season:
                continue
            r_club_tokens = {
                str(row.get(k) or "").strip().casefold()
                for k in ("organization_id", "club", "organization_name")
                if row.get(k)
            }
            if not (r_club_tokens & org_tokens):
                continue
            r_uid = str(row.get("person_uid") or "").strip()
            if not r_uid:
                continue
            r_status = str(row.get("status") or "").strip().upper()
            r_mov = str(row.get("movement_category") or "").strip().upper()
            if r_status in {"DEPARTED_OR_TRANSFERRED", "DEPARTED", "WAIVED", "TRANSFERRED"} or r_mov in {
                "DEPARTED_OR_TRANSFERRED",
                "DEPARTED",
                "WAIVED",
                "TRANSFERRED",
            }:
                departed_uids.add(r_uid)
            elif r_status in {"ACTIVE", "RETAINED", "JOINED", "REGISTERED"}:
                active_uids.add(r_uid)

        from .veteran_bridges import collect_master_active_uids
        active_uids.update(collect_master_active_uids(master_rows, oid=oid, target_season=target_season, persons_by_uid=registry_by_uid, departed_uids=departed_uids))

        for pcard in all_person_cards:
            puid = str(pcard.get("person_uid") or "").strip()
            if not puid or puid in departed_uids or puid in managed_registrations:
                continue
            reg_p = pcard.get("registration_profile") if isinstance(pcard.get("registration_profile"), Mapping) else {}
            p_sub = pcard.get("person") if isinstance(pcard.get("person"), Mapping) else {}
            cur_club = str(p_sub.get("current_club") or reg_p.get("current_club") or "").strip().casefold()
            if cur_club and cur_club in org_tokens:
                active_uids.add(puid)

        if oid in _prebuckets["rce_by_org"]:
            club_card["roster_change_events"] = list(_prebuckets["rce_by_org"][oid])
        club_entries.append({
            "club_card": club_card,
            "shared_markdown": _shared_club_probe["markdown"],
            "org_slug": oid.lower(),
            "active_person_uids": sorted(active_uids),
            "historical_person_uids": sorted(historic_uids_by_org[oid] - active_uids),
        })

    # REQ-261-1 Cut 1b: Stage v0.7.9 pinyin_lookup.json into staging if valid UTF-8 JSON dict (graceful fallback on corrupt)
    _pl_blob = source.files.get("pinyin_lookup.json") or source.files.get("data/pinyin_lookup.json")
    if _pl_blob is not None:
        try:
            _parsed_pl = json.loads(_pl_blob.decode("utf-8"))
            atomic(staging / "pinyin_lookup.json", _pl_blob) if isinstance(_parsed_pl, dict) else (staging / "pinyin_lookup.json").unlink(missing_ok=True)
        except (ValueError, UnicodeDecodeError):
            (staging / "pinyin_lookup.json").unlink(missing_ok=True)

    # Validate staged active_status_reconcile_signals.json if present (unpacked via assemble_business_files)
    _rs_path = staging / "active_status_reconcile_signals.json"
    if _rs_path.is_file():
        try:
            if not isinstance(json.loads(_rs_path.read_text(encoding="utf-8")), dict):
                _rs_path.unlink(missing_ok=True)
        except (ValueError, UnicodeDecodeError):
            _rs_path.unlink(missing_ok=True)


    if club_entries:
        _ev_search_dirs = [
            d for d in (
                Path(source.path) / "evidence",
                Path(source.path) / "inbox",
                Path(source.path).parent / "evidence",
                Path(source.path).parent / "inbox",
                *(Path(h.path) / "evidence" for h in history),
                *(Path(h.path) / "inbox" for h in history),
            )
            if d.is_dir()
        ]
        site_builder = getattr(
            sys.modules.get("cba_kb.instance_refresh"),
            "build_multi_club_public_site",
            build_multi_club_public_site,
        )
        _reusable_html = collect_reusable_person_html(_cur_dirty_hashes, _prev_dirty_hashes, _prev_dir_for_cache)
        _stamp_reusable_html = collect_reusable_person_html_with_stamp_refresh(
            _cur_html_reuse_hashes, _prev_html_reuse_hashes, _prev_dir_for_cache,
            observed_until=observed_until, staging_dir=staging, freshness_notice=_freshness_summary["notice_zh"],
            availability_by_uid={_u: _v[0] for _u, _v in _avail_cache_by_uid.items()},
        )
        if _stamp_reusable_html:
            _reusable_html = {**_stamp_reusable_html, **_reusable_html}
        _sb_extra = {"reusable_person_html": _reusable_html} if (_reusable_html and site_builder is build_multi_club_public_site) else {}
        try:
            site_receipt = site_builder(
                club_entries=club_entries,
                person_cards=all_person_cards,
                output_dir=public_site_root,
                site_title="CBA-KB 公开百科门户",
                observed_until=observed_until,
                story_records=stories,
                freshness_notice=_freshness_summary["notice_zh"],
                local_archive_viewer=local_archive_viewer,
                evidence_search_dirs=_ev_search_dirs,
                **_sb_extra,
            )
        finally:
            shutil.rmtree(staging / ".html_reuse_cache", ignore_errors=True)
        save_html_reuse_index(out, engine_version=_site_pkg_ver, content_hashes=_cur_html_reuse_hashes)
        _dirty_cache_reused_persons = int(site_receipt.get("reused_person_count") or 0)
        broken_links_total += int(site_receipt.get("broken_internal_links") or 0)
    pages, actual_broken = site_pages(public_site_root)
    broken_links_total = max(broken_links_total, actual_broken)
    if broken_links_total:
        raise ValueError(f"AUDIT_BROKEN_INTERNAL_LINKS:{broken_links_total}")
    inventory = story_inventory(stories, pages)
    inventory.update(portal_inventory(club_entries, all_person_cards, roster_ledger, notices, pages))
    legacy_inventory = None
    if previous.is_dir() and not (previous / INVENTORY).exists():
        legacy_pages, _ = site_pages(previous / "public_site")
        old_stories = _load_table_rows(previous / "staging", ("story_records.jsonl", "story_records.json"), ())
        legacy_inventory = story_inventory(old_stories, legacy_pages)
    audit_merges = [
        *merges,
        *registration_anchoring_merges(club_entries, revoked_bridges=verified_ten_year_revocations),
    ]
    revoked_person_disposals: List[Dict[str, Any]] = []
    if verified_ten_year_revocations:
        current_person_uids = {
            str(p.get("person_uid") or "").strip()
            for p in persons
            if isinstance(p, Mapping) and p.get("person_uid")
        }
        revoked_uids_orgs: Dict[str, Set[str]] = defaultdict(set)
        for _vrev in verified_ten_year_revocations:
            if not isinstance(_vrev, Mapping):
                continue
            _tuid = str(_vrev.get("target_uid") or _vrev.get("person_uid") or "").strip()
            if not _tuid or _tuid in current_person_uids:
                continue
            _roid = str(_vrev.get("organization_id") or "").strip()
            if _roid:
                revoked_uids_orgs[_tuid].add(_roid)
            else:
                revoked_uids_orgs.setdefault(_tuid, set())
        if revoked_uids_orgs and (previous / INVENTORY).is_file():
            for _old_rec in read_json(previous / INVENTORY, {}).values():
                if (
                    isinstance(_old_rec, Mapping)
                    and _old_rec.get("domain") == "person"
                    and _old_rec.get("record_id") in revoked_uids_orgs
                ):
                    revoked_uids_orgs[_old_rec["record_id"]].update(
                        str(o).strip() for o in (_old_rec.get("orgs") or ()) if o
                    )
        for _tuid, _orgs in sorted(revoked_uids_orgs.items()):
            for _roid in sorted(_orgs):
                revoked_person_disposals.append(
                    {
                        "domain": "person",
                        "record_id": _tuid,
                        "organization_id": _roid,
                        "reason": "TEN_YEAR_IDENTITY_REVOKED",
                    }
                )
    from ..official_events import _visible as _off_ev_visible
    row_revoked_event_disposals: List[Dict[str, Any]] = []
    if (staging / "official_events.jsonl").is_file():
        for _ev_r in _parse_json_or_jsonl_bytes((staging / "official_events.jsonl").read_bytes()):
            if isinstance(_ev_r, Mapping) and _ev_r.get("event_id") and not _off_ev_visible(dict(_ev_r), "public"):
                _rsn = "OFFICIAL_EVENT_WITHDRAWN" if str(_ev_r.get("status") or "ACTIVE").strip().upper() != "ACTIVE" else "PUBLIC_RIGHTS_REVOKED"
                for _eoid in (_ev_r.get("organization_ids") or ()):
                    if _eoid and str(_eoid).strip():
                        row_revoked_event_disposals.append({"domain": "official_event", "record_id": str(_ev_r["event_id"]).strip(), "organization_id": str(_eoid).strip(), "reason": _rsn})
    dispositions = audit_content(
        previous, inventory, pages, audit_merges, revocations,
        [*deletions, *registration_transitions, *revoked_person_disposals, *row_revoked_event_disposals],
        legacy_inventory=legacy_inventory,
    )
    _run_wiki_ratchet_gates(
        previous, public_site_root, persons, club_entries, all_person_cards, public_stats, public_games,
        unmerge_rows, revocations, deletions,
    )
    write_json(out / INVENTORY, inventory)
    dispositions.extend(stats_dispositions)
    write_json(out / "content_diff.json", {"records": dispositions})

    # Card construction has already consumed the original biography provenance.
    for name in ("person_bio_profiles.json", "bio_profiles.json"):
        path = staging / name
        if path.is_file():
            bio = json.loads(path.read_bytes())
            projected = project_bio_without_evidence_digests(bio)
            if projected != bio:
                atomic(path, json.dumps(projected, ensure_ascii=False).encode("utf-8"))

    # REQ-260: Emit Published Projection View + Bidirectional 100% Lineage Accounting Ledger
    generation_id = str(checkpoint.get("release_id") or source_manifest or f"gen-{observed_until}")
    if (revocations or deletions or unmerge_rows) and not checkpoint.get("release_id"):
        generation_id = f"{generation_id}-ctrl-{control_digest[:8]}"
    public_temporal_facts = tuple(
        f for f in req260_canonical_facts
        if f.get("public_export_allowed") is True and f.get("visibility") == "public_safe"
    )
    winning_contracts_by_uid: Dict[str, Dict[str, Any]] = {}
    for m_row in master_rows:
        if not isinstance(m_row, Mapping) or m_row.get("identity_track") == "UNDECIDED":
            continue
        m_uid = str(m_row.get("person_uid") or m_row.get("player_uid") or "").strip()
        if not m_uid:
            continue
        winning_contracts_by_uid[m_uid] = {
            "season": m_row.get("season"),
            "organization_id": m_row.get("organization_id"),
            "club_official": m_row.get("club_official") or m_row.get("organization_name"),
            "status_code": m_row.get("status_code") or "REGISTERED",
            "display_status": m_row.get("display_status") or m_row.get("registration_status"),
            "contract_category": m_row.get("contract_category"),
            "contract_expires_on": m_row.get("contract_expires_on"),
            "contract_term_raw": m_row.get("contract_term_raw"),
            "registration_stage": m_row.get("registration_stage"),
            "registration_method": m_row.get("registration_method"),
            "former_club_raw": m_row.get("former_club_raw"),
        }
    from ..mcp_domains.comparisons_and_slots import build_club_honest_slots as _ppv_honest_slots

    _honors_clubs_map = (_club_honors_doc.get("clubs") or {}) if isinstance(_club_honors_doc, Mapping) else {}
    projected_clubs = tuple(
        {
            "organization_id": str(c.get("organization_id") or ""),
            "display_club_name": str(c.get("canonical_name") or c.get("short_name") or ""),
            "short_name": str(c.get("short_name") or ""),
            "status": str(c.get("status") or "ACTIVE"),
            "aliases": list(c.get("aliases") or ()),
            **_ppv_honest_slots(
                str(c.get("organization_id") or ""),
                _honors_clubs_map.get(str(c.get("organization_id") or "")) if isinstance(_honors_clubs_map, Mapping) else None,
                verified_shas=_early_verified_shas,
            ),
            "roster_change_events": list(_prebuckets["rce_by_org"].get(str(c.get("organization_id") or ""), ())),
        }
        for c in organizations
        if isinstance(c, Mapping) and c.get("organization_id")
    )
    public_games_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for pg_row in public_games:
        if isinstance(pg_row, Mapping) and pg_row.get("person_uid"):
            public_games_by_uid[str(pg_row["person_uid"]).strip()].append(dict(pg_row))
    public_combines_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for pc_row in public_combine_rows:
        if isinstance(pc_row, Mapping) and pc_row.get("person_uid"):
            public_combines_by_uid[str(pc_row["person_uid"]).strip()].append(dict(pc_row))

    from ..mcp_domains.comparisons_and_slots import filter_public_relationships as _ppv_filter_rels
    from ..social_workbench import project_social_for_person as _ppv_project_social

    _ppv_grass_rows = (
        jsonl_rows((staging / "grassroots_registrations_2025.jsonl").read_bytes())
        if (staging / "grassroots_registrations_2025.jsonl").is_file()
        else []
    )
    _ppv_grass_uids = {
        str(g.get("person_uid") or "").strip()
        for g in _ppv_grass_rows
        if isinstance(g, Mapping) and str(g.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-")
    }
    _ppv_grass_names = {
        str(g.get("canonical_name") or "").strip()
        for g in _ppv_grass_rows
        if isinstance(g, Mapping) and str(g.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-") and g.get("canonical_name")
    }
    _ppv_relationships_rows = (
        jsonl_rows((staging / "person_relationships.jsonl").read_bytes())
        if (staging / "person_relationships.jsonl").is_file()
        else []
    )

    _ppv_bio_by_uid: Dict[str, Mapping[str, Any]] = {}
    if isinstance(bio_profiles, Mapping):
        if isinstance(bio_profiles.get("profiles"), list):
            for _bp in bio_profiles["profiles"]:
                if isinstance(_bp, Mapping) and _bp.get("person_uid"):
                    _ppv_bio_by_uid[str(_bp["person_uid"]).strip()] = _bp
        for _bk, _bv in bio_profiles.items():
            if _bk != "profiles" and isinstance(_bv, Mapping):
                _ppv_bio_by_uid.setdefault(str(_bv.get("person_uid") or _bk).strip(), _bv)
    elif isinstance(bio_profiles, list):
        for _bp in bio_profiles:
            if isinstance(_bp, Mapping) and _bp.get("person_uid"):
                _ppv_bio_by_uid[str(_bp["person_uid"]).strip()] = _bp

    def _project_ppv_person(p: Mapping[str, Any]) -> Dict[str, Any]:
        uid = str(p.get("person_uid") or "").strip()
        is_grass = uid.upper().startswith("PERS-GRASS-") or uid in _ppv_grass_uids
        if is_grass:
            social_profiles_pub: List[Dict[str, Any]] = []
            rels_pub: List[Dict[str, Any]] = []
        else:
            _sp_list = (
                list(social_profiles_doc.get("profiles") or ())
                if isinstance(social_profiles_doc, Mapping)
                else list(social_profiles_doc or ())
            )
            social_proj = _ppv_project_social(
                uid,
                profiles=_sp_list,
                posts=_prebuckets["social_by_uid"].get(uid, ()),
                visibility="public_safe",
            )
            social_profiles_pub = list(social_proj.get("accounts") or ()) if isinstance(social_proj, Mapping) else []
            rels_pub = _ppv_filter_rels(
                _ppv_relationships_rows,
                person_uid=uid,
                minor_uids=_ppv_grass_uids,
                minor_names=_ppv_grass_names,
            )
        from ..kc_visibility import project_public_bio as _ppv_project_bio
        from ..mcp_domains.roster_and_origins import format_person_origins
        _raw_ppv_bio = _ppv_bio_by_uid.get(uid, {})
        _pub_ppv_bio = _ppv_project_bio(_raw_ppv_bio) if _raw_ppv_bio else {}
        _ppv_origins = format_person_origins(p, _pub_ppv_bio, tier="public")
        return {
            "person_uid": uid,
            "display_name": str(p.get("canonical_name") or ""),
            "birth_date": None if is_grass else resolve_public_birth_date(uid, p, _raw_ppv_bio, _prebuckets, observed_until=observed_until),
            "current_club": p.get("current_club"),
            **_ppv_origins,
            "display_role": display_role_zh(
                p.get("primary_role")
                or ((p.get("roles") or [None])[0])
                or p.get("entity_role")
                or ("PLAYER" if uid in _player_uids_evidence else None)
            ),
            "roles": list(p.get("roles") or ()),
            "winning_contract": winning_contracts_by_uid.get(uid),
            "recent_games": sorted(
                public_games_by_uid.get(uid, ()),
                key=lambda g: str(g.get("game_date") or ""),
                reverse=True,
            )[:5],
            "social_profiles": social_profiles_pub,
            "relationships": rels_pub,
            "combine_metrics": [],
            "external_entity_ids": {} if is_grass else dict(_prebuckets["ext_ids_by_uid"].get(uid) or {}),
            "roster_change_events": [] if is_grass else list(_prebuckets["rce_by_uid"].get(uid) or ()),
            **(
                {"availability_status": None, "injury_events": []}
                if is_grass
                else dict(
                    zip(
                        ("availability_status", "injury_events"),
                        (
                            _avail_cache_by_uid[uid]
                            if uid in _avail_cache_by_uid
                            else compute_public_person_availability_and_injuries(
                                uid, person_record=p, prebuckets=_prebuckets, public_match_results=public_match_results,
                                organizations=organizations, roster_ledger=_effective_roster_ledger,
                                checkpoint_target_season=checkpoint.get("target_season"), observed_until=observed_until,
                                _lookup=_sl_org_lookup, _match_index=_sl_match_index,
                            )
                        ),
                    )
                )
            ),
        }

    projected_persons = tuple(
        _project_ppv_person(p)
        for p in persons
        if isinstance(p, Mapping) and p.get("person_uid")
    )
    projection_view = PublishedProjectionView(
        schema="cba-kb.published-projection-view.v1",
        generation_id=generation_id,
        as_of=observed_until,
        visibility="public",
        clubs=projected_clubs,
        persons=projected_persons,
        temporal_facts=public_temporal_facts,
    ).to_dict()
    projection_view["winning_contracts_by_uid"] = winning_contracts_by_uid
    projection_view["freshness"] = _freshness_summary
    projection_view["match_results"] = public_match_results
    projection_view["format_anomalies"] = [
        {
            "record_key": m_row.get("record_key"),
            "organization_id": m_row.get("organization_id"),
            "season": m_row.get("season"),
            "player": m_row.get("player") or m_row.get("player_name"),
            "format_anomaly": m_row.get("format_anomaly"),
            "format_anomaly_detail": m_row.get("format_anomaly_detail"),
        }
        for m_row in master_rows
        if isinstance(m_row, Mapping) and m_row.get("format_anomaly")
    ]
    projection_view["club_cards_by_org"] = {
        str((ce.get("club_card") or {}).get("organization_id") or ""): {
            "organization_id": (ce.get("club_card") or {}).get("organization_id"),
            "club": (ce.get("club_card") or {}).get("club"),
            "markdown": ce.get("shared_markdown", (ce.get("club_card") or {}).get("markdown")),
            "active_person_uids": ce.get("active_person_uids") or [],
        }
        for ce in club_entries
        if isinstance(ce, Mapping) and (ce.get("club_card") or {}).get("organization_id")
    }
    write_json(out / "published_projection_view.json", projection_view)
    write_json(staging / "published_projection_view.json", projection_view)
    # Persist backfilled operational_checkpoint.json (release_id, code_commit, observed_until, freshness) for MCP shards
    _cp_path = staging / "operational_checkpoint.json"
    _cp_doc: Dict[str, Any] = {}
    for _cp_src in [*history, source]:
        _raw_cp_b = _cp_src.files.get("operational_checkpoint.json")
        if _raw_cp_b:
            try:
                _parsed_cp = json.loads(_raw_cp_b.decode("utf-8"))
                if isinstance(_parsed_cp, dict):
                    _cp_doc.update(_parsed_cp)
            except (ValueError, UnicodeDecodeError):
                pass
    _existing_cp = _read_json_if_exists(_cp_path, {})
    if isinstance(_existing_cp, dict):
        _cp_doc.update(_existing_cp)
    from .. import __version__ as _pkg_ver_cp
    _raw_cp_rel = str(_cp_doc.get("release_id") or "").strip()
    _cp_doc["release_id"] = _raw_cp_rel if (_raw_cp_rel and _raw_cp_rel.lower() != "unknown") else f"v{_pkg_ver_cp}"
    if _has_v33_inj_ext:
        _cp_doc["has_v33_injury_extension"] = True
    _resolved_commit = str(_cp_doc.get("code_commit") or os.environ.get("CBA_KB_CODE_COMMIT") or "").strip()
    if not _resolved_commit or _resolved_commit == "unknown":
        try:
            import subprocess as _sp
            _repo_root = Path(__file__).resolve().parents[2]
            if (_repo_root / ".git").exists():
                _git_out = _sp.check_output(
                    ["git", "-C", str(_repo_root), "rev-parse", "HEAD"],
                    stderr=_sp.DEVNULL,
                    timeout=3,
                ).decode("utf-8").strip()
                if re.fullmatch(r"[0-9a-f]{40}", _git_out):
                    _resolved_commit = _git_out
        except Exception:
            _resolved_commit = ""
    _cp_doc["code_commit"] = _resolved_commit or "unknown"
    _cp_doc["observed_until"] = str(_freshness_summary.get("as_of") or _cp_doc.get("observed_until") or observed_until)
    _cp_doc["freshness"] = _freshness_summary
    _cp_doc.pop("verified_evidence_shas", None)
    _cp_verified_shas = sorted({
        Path(_fk).stem.lower()
        for _fk, _fblob in files.items()
        if isinstance(_fk, str) and _fk.startswith("evidence/") and isinstance(_fblob, (bytes, bytearray))
        and len(Path(_fk).stem) == 64 and hashlib.sha256(_fblob).hexdigest() == Path(_fk).stem.lower()
    })
    if _cp_verified_shas:
        _cp_doc["verified_evidence_shas"] = _cp_verified_shas
    import time as _time_sl

    _id_res_metrics = ctx.get("_identity_resolution_metrics") or {}
    if _id_res_metrics:
        _cp_doc["identity_resolution_metrics"] = dict(_id_res_metrics)
    _stage_timings_ms = dict(ctx.get("_stage_timings_ms") or {})
    _t_sl_prev = float(ctx.get("_t_stage_mark") or _time_sl.monotonic())
    _t_sl_start = float(ctx.get("_t_refresh_start") or _t_sl_prev)
    _now_sl = _time_sl.monotonic()
    _stage_timings_ms["cards_site_and_ppv_ms"] = max(0, int(round((_now_sl - _t_sl_prev) * 1000)))
    _stage_timings_ms["total_ms"] = max(0, int(round((_now_sl - _t_sl_start) * 1000)))
    _t_stage_mark = _now_sl
    _cp_doc.pop("stage_timings_ms", None)
    write_json(_cp_path, _cp_doc)

    from .lineage_receipts import _finalize_lineage_shards_and_receipt
    _next_ctx = dict(ctx)
    _next_ctx.update({k: v for k, v in locals().items() if k not in ('ctx', '_next_ctx')})
    return _finalize_lineage_shards_and_receipt(_next_ctx)
