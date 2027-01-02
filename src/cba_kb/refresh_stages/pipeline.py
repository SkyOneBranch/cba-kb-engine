"""Core refresh pipeline orchestration (REQ-269 M1)."""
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
import time
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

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
from ..official_events import OfficialEvents, propagate_latest_event_revocations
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

from .anchoring import _anchor_ten_year_registrations, _normalize_role_tenures
from .audits_and_gates import (
    _discover_configured_clubs,
    _load_table_rows,
    _old_business,
    _read_json_if_exists,
    _refresh_candidate_inputs,
    _should_skip_source_rel,
    public_refresh_error,
    validate_profile_config,
)
from .freshness_and_noop import (
    _apply_noop_heartbeat_short_circuit,
    _can_short_circuit_noop,
    _compute_operational_freshness_digest,
    _compute_refresh_digests,
    _resolve_authoritative_observed_until,
    _resolve_ledger_previous_dir,
)
from .projections import (
    _append_notices,
    _append_registration_sources,
    _apply_collector_projection,
    _apply_staff_projection,
    _project_stats,
    _promote_and_cluster_stories,
    _stats_inputs,
    _synthesize_retired_jerseys_into_honors,
    _verified_notices,
)
from .pipeline_stage_runners import (
    _normalize_bio_profiles_doc,
    _run_bio_and_optional_tables_stage,
    _run_controls_stories_and_social_stage,
    _run_temporal_active_state_stage,
    _run_ten_year_domestic_corpus_stage,
)
from .site_and_lineage import _build_site_shards_and_receipt

__all__ = [
    "_build_refresh_output",
    "_normalize_bio_profiles_doc",
    "_run_bio_and_optional_tables_stage",
    "_run_controls_stories_and_social_stage",
    "_run_refresh_instance_shards",
    "_run_temporal_active_state_stage",
    "_run_ten_year_domestic_corpus_stage",
]

