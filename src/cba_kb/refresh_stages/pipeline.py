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
from .site_and_lineage import _build_site_shards_and_receipt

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

    identity_links, _raw_public_notices = _verified_notices(staging, source=source, history=history)
    from ..mcp_domains.availability_and_injuries import _injury_op_matches
    _site_blocked_eids: set[str] = set()
    if (staging / "official_events.jsonl").is_file():
        _orig_off_rows = [dict(r) for r in _parse_json_or_jsonl_bytes((staging / "official_events.jsonl").read_bytes()) if isinstance(r, Mapping)]
        _step1_rows: List[Dict[str, Any]] = []
        _added_fps: List[str] = []
        _rcpt_p = staging / EVIDENCE_RECEIPT
        _orig_fps = set(json.loads(_rcpt_p.read_bytes())) if _rcpt_p.is_file() else set()
        for _orow in _orig_off_rows:
            _mut_off = dict(_orow)
            if _orow.get("deleted") is True or any(_injury_op_matches(_op, _orow) for _op in (deletions or ()) if isinstance(_op, Mapping)):
                _mut_off["deleted"] = True
            _or_rights = dict(_orow.get("rights") or {}) if isinstance(_orow.get("rights"), Mapping) else {}
            _orig_pub_ok = (_orow.get("public_export_allowed") is not False) and (_or_rights.get("public_export_allowed") is True)
            _r_pub_rev = bool(_orow.get("public_rights_revoked") is True or _or_rights.get("public_rights_revoked") is True)
            _r_site_rev = bool(_orow.get("public_site_revoked") is True or _or_rights.get("public_site_revoked") is True)
            _rev_chs_off = {str(c).strip() for c in (*(_orow.get("revoked_channels") or ()), *(_or_rights.get("revoked_channels") or ())) if str(c).strip()}
            if _r_site_rev:
                _rev_chs_off.add("public_site")
            if _r_pub_rev:
                _rev_chs_off.update(("public_site", "mcp_public"))
            _rev_chs_off.update(
                str(_ch).strip()
                for _op in (revocations or ())
                if isinstance(_op, Mapping) and _injury_op_matches(_op, _orow)
                for _ch in (_op.get("channels") or ("public_site", "mcp_public"))
                if str(_ch).strip()
            )
            if _rev_chs_off and ("public_site" in _rev_chs_off or "mcp_public" in _rev_chs_off):
                if _orig_pub_ok and "club_media" not in _rev_chs_off:
                    _or_rights["club_media_allowed"] = True
                _or_rights["public_export_allowed"] = False
                _mut_off["rights"] = _or_rights
                _mut_off["revoked_channels"] = sorted(_rev_chs_off)
                if "public_site" in _rev_chs_off:
                    _mut_off["public_site_revoked"] = True
                if _r_pub_rev or ("public_site" in _rev_chs_off and "mcp_public" in _rev_chs_off):
                    _mut_off["public_rights_revoked"] = True
                if _mut_off.get("visibility") == "public_safe":
                    _mut_off["visibility"] = "club_media"
            _step1_rows.append(_mut_off)
        _prop_rows = propagate_latest_event_revocations(_step1_rows)
        _clean_off_rows: List[Dict[str, Any]] = []
        for _orow, _prow in zip(_orig_off_rows, _prop_rows):
            _peid = str(_prow.get("event_id") or "").strip()
            if _prow.get("deleted") is True:
                if _peid:
                    _site_blocked_eids.add(_peid)
                continue
            if _peid and (_prow.get("public_site_revoked") is True or "public_site" in (_prow.get("revoked_channels") or ()) or _prow.get("visibility") == "internal_full"):
                _site_blocked_eids.add(_peid)
            if _prow != _orow and evidence_row_fingerprint(_orow) in _orig_fps:
                _added_fps.append(evidence_row_fingerprint(_prow))
            _clean_off_rows.append(_prow)
        if _added_fps and _rcpt_p.is_file():
            atomic(_rcpt_p, json.dumps(sorted(_orig_fps | set(_added_fps))).encode("utf-8"))
        if _clean_off_rows != _orig_off_rows:
            atomic(staging / "official_events.jsonl", jsonl_bytes(_clean_off_rows))
    notices = [
        _n for _n in _raw_public_notices
        if str(_n.get("event_id") or "").strip() not in _site_blocked_eids
        and not any(_injury_op_matches(_op, _n) for _op in (deletions or ()) if isinstance(_op, Mapping))
        and not any(("public_site" in (_op.get("channels") or ("public_site",))) and _injury_op_matches(_op, _n) for _op in (revocations or ()) if isinstance(_op, Mapping))
    ]
    shared_notices = [
        _n for _n in notices
        if not any(("mcp_public" in (_op.get("channels") or ("mcp_public",))) and _injury_op_matches(_op, _n) for _op in (revocations or ()) if isinstance(_op, Mapping))
    ]

    # Story rights are applied independently to the two public surfaces.
    clustered, merges = _promote_and_cluster_stories(staging)
    clustered = [row for row in clustered if not any(
        applies(op, "story", row.get("story_id"), row.get("organization_ids") or ()) for op in deletions
    )]
    stories = [row for row in clustered if not any(
        "public_site" in op["channels"] and applies(op, "story", row.get("story_id"), row.get("organization_ids") or ())
        for op in revocations
    )]
    shard_stories = [
        {**row, "visibility_policy": {**(row.get("visibility_policy") or {}), "public_export_allowed": False}}
        if any("mcp_public" in op["channels"] and applies(
            op, "story", row.get("story_id"), row.get("organization_ids") or ())
            for op in revocations) else row
        for row in clustered
    ]
    if (staging / "story_records.jsonl").exists():
        atomic(staging / "story_records.jsonl", jsonl_bytes(shard_stories))
    story_count = sum((row.get("visibility_policy") or {}).get("public_export_allowed") is True
                      for row in shard_stories)

    # 3. Social workbench & feed batch application
    wb_csv = staging / "social_accounts_workbench.csv"
    profiles_out = staging / "social_profiles.json"
    if wb_csv.is_file():
        apply_social_workbench_csv(wb_csv, output_path=profiles_out, reject_synthetic_stubs=reject_synthetic_stubs)
    if feeds_dir.is_dir():
        ingest_social_feed_batch(
            feeds_dir,
            output_posts_path=staging / "social_posts.jsonl",
            profiles_path=profiles_out if profiles_out.is_file() else None,
            reject_synthetic_stubs=reject_synthetic_stubs,
        )

        shutil.rmtree(feeds_dir)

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
    ten_year_lineage_inputs: List[Dict[str, Any]] = []
    undecided_by_org: Dict[str, List[Dict[str, Any]]] = {}
    verified_ten_year_rows: List[Dict[str, Any]] = []
    all_csv_rows: List[Dict[str, Any]] = []
    blocked_ten_year_targets: Set[str] = set()
    raw_domestic_csv_paths = sorted(
        {*staging.glob("*注册权威总表*.csv"), *staging.glob("*domestic*registration*.csv")}
    )
    if raw_domestic_csv_paths:
        import csv as _csv
        import io as _io
        id_reg_doc = (
            _read_json_if_exists(staging / "player_identity" / "identity_registry.json", None)
            or _read_json_if_exists(staging / "identity_registry.json", None)
        )
        if id_reg_doc is None:
            for item in [*history, source]:
                item_files = item.expanded_files() if hasattr(item, "expanded_files") else item.files
                for k_reg in ("player_identity/identity_registry.json", "identity_registry.json"):
                    if k_reg in item_files:
                        id_reg_doc = json.loads(item_files[k_reg].decode("utf-8"))
                        break
                if id_reg_doc is not None:
                    break
        csv_sha = ""
        verified_unmerge_rows = [
            u for u in unmerge_rows
            if isinstance(u, Mapping)
            and any(
                verified_evidence(item, str(u.get(pk) or "").strip().lower())
                for pk in ("authority_proof_sha256", "raw_sha256", "evidence_sha256")
                if str(u.get(pk) or "").strip()
                for item in (source, *history)
                if getattr(item, "manifest_sha", None) is not None
            )
        ]
        for csv_p in raw_domestic_csv_paths:
            raw_bytes = csv_p.read_bytes()
            csv_sha = hashlib.sha256(raw_bytes).hexdigest()
            for parsed_row in _csv.DictReader(_io.StringIO(raw_bytes.decode("utf-8-sig"))):
                parsed_row["_source_sha256"] = csv_sha
                all_csv_rows.append(parsed_row)
        if all_csv_rows:
            import copy as _copy
            verified_ten_year_rows, undecided_by_org, ten_year_lineage_inputs = ingest_ten_year_domestic_corpus(
                all_csv_rows, id_reg_doc, persons, organizations, source_sha256=csv_sha,
                unmerge_rows=unmerge_rows, revocations=revocations,
            )

            def _pre2025_bound_rks(rows: Sequence[Mapping[str, Any]]) -> Set[str]:
                rks: Set[str] = set()
                for row in rows:
                    if not isinstance(row, Mapping):
                        continue
                    rk = str(row.get("record_key") or "").strip()
                    uid = str(row.get("person_uid") or "").strip()
                    ms = str(row.get("season") or "").strip()
                    if rk and uid.startswith("PERS-") and len(ms) >= 4 and ms[:4].isdigit() and 2017 <= int(ms[:4]) <= 2024:
                        rks.add(rk)
                return rks

            if verified_unmerge_rows or revocations:
                _baseline_rows, _, _ = ingest_ten_year_domestic_corpus(
                    all_csv_rows, id_reg_doc, _copy.deepcopy(persons), _copy.deepcopy(organizations),
                    source_sha256=csv_sha, unmerge_rows=(), revocations=(),
                )
                _verified_ctrl_rows, _, _ = ingest_ten_year_domestic_corpus(
                    all_csv_rows, id_reg_doc, _copy.deepcopy(persons), _copy.deepcopy(organizations),
                    source_sha256=csv_sha, unmerge_rows=verified_unmerge_rows, revocations=revocations,
                )
                blocked_ten_year_targets = _pre2025_bound_rks(_baseline_rows) - _pre2025_bound_rks(_verified_ctrl_rows)
            for p in persons:
                if isinstance(p, dict):
                    _normalize_role_tenures(p, organizations=organizations)
            write_json(
                staging / "organization_profiles.json",
                {
                    **(org_doc if isinstance(org_doc, dict) and org_doc.get("schema") else {"schema": "cba-kb.organization-profiles.v1"}),
                    "organizations": organizations,
                },
            )
            write_json(
                out / "organization_profiles.json",
                {
                    **(org_doc if isinstance(org_doc, dict) and org_doc.get("schema") else {"schema": "cba-kb.organization-profiles.v1"}),
                    "organizations": organizations,
                },
            )
            write_json(
                staging / "person_registry.json",
                {
                    **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
                    "persons": persons,
                },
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
    from ..common import coerce_int_metric, merge_non_empty_bio_fields

    def _normalize_bio_profiles_doc(raw_doc: Any) -> Any:
        if not isinstance(raw_doc, Mapping):
            return raw_doc
        if isinstance(raw_doc.get("profiles"), Mapping):
            merged_map: Dict[str, Dict[str, Any]] = {}
            for k, v in raw_doc["profiles"].items():
                if not isinstance(v, Mapping):
                    continue
                n_uid = str(uid_remap.get(k, k) if uid_remap else (v.get("person_uid") or k)).strip()
                row_v = dict(v)
                if n_uid:
                    row_v["person_uid"] = n_uid
                prev_v = merged_map.get(n_uid)
                merged_map[n_uid] = merge_non_empty_bio_fields(prev_v, row_v) if prev_v else merge_non_empty_bio_fields({}, row_v)
            return {**raw_doc, "profiles": merged_map}
        if isinstance(raw_doc.get("profiles"), list):
            raw_rows = rewrite_rows_uid(raw_doc["profiles"], uid_remap) if uid_remap else raw_doc["profiles"]
            merged_by_uid: Dict[str, Dict[str, Any]] = {}
            passthrough_bio: List[Any] = []
            for row in raw_rows:
                if not isinstance(row, Mapping):
                    passthrough_bio.append(row)
                    continue
                b_uid = str(row.get("person_uid") or "").strip()
                if not b_uid:
                    passthrough_bio.append(merge_non_empty_bio_fields({}, row))
                    continue
                prev_v = merged_by_uid.get(b_uid)
                merged_by_uid[b_uid] = merge_non_empty_bio_fields(prev_v, row) if prev_v else merge_non_empty_bio_fields({}, row)
            return {**raw_doc, "profiles": [*merged_by_uid.values(), *passthrough_bio]}
        remapped_flat: Dict[str, Any] = {}
        for k, v in raw_doc.items():
            nk = uid_remap.get(k, k) if uid_remap else k
            if isinstance(v, Mapping):
                prev_v = remapped_flat.get(nk)
                remapped_flat[nk] = merge_non_empty_bio_fields(prev_v, v) if isinstance(prev_v, Mapping) else merge_non_empty_bio_fields({}, v)
            else:
                remapped_flat[nk] = v
        return remapped_flat

    bio_profiles = _read_json_if_exists(staging / "person_bio_profiles.json", None) or _read_json_if_exists(staging / "bio_profiles.json", None)
    if bio_profiles is None and (staging / "person_bio_profiles.jsonl").is_file():
        bio_rows = rewrite_rows_uid(_parse_json_or_jsonl_bytes((staging / "person_bio_profiles.jsonl").read_bytes()), uid_remap)
        by_uid_bio: Dict[str, Dict[str, Any]] = {}
        for row in bio_rows:
            if isinstance(row, Mapping) and row.get("person_uid"):
                b_uid = str(row["person_uid"]).strip()
                prev_v = by_uid_bio.get(b_uid)
                by_uid_bio[b_uid] = merge_non_empty_bio_fields(prev_v, row) if prev_v else merge_non_empty_bio_fields({}, row)
        if by_uid_bio:
            bio_profiles = {"profiles": list(by_uid_bio.values())}
            write_json(staging / "person_bio_profiles.json", bio_profiles)
    elif isinstance(bio_profiles, Mapping):
        bio_profiles = _normalize_bio_profiles_doc(bio_profiles)
        write_json(staging / "person_bio_profiles.json", bio_profiles)
    raw_person_overseas = _load_table_rows(staging, ("person_overseas_tenures.json", "person_overseas_tenures.jsonl"), ())
    raw_overseas = _load_table_rows(staging, ("overseas_tenures.json", "overseas_tenures.jsonl"), ())
    overseas_tenures: List[Dict[str, Any]] = [
        r for r in raw_person_overseas if isinstance(r, dict) and str(r.get("tenure_type") or "").strip()
    ]
    for _ot in overseas_tenures:
        _ot_org = str(_ot.get("organization_name") or "").lower()
        if "national team" in _ot_org or "国家队" in _ot_org:
            _ot["tenure_type"] = "NATIONAL_TEAM"
    if overseas_tenures:
        for _ot_fname in ("person_overseas_tenures.jsonl", "overseas_tenures.jsonl"):
            if (staging / _ot_fname).is_file():
                atomic(staging / _ot_fname, jsonl_bytes(overseas_tenures))
    overseas_profile_links_absorbed: List[Dict[str, Any]] = []
    for r in raw_overseas:
        if not isinstance(r, dict):
            continue
        if str(r.get("tenure_type") or "").strip():
            if not raw_person_overseas:
                overseas_tenures.append(r)
        else:
            overseas_profile_links_absorbed.append(r)

    from ..youth_tenure import YouthTenureError, validate_youth_national_tenure

    raw_youth = _load_table_rows(staging, ("youth_national_tenures.json", "youth_national_tenures.jsonl"), ())
    youth_tenures: List[Dict[str, Any]] = []
    youth_placeholders_isolated: List[Dict[str, Any]] = []
    for r in raw_youth:
        if not isinstance(r, dict):
            continue
        try:
            validate_youth_national_tenure(r)
            youth_tenures.append(r)
        except YouthTenureError:
            youth_placeholders_isolated.append(r)
    staff_snapshots = _load_table_rows(staging, ("staff_snapshots.json", "staff_snapshots.jsonl"), ())
    social_profiles_doc = _read_json_if_exists(staging / "social_profiles.json", {})
    social_posts = _load_table_rows(staging, ("social_posts.jsonl", "social_posts.json"), ())
    # REQ-272 E1: Registered PERS-* / PERS-HIST-* youth players enjoy full equality for compliant social profiles/posts
    minor_blocked_posts: List[Dict[str, Any]] = []
    filtered_posts: List[Dict[str, Any]] = [
        row
        for row in social_posts
        if not any(
            applies(op, "social_post", row.get("post_id"), (row.get("organization_id"), row.get("person_uid")))
            for op in [*revocations, *deletions]
        )
    ]
    if filtered_posts != social_posts or uid_remap:
        staged_posts = staging / "social_posts.json"
        staged_posts.unlink(missing_ok=True)
        remapped_posts = rewrite_rows_uid(filtered_posts, uid_remap)
        if remapped_posts or (staging / "social_posts.jsonl").is_file():
            atomic(staging / "social_posts.jsonl", jsonl_bytes(remapped_posts))
        social_posts = remapped_posts
    else:
        social_posts = filtered_posts
        if social_posts and not (staging / "social_posts.jsonl").is_file():
            atomic(staging / "social_posts.jsonl", jsonl_bytes(social_posts))
    from ..content_envelope import normalize_content_envelopes

    raw_envelopes = _load_table_rows(staging, ("content_envelopes.jsonl", "content_envelopes.json"), ())
    content_envelopes_list = normalize_content_envelopes(raw_envelopes)
    if content_envelopes_list or (staging / "content_envelopes.jsonl").is_file():
        atomic(staging / "content_envelopes.jsonl", jsonl_bytes(content_envelopes_list))
    raw_news_articles = _load_table_rows(staging, ("news_articles.jsonl", "news_articles.json"), ())
    if raw_news_articles or (staging / "news_articles.jsonl").is_file():
        atomic(staging / "news_articles.jsonl", jsonl_bytes(raw_news_articles))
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
    _active_target_by_uid: Dict[str, str] = {}
    _last_reg_by_uid: Dict[str, tuple[str, str]] = {}
    _player_uids_evidence: set[str] = set()
    _org_name_map = {
        str(c.get("organization_id") or "").strip(): str(c.get("canonical_name") or c.get("short_name") or "").strip()
        for c in clubs
        if isinstance(c, Mapping) and c.get("organization_id")
    }

    def _record_reg(uid_v: Any, season_v: Any, club_v: Any, oid_v: Any, active_v: bool) -> None:
        suid = str(uid_v or "").strip()
        sseason = str(season_v or "").strip()
        raw_oid_s = str(oid_v or "").strip()
        raw_club_s = str(club_v or "").strip()
        sclub = (
            _org_name_map.get(raw_club_s)
            or (raw_club_s if raw_club_s and not raw_club_s.startswith("ORG-") else "")
            or _org_name_map.get(raw_oid_s)
            or raw_club_s
        )
        if not suid or not sclub:
            return
        if active_v and sseason == target_season:
            _active_target_by_uid[suid] = sclub
        if sseason:
            prev_lr = _last_reg_by_uid.get(suid)
            if prev_lr is None or sseason >= prev_lr[0]:
                _last_reg_by_uid[suid] = (sseason, sclub)

    for _r in roster_ledger:
        if not isinstance(_r, Mapping):
            continue
        _ruid = str(_r.get("person_uid") or "").strip()
        _rstatus = str(_r.get("status") or "ACTIVE").strip().upper()
        _is_act = _rstatus not in ("CANCELLED", "DEPARTED", "REVOKED")
        _record_reg(_ruid, _r.get("season"), _r.get("club") or _r.get("organization_name"), _r.get("organization_id"), _is_act)
        if _ruid and str(_r.get("role") or "PLAYER").strip().upper() == "PLAYER":
            _player_uids_evidence.add(_ruid)
    for _r in master_rows:
        if isinstance(_r, Mapping) and _r.get("identity_track") != "UNDECIDED":
            _ruid = str(_r.get("person_uid") or _r.get("player_uid") or "").strip()
            _record_reg(_ruid, _r.get("season"), _r.get("club_official") or _r.get("organization_name"), _r.get("organization_id"), True)
            if _ruid:
                _player_uids_evidence.add(_ruid)
    for _r in foreign_rows:
        if isinstance(_r, Mapping) and _r.get("identity_track") != "UNDECIDED":
            _ruid = str(_r.get("person_uid") or _r.get("player_uid") or "").strip()
            _record_reg(_ruid, _r.get("season"), _r.get("club") or _r.get("organization_name"), _r.get("organization_id"), True)
            if _ruid:
                _player_uids_evidence.add(_ruid)
    for _r in norm_season:
        if isinstance(_r, Mapping) and _r.get("person_uid"):
            _player_uids_evidence.add(str(_r["person_uid"]).strip())
    for _r in staff_snapshots:
        if isinstance(_r, Mapping) and _r.get("identity_track") != "UNDECIDED":
            _record_reg(_r.get("person_uid"), _r.get("season"), _r.get("club") or _r.get("organization_name"), _r.get("organization_id"), True)

    from ..person_registry import CHRONICLER_ROLES as _CHRONICLER_ROLES

    _bio_by_uid: Dict[str, Mapping[str, Any]] = {}
    if isinstance(bio_profiles, Mapping):
        _raw_bios = bio_profiles.get("profiles")
        if isinstance(_raw_bios, list):
            for _b in _raw_bios:
                if isinstance(_b, Mapping) and _b.get("person_uid"):
                    _bio_by_uid[str(_b["person_uid"]).strip()] = _b
        elif isinstance(_raw_bios, Mapping):
            for _b in _raw_bios.values():
                if isinstance(_b, Mapping) and _b.get("person_uid"):
                    _bio_by_uid[str(_b["person_uid"]).strip()] = _b
        else:
            for _b in bio_profiles.values():
                if isinstance(_b, Mapping) and _b.get("person_uid"):
                    _bio_by_uid[str(_b["person_uid"]).strip()] = _b

    _person_state_by_uid: Dict[str, Dict[str, Any]] = {}
    for _p in persons:
        if not isinstance(_p, dict) or not _p.get("person_uid"):
            continue
        _puid = str(_p["person_uid"]).strip()
        _bio_row = _bio_by_uid.get(_puid) or {}
        _p_roles_set = {
            str(r).strip().upper()
            for r in (
                _p.get("primary_role"),
                _p.get("entity_role"),
                *(_p.get("roles") or ()),
                _bio_row.get("primary_role"),
                _bio_row.get("current_role"),
            )
            if r
        }
        _is_chronicler = bool(_p_roles_set & _CHRONICLER_ROLES)

        if _is_chronicler:
            # Protect CHRONICLER club association without rendering player-only 现效力球队
            _eff_club = _p.get("current_club") or _bio_row.get("current_club")
            if _eff_club:
                _p["current_club"] = _eff_club
        elif _puid in managed_registrations:
            _eff_club = _p.get("current_club")
        else:
            _eff_club = _active_target_by_uid.get(_puid)
            if not _eff_club and _bio_row.get("current_club") and _bio_row.get("current_club_season") == target_season:
                _eff_club = _bio_row.get("current_club")
            _p["current_club"] = _eff_club

        if not _eff_club and not _is_chronicler:
            _orig_club = str(_p.get("current_club") or "").strip()
            _p["current_club"] = None
            _lr = _last_reg_by_uid.get(_puid)
            if _lr is None:
                for _t in _p.get("role_tenures") or ():
                    if isinstance(_t, Mapping):
                        _ts = str(_t.get("season_end") or _t.get("season_start") or "").strip()
                        _tc = str(_t.get("organization_name") or _org_name_map.get(str(_t.get("organization_id") or "").strip()) or "").strip()
                        if _ts and _tc and (_lr is None or _ts >= _lr[0]):
                            _lr = (_ts, _tc)
            _bio_lr_club = str(_bio_row.get("last_registered_club") or "").strip()
            _bio_lr_season = str(_bio_row.get("registered_season") or "").strip()
            if _bio_lr_club and _bio_lr_season and (_lr is None or _bio_lr_season > _lr[0]):
                _lr = (_bio_lr_season, _bio_lr_club)
            if _lr is not None:
                _p["last_registered_season"] = _lr[0]
                _p["last_registered_club"] = _lr[1]
            elif _orig_club and not _p.get("last_registered_club"):
                _p["last_registered_club"] = _orig_club
            if _bio_row.get("last_registered_organization_id") and not _p.get("last_registered_organization_id"):
                _p["last_registered_organization_id"] = _bio_row["last_registered_organization_id"]
        _eff_role = _p.get("primary_role") or ((_p.get("roles") or [None])[0]) or _p.get("entity_role")
        if not _eff_role and _puid in _player_uids_evidence:
            _eff_role = "PLAYER"
        if _eff_role and not _p.get("primary_role"):
            _p["primary_role"] = _eff_role
        if _eff_role and not _p.get("roles"):
            _p["roles"] = [_eff_role]
        _person_state_by_uid[_puid] = _p

    write_json(
        staging / "person_registry.json",
        {
            **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
            "persons": persons,
        },
    )

    _now_m = time.monotonic()
    _stage_timings_ms["identity_and_stats_ms"] = max(0, int(round((_now_m - _t_stage_mark) * 1000)))
    _t_stage_mark = _now_m
    from .pipeline_io import _finalize_pipeline_inputs_and_dispatch
    return _finalize_pipeline_inputs_and_dispatch(locals())


from .pipeline_io import _run_refresh_instance_shards  # noqa: E402,F401