def _build_refresh_output(
    source,
    files,
    out: Path,
    *,
    previous: Path,
    ledger_previous: Optional[Path] = None,
    history,
    public_rights_generation,
    revocations,
    deletions,
    attestation_key: bytes,
    reject_synthetic_stubs: bool,
    build_single_bundle: bool,
    reference_year: int,
    local_archive_viewer: bool = True,
    counter_baselines: Optional[Mapping[str, int]] = None,
    enforce_production_floors: bool = False,
    force_rebuild: bool = False,
    history_snapshot_dir: Optional[Path | str] = None,
    cbanet_snapshot_dir: Optional[Path | str] = None,
    fiba_snapshot_dir: Optional[Path | str] = None,
    tactical_snapshot_dir: Optional[Path | str] = None,
) -> tuple[dict, list, dict]:
    _t_refresh_start = time.monotonic()
    _t_stage_mark = _t_refresh_start
    _stage_timings_ms: Dict[str, int] = {}
    paths = sorted(files)
    source_manifest = source.manifest_sha
    collector_manifest = legacy_collector_digest(source.files.get("collector_shard_manifest.json"))
    contract_admission = inspect_domain_admission(source)
    business_digest, control_digest, admission_digest = _compute_refresh_digests(
        source, history, previous, revocations, deletions, contract_admission
    )
    has_upstream_freshness, operational_freshness_digest = _compute_operational_freshness_digest(source)
    if not force_rebuild and _can_short_circuit_noop(
        previous,
        source,
        history,
        business_digest,
        control_digest,
        admission_digest,
        has_upstream_freshness,
        operational_freshness_digest,
        reference_year,
        local_archive_viewer,
        counter_baselines,
        enforce_production_floors,
        reject_synthetic_stubs=reject_synthetic_stubs,
        history_snapshot_dir=history_snapshot_dir,
        cbanet_snapshot_dir=cbanet_snapshot_dir,
        fiba_snapshot_dir=fiba_snapshot_dir,
        tactical_snapshot_dir=tactical_snapshot_dir,
    ):
        return _apply_noop_heartbeat_short_circuit(
            source,
            history,
            previous,
            out,
            attestation_key=attestation_key,
            reject_synthetic_stubs=reject_synthetic_stubs,
            build_single_bundle=build_single_bundle,
            reference_year=reference_year,
            local_archive_viewer=local_archive_viewer,
            public_rights_generation=public_rights_generation,
            contract_admission=contract_admission,
            business_digest=business_digest,
            control_digest=control_digest,
            admission_digest=admission_digest,
            operational_freshness_digest=operational_freshness_digest,
            refresh_start_monotonic=_t_refresh_start,
        )
    demand_name = "demand_receipts.jsonl"
    previous_demand = previous / "staging" / demand_name
    normalized_receipts = None
    quarantine = {}
    old_receipts = (
        ingest_demand_receipts(normalize_demand_receipts(previous_demand.read_bytes()))[0]
        if previous_demand.is_file() else b""
    )
    if demand_name in paths:
        new_receipts, quarantine = ingest_demand_receipts(files[demand_name])
        normalized_receipts = normalize_demand_receipts(old_receipts + b"\n" + new_receipts)
    elif old_receipts:
        normalized_receipts = normalize_demand_receipts(old_receipts)

    staging = out / "staging"
    staging.mkdir(parents=True, exist_ok=True)

    # Copy only verified snapshot bytes. Inbox feeds use a private scratch directory.
    copied_files = 0
    feeds_dir = out / ".incoming-social-feeds"
    for rel in paths:
        if rel.startswith("inbox/social_feeds/"):
            target = feeds_dir / rel.removeprefix("inbox/social_feeds/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(files[rel])
            continue
        if (
            rel in CONTROLS or rel in COLLECTOR_ROWS
            or rel in (EVIDENCE_RECEIPT, ".identity-links.lock", "manifest.json", "shard_manifest.json")
            or Path(rel).name.endswith(".refresh-lock") or _should_skip_source_rel(rel)
        ):
            continue
        dest = staging / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(normalized_receipts if rel == demand_name else files[rel])
        copied_files += 1

    if normalized_receipts is not None:
        atomic(staging / demand_name, normalized_receipts)

    audit_path = staging / "identity_unmerge_ledger.jsonl"
    previous_staging = previous / "staging"
    audits = []
    for path in (previous_staging / audit_path.name, audit_path):
        if path.is_file():
            audits.extend(jsonl_rows(path.read_bytes()))
    for path in (previous_staging / "identity_links.jsonl", staging / "identity_links.jsonl"):
        if path.is_file():
            audits.extend(
                row for row in jsonl_rows(path.read_bytes())
                if row.get("status") in ("UNMERGED", "REVOKED") or "operated_at" in row
            )
    if audits:
        unique = {evidence_row_fingerprint(row): row for row in audits}
        atomic(audit_path, jsonl_bytes(list(unique.values())))

    _ctrl_stage = _run_controls_stories_and_social_stage(
        staging,
        feeds_dir,
        source=source,
        history=history,
        revocations=revocations,
        deletions=deletions,
        reject_synthetic_stubs=reject_synthetic_stubs,
    )
    identity_links = _ctrl_stage["identity_links"]
    notices = _ctrl_stage["notices"]
    shared_notices = _ctrl_stage["shared_notices"]
    merges = _ctrl_stage["merges"]
    stories = _ctrl_stage["stories"]
    shard_stories = _ctrl_stage["shard_stories"]
    story_count = _ctrl_stage["story_count"]

    _now_m = time.monotonic()
    _stage_timings_ms["staging_and_controls_ms"] = max(0, int(round((_now_m - _t_stage_mark) * 1000)))
    _t_stage_mark = _now_m
    # 4. Deterministic three-tier identity resolution + season_stats & game_logs PERS-* bridge & flatten
    reg_doc = _read_json_if_exists(staging / "person_registry.json", {})
    persons = (reg_doc.get("persons") or []) if isinstance(reg_doc, dict) else (reg_doc if isinstance(reg_doc, list) else [])
    org_doc = _read_json_if_exists(staging / "organization_profiles.json", {})
    organizations = (org_doc.get("organizations") or []) if isinstance(org_doc, dict) else (org_doc if isinstance(org_doc, list) else [])

    seed_uids: set[str] = set()
    for seed_blob in [
        *[
            (item.expanded_files() if hasattr(item, "expanded_files") else item.files).get("person_registry.json")
            for item in history
        ],
        (previous / "staging" / "person_registry.json").read_bytes() if (previous / "staging" / "person_registry.json").is_file() else None,
    ]:
        if seed_blob:
            try:
                seed_parsed = json.loads(seed_blob)
                seed_list = seed_parsed.get("persons") if isinstance(seed_parsed, dict) else seed_parsed
                for sp in seed_list or ():
                    if isinstance(sp, dict) and sp.get("person_uid"):
                        seed_uids.add(str(sp["person_uid"]))
            except (json.JSONDecodeError, TypeError):
                pass

    raw_reg_rows = []
    for item in [*history, source]:
        if getattr(item, "manifest_sha", None) is None:
            item_files = item.files
        else:
            item_files = item.expanded_files() if hasattr(item, "expanded_files") else item.files
        raw_reg_rows.extend(json_objects(item_files.get("registration_roster.jsonl"), "REGISTRATION_INPUT_INVALID"))
    unmerge_rows = jsonl_rows(audit_path.read_bytes()) if audit_path.is_file() else []
    persons, uid_remap, identity_merges, _filtered_reg_rows, unresolved_registrations = resolve_identity_merges(
        persons, raw_reg_rows, organizations, identity_links, unmerge_rows, seed_uids=seed_uids,
    )
    pre_revocation_person_orgs: Dict[str, Set[str]] = {}
    for p in persons:
        if not isinstance(p, Mapping) or not p.get("person_uid"):
            continue
        p_uid = str(p["person_uid"]).strip()
        p_orgs = pre_revocation_person_orgs.setdefault(p_uid, set())
        for fk in ("organization_id", "primary_organization_id"):
            fv = str(p.get(fk) or "").strip()
            if fv:
                p_orgs.add(fv)
        for t in p.get("role_tenures") or ():
            if isinstance(t, Mapping) and t.get("organization_id"):
                p_orgs.add(str(t["organization_id"]).strip())
    for rr in raw_reg_rows:
        if isinstance(rr, Mapping) and rr.get("person_uid") and rr.get("organization_id"):
            pre_revocation_person_orgs.setdefault(str(rr["person_uid"]).strip(), set()).add(
                str(rr["organization_id"]).strip()
            )
    isolated_uids = {
        str(r.get("person_uid") or "")
        for r in unresolved_registrations
        if str(r.get("person_uid") or "").startswith("PERS-")
    }
    revoked_person_uids = {
        str(p.get("person_uid") or "")
        for p in persons
        if isinstance(p, Mapping) and p.get("person_uid")
        and (
            _p_uid := str(p.get("person_uid") or "").strip()
        )
        and (
            _p_orgs := tuple(pre_revocation_person_orgs.get(_p_uid, ()))
        ) is not None
        and any(
            applies(op, "person", _p_uid, _p_orgs)
            or (
                str(op.get("domain") or "").lower() in ("person", "persons")
                and str(op.get("record_id") or "") == _p_uid
                and (not _p_orgs or str(op.get("organization_id") or "") in _p_orgs)
            )
            for op in [*revocations, *deletions]
        )
    }
    if revoked_person_uids:
        persons = [
            p for p in persons
            if not (isinstance(p, Mapping) and str(p.get("person_uid") or "") in revoked_person_uids)
        ]
        isolated_uids |= revoked_person_uids
    for p in persons:
        if isinstance(p, dict):
            validate_display_slot_value(p.get("canonical_name"), slot_name="person.canonical_name")
            validate_display_slot_value(p.get("current_club"), slot_name="person.current_club")
            validate_display_slot_value(p.get("primary_club"), slot_name="person.primary_club")
            for t in p.get("role_tenures") or ():
                if isinstance(t, Mapping):
                    validate_display_slot_value(t.get("organization_name"), slot_name="tenure.organization_name")
                    validate_display_slot_value(t.get("club"), slot_name="tenure.club")
            _normalize_role_tenures(p, organizations=organizations)
    write_json(
        staging / "person_registry.json",
        {
            **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
            "persons": persons,
        },
    )
    if uid_remap:
        if (staging / "story_records.jsonl").is_file():
            stories_remapped = rewrite_rows_uid(_parse_json_or_jsonl_bytes((staging / "story_records.jsonl").read_bytes()), uid_remap)
            atomic(staging / "story_records.jsonl", jsonl_bytes(stories_remapped))
            stories = rewrite_rows_uid(stories, uid_remap)
        if (staging / "official_events.jsonl").is_file():
            orig_events = _parse_json_or_jsonl_bytes((staging / "official_events.jsonl").read_bytes())
            events_remapped = propagate_latest_event_revocations(rewrite_rows_uid(orig_events, uid_remap))
            if events_remapped != orig_events:
                events_bytes = jsonl_bytes(events_remapped)
                atomic(staging / "official_events.jsonl", events_bytes)
                receipt_path = staging / EVIDENCE_RECEIPT
                if receipt_path.is_file():
                    receipt_fps = set(json.loads(receipt_path.read_bytes()))
                    for orig_ev, new_ev in zip(orig_events, events_remapped):
                        if orig_ev != new_ev and evidence_row_fingerprint(orig_ev) in receipt_fps:
                            receipt_fps.add(evidence_row_fingerprint(new_ev))
                    atomic(receipt_path, json.dumps(sorted(receipt_fps)).encode())
            notices = rewrite_rows_uid(notices, uid_remap)
            shared_notices = rewrite_rows_uid(shared_notices, uid_remap)
    write_json(out / "refresh_identity_merges.json", {"merges": identity_merges, "uid_remap": uid_remap})
    if unresolved_registrations:
        write_json(out / "unresolved_registrations.json", {"registrations": unresolved_registrations})

    for path in [*staging.glob("season_stats*.json*"), *staging.glob("career_stats.json*"),
                 *(staging / "game_logs").glob("*.json*")]:
        path.unlink()
    glogs_dir = staging / "game_logs"
    norm_season, norm_games, stats_dispositions = _project_stats(
        source, history, previous, persons, organizations, identity_links, revocations, deletions,
        uid_remap=uid_remap,
    )
    from ..game_stats import compute_match_key_players
    from ..phase2_guardrails import (
        count_ten_year_undecided_rows,
        filter_sourced_relationships,
        withhold_and_flag_implausible_official_numbers,
    )
    from ..refresh_inputs import deduplicate_match_results

    raw_match_results = _load_table_rows(staging, ("match_results.jsonl", "match_results.json"), ())
    _dedup_matches = deduplicate_match_results(raw_match_results, organizations=organizations)
    match_results_list: List[Dict[str, Any]] = []
    for _mr in _dedup_matches:
        _gid_mr = str(_mr.get("game_id") or "").strip()
        _mr_orgs = {
            str(_mr.get("home_org_id") or "").strip(),
            str(_mr.get("away_org_id") or "").strip(),
        } - {""}
        _mr_ops = [
            op for op in [*deletions, *revocations]
            if any(applies(op, "match_results", mid, _mr_orgs) for mid in (_gid_mr, str(_mr.get("record_id") or "").strip(), "*") if mid)
        ]
        if any("channels" not in op for op in _mr_ops):
            continue
        if _mr_ops:
            _mr = {**_mr, "public_rights_revoked": True}
        match_results_list.append(_mr)

    raw_combine_rows = _load_table_rows(staging, ("physical_combine_metrics.jsonl", "physical_combine_metrics.json"), ())
    filtered_combine_rows: List[Dict[str, Any]] = []
    for _cm in raw_combine_rows:
        if not isinstance(_cm, Mapping):
            continue
        _cm_rid = str(_cm.get("record_id") or "").strip()
        _cm_uid = str(_cm.get("person_uid") or "").strip()
        _cm_orgs = {
            str(_cm.get(k) or "").strip()
            for k in ("organization_id", "team_id", "club")
            if str(_cm.get(k) or "").strip()
        }
        _cm_ops = [
            op for op in [*deletions, *revocations]
            if any(
                applies(op, "physical_combine_metrics", mid, _cm_orgs)
                for mid in (_cm_rid, _cm_uid, "*")
                if mid
            )
        ]
        if any("channels" not in op for op in _cm_ops):
            continue
        if _cm_ops:
            _cm = {**_cm, "public_rights_revoked": True}
        filtered_combine_rows.append(dict(_cm))

    raw_rel_rows = _load_table_rows(staging, ("person_relationships.jsonl", "person_relationships.json"), ())
    sourced_relationships = filter_sourced_relationships(raw_rel_rows)
    if (staging / "person_relationships.jsonl").is_file() or sourced_relationships:
        atomic(staging / "person_relationships.jsonl", jsonl_bytes(sourced_relationships))

    _, clean_combine_rows, norm_games, _stats_anomalies = withhold_and_flag_implausible_official_numbers(
        {}, filtered_combine_rows, norm_games
    )
    withheld_anomalies_all: List[Dict[str, Any]] = list(_stats_anomalies)
    if (staging / "physical_combine_metrics.jsonl").is_file() or clean_combine_rows:
        atomic(staging / "physical_combine_metrics.jsonl", jsonl_bytes(clean_combine_rows))
    from ..mcp_domains.domain_freshness import stage_per_game_quarantine_and_health
    match_results_list, norm_games, quarantined_games_list = stage_per_game_quarantine_and_health(
        staging, files, match_results_list, norm_games,
        load_table_rows=_load_table_rows, parse_rows=_parse_json_or_jsonl_bytes, atomic_write=atomic, to_jsonl=jsonl_bytes, source_root=getattr(source, "path", None) or getattr(source, "root", None),
    )
    _kp_by_gid_pipe: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for _g_kp in norm_games:
        if stat_visible_to_tier(_g_kp, "public"):
            _gid_kp = str(_g_kp.get("game_id") or "").strip()
            if _gid_kp:
                _kp_by_gid_pipe[_gid_kp].append(_g_kp)
    for mr in match_results_list:
        if str(mr.get("status") or "").strip().upper() == "FINAL":
            mr["key_players"] = compute_match_key_players(
                mr, _kp_by_gid_pipe.get(str(mr.get("game_id") or "").strip(), ()),
            )
    if (staging / "match_results.jsonl").is_file() or match_results_list:
        atomic(staging / "match_results.jsonl", jsonl_bytes(match_results_list))
    public_match_results = [project_public_stat_row(mr) for mr in match_results_list if stat_visible_to_tier(mr, "public")]
    public_combine_rows = [project_public_stat_row(cm) for cm in clean_combine_rows if stat_visible_to_tier(cm, "public")]

    if norm_season:
        atomic(
            staging / "season_stats.jsonl",
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in norm_season).encode("utf-8"),
        )
    if norm_games:
        glogs_dir.mkdir(parents=True, exist_ok=True)
        atomic(
            glogs_dir / "game_logs.jsonl",
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in norm_games).encode("utf-8"),
        )

    # 5. Rebuild club panorama cards + full person cards + shared PUBLIC_SAFE static site
    # REQ-260 Stage 2: Ingest 10-year domestic CSV + identity_registry.json (21 clubs incl. ORG-CBA-BAYI)
    (
        verified_ten_year_rows,
        undecided_by_org,
        ten_year_lineage_inputs,
        blocked_ten_year_targets,
    ) = _run_ten_year_domestic_corpus_stage(
        staging,
        out,
        source=source,
        history=history,
        persons=persons,
        organizations=organizations,
        reg_doc=reg_doc,
        org_doc=org_doc,
        unmerge_rows=unmerge_rows,
        revocations=revocations,
    )

    clubs = _discover_configured_clubs(staging, organizations)
    checkpoint = _read_json_if_exists(staging / "operational_checkpoint.json", {})
    observed_until = _resolve_authoritative_observed_until(source, history, staging, checkpoint)
    target_season = str(checkpoint.get("target_season") or "2026-2027")
    roster_ledger = _parse_json_or_jsonl_bytes((staging / "club_season_roster_ledger.jsonl").read_bytes()) if (staging / "club_season_roster_ledger.jsonl").is_file() else []
    if verified_ten_year_rows or undecided_by_org:
        master_rows = [
            *verified_ten_year_rows,
            *(row for rows_list in undecided_by_org.values() for row in rows_list),
        ]
    else:
        _seen_dom_rks: set[str] = set()
        master_rows = []
        for row in _load_table_rows(
            staging, ("master_rows.json", "master_rows.jsonl", "domestic_registrations.jsonl"), ("*注册权威总表*.csv", "master_rows.csv")
        ):
            if not record_visible_to_tier(row, "public"):
                continue
            _drk = str(row.get("record_key") or "").strip() if isinstance(row, Mapping) else ""
            if _drk and _drk in _seen_dom_rks:
                continue
            if _drk:
                _seen_dom_rks.add(_drk)
            master_rows.append(row)
    foreign_rows = [row for row in _load_table_rows(
        staging, ("foreign_rows.json", "foreign_rows.jsonl"), ("*外籍球员注册*.csv", "foreign_rows.csv")
    ) if record_visible_to_tier(row, "public")]
    identity_registry = _read_json_if_exists(staging / "identity_registry.json", None)
    _opt_stage = _run_bio_and_optional_tables_stage(
        staging,
        uid_remap=uid_remap,
        revocations=revocations,
        deletions=deletions,
    )
    bio_profiles = _opt_stage["bio_profiles"]
    overseas_tenures = _opt_stage["overseas_tenures"]
    overseas_profile_links_absorbed = _opt_stage["overseas_profile_links_absorbed"]
    youth_tenures = _opt_stage["youth_tenures"]
    youth_placeholders_isolated = _opt_stage["youth_placeholders_isolated"]
    staff_snapshots = _opt_stage["staff_snapshots"]
    social_profiles_doc = _opt_stage["social_profiles_doc"]
    social_posts = _opt_stage["social_posts"]
    minor_blocked_posts = _opt_stage["minor_blocked_posts"]
    roster_ledger = rewrite_rows_uid(roster_ledger, uid_remap)
    master_rows = rewrite_rows_uid(master_rows, uid_remap)
    foreign_rows = rewrite_rows_uid(foreign_rows, uid_remap)
    source_quarantine = Counter()
    req260_conflicts: List[Dict[str, Any]] = []
    req260_reg_dispositions: List[tuple[str, str, str]] = []
    req260_canonical_facts: List[Dict[str, Any]] = []
    managed_registrations, registration_transitions = _apply_collector_projection(
        source, history, out, previous, staging, observed_until, target_season, persons, clubs, roster_ledger,
        master_rows, foreign_rows, staff_snapshots, social_profiles_doc, identity_links, source_quarantine,
        revocations, deletions, uid_remap=uid_remap, isolated_uids=isolated_uids,
        conflicts_out=req260_conflicts, dispositions_out=req260_reg_dispositions,
        canonical_facts_out=req260_canonical_facts,
    )
    _effective_roster_ledger = (
        _parse_json_or_jsonl_bytes((staging / "club_season_roster_ledger.jsonl").read_bytes())
        if (staging / "club_season_roster_ledger.jsonl").is_file()
        else roster_ledger
    )
    # REQ-262 Module 1: Single temporal active state machine + strip bio dynamic override + C8 bio.evidence_refs dedup
    _person_state_by_uid, _player_uids_evidence = _run_temporal_active_state_stage(
        staging,
        target_season=target_season,
        clubs=clubs,
        persons=persons,
        reg_doc=reg_doc,
        bio_profiles=bio_profiles,
        roster_ledger=roster_ledger,
        master_rows=master_rows,
        foreign_rows=foreign_rows,
        norm_season=norm_season,
        staff_snapshots=staff_snapshots,
        managed_registrations=managed_registrations,
    )

    _now_m = time.monotonic()
    _stage_timings_ms["identity_and_stats_ms"] = max(0, int(round((_now_m - _t_stage_mark) * 1000)))
    _t_stage_mark = _now_m
    from .pipeline_io import _finalize_pipeline_inputs_and_dispatch
    return _finalize_pipeline_inputs_and_dispatch(locals())


from .pipeline_io import _run_refresh_instance_shards  # noqa: E402,F401
