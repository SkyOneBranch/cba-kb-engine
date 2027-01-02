"""Pipeline bio/unresolved I/O staging, veteran anchoring handoff, and transaction lock runner (REQ-280 ENG-280-E1)."""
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


def _finalize_pipeline_inputs_and_dispatch(ctx: Mapping[str, Any]) -> tuple[dict, list, dict]:
    """Normalize bio clubs, ingest unresolved registrations, anchor 10-year bridges, stage rows, and dispatch site build."""
    from ..common import coerce_int_metric
    from ..phase2_guardrails import withhold_and_flag_implausible_official_numbers

    _base_ctx = dict(ctx)
    source, history, out, staging = _base_ctx["source"], _base_ctx["history"], _base_ctx["out"], _base_ctx["staging"]
    target_season = _base_ctx["target_season"]
    persons, clubs, reg_doc = _base_ctx["persons"], _base_ctx["clubs"], _base_ctx["reg_doc"]
    bio_profiles, withheld_anomalies_all = _base_ctx["bio_profiles"], _base_ctx["withheld_anomalies_all"]
    master_rows, foreign_rows, roster_ledger, staff_snapshots = (
        _base_ctx["master_rows"], _base_ctx["foreign_rows"], _base_ctx["roster_ledger"], _base_ctx["staff_snapshots"],
    )
    norm_season, norm_games, notices = _base_ctx["norm_season"], _base_ctx["norm_games"], _base_ctx["notices"]
    revocations, deletions, unmerge_rows = _base_ctx["revocations"], _base_ctx["deletions"], _base_ctx["unmerge_rows"]
    isolated_uids, blocked_ten_year_targets = _base_ctx["isolated_uids"], _base_ctx["blocked_ten_year_targets"]
    ten_year_lineage_inputs, req260_conflicts = _base_ctx["ten_year_lineage_inputs"], _base_ctx["req260_conflicts"]
    _person_state_by_uid = _base_ctx["_person_state_by_uid"]

    _bio_reported_clubs: Dict[str, Dict[str, Any]] = {}
    if isinstance(bio_profiles, dict):
        _bio_items: list[dict] = []
        if isinstance(bio_profiles.get("profiles"), list):
            _bio_items = [b for b in bio_profiles["profiles"] if isinstance(b, dict)]
        elif isinstance(bio_profiles.get("profiles"), Mapping):
            _bio_items = [b for b in bio_profiles["profiles"].values() if isinstance(b, dict)]
        else:
            _bio_items = [b for b in bio_profiles.values() if isinstance(b, dict)]
        for _b in _bio_items:
            _buid = str(_b.get("person_uid") or "").strip()
            if not _buid:
                continue
            _raw_bio_club = _b.get("api_reported_club") or _b.get("current_club")
            if _raw_bio_club:
                _bio_reported_clubs[_buid] = {
                    "person_uid": _buid,
                    "bio_reported_club": str(_raw_bio_club).strip(),
                    "registered_season": _b.get("registered_season"),
                }
            if _buid in _person_state_by_uid:
                _b["current_club"] = _person_state_by_uid[_buid].get("current_club")
            for _mk, _msuf in (("height_cm", "cm"), ("weight_kg", "kg")):
                if _mk in _b:
                    _coerced_m = coerce_int_metric(_b.get(_mk), suffix=_msuf)
                    if _coerced_m is not None:
                        _b[_mk] = _coerced_m
            if isinstance(_b.get("evidence_refs"), list):
                _dedup_bio_refs: list[Any] = []
                _seen_bio_keys: set[Any] = set()
                for _ref in _b["evidence_refs"]:
                    if isinstance(_ref, Mapping):
                        _bk: Any = (
                            str(_ref.get("source_url") or "").strip(),
                            str(_ref.get("source_kind") or "").strip(),
                            tuple(sorted(str(x) for x in (_ref.get("fields") or ()))),
                        )
                    else:
                        _bk = str(_ref)
                    if _bk not in _seen_bio_keys:
                        _seen_bio_keys.add(_bk)
                        _dedup_bio_refs.append(_ref)
                _b["evidence_refs"] = _dedup_bio_refs
        if isinstance(bio_profiles.get("profiles"), list):
            clean_bio_list, _, _, _bio_anomalies = withhold_and_flag_implausible_official_numbers(
                bio_profiles["profiles"], (), ()
            )
            bio_profiles["profiles"] = clean_bio_list
            withheld_anomalies_all.extend(_bio_anomalies)
        write_json(staging / "person_bio_profiles.json", bio_profiles)
    atomic(staging / "withheld_anomalies.jsonl", jsonl_bytes(withheld_anomalies_all))
    # REQ-261 A5: Ingest sibling unresolved_registrations.jsonl (UNDECIDED plain-text track, 0 guessed PERS-*)
    from ..club_registry import ClubRegistry
    from ..canonical_projection import (
        clean_foreign_english_name,
        deduplicate_cross_source_domestic_rows,
        deduplicate_cross_source_foreign_rows,
        normalize_coach_role_code,
        normalize_registration_status_zh,
    )
    from ..refresh_inputs import verified_evidence as _verified_evidence
    _club_reg_a5 = ClubRegistry(clubs)
    _orgs_by_id_a5 = {
        str(c.get("organization_id") or "").strip(): c
        for c in clubs
        if isinstance(c, Mapping) and c.get("organization_id")
    }
    _unresolved_file_items: List[tuple[Any, Dict[str, Any]]] = []
    for _src_item in [*history, source]:
        if "unresolved_registrations.jsonl" in _src_item.files:
            for _parsed_u in json_objects(
                _src_item.files["unresolved_registrations.jsonl"], "UNRESOLVED_REGISTRATION_INPUT_INVALID"
            ):
                _unresolved_file_items.append((_src_item, _parsed_u))
    _unresolved_lineage_by_rk: Dict[str, Dict[str, Any]] = {}
    for _u_idx, (_u_src_item, _u_row) in enumerate(_unresolved_file_items):
        if not isinstance(_u_row, Mapping):
            continue
        _u_name = str(_u_row.get("canonical_name") or _u_row.get("player") or _u_row.get("person_name") or "").strip()
        _u_season = str(_u_row.get("season") or "").strip()
        if not (_u_name and _u_season):
            continue
        _raw_oid = str(_u_row.get("organization_id") or "").strip()
        _u_oid = _raw_oid if _raw_oid in _orgs_by_id_a5 else ""
        if not _u_oid:
            _res_club = _club_reg_a5.resolve_strict(
                _raw_oid or _u_row.get("club_official") or _u_row.get("club"), season=_u_season
            )
            if _res_club.is_resolved and _res_club.organization_id in _orgs_by_id_a5:
                _u_oid = _res_club.organization_id
        _u_sha = str(
            _u_row.get("raw_sha256")
            or _u_row.get("identity_evidence_sha256")
            or hashlib.sha256(json.dumps(_u_row, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        ).strip().lower()
        if len(_u_sha) != 64:
            _u_sha = hashlib.sha256(json.dumps(_u_row, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        _u_rk = f"unresolved_reg:{_u_oid or 'UNKNOWN'}:{_u_season}:{_u_idx}:{_u_name}"
        # Strict public export, evidence, revocation & deletion guard (mirrors formal registration_roster)
        _u_evidenced = _verified_evidence(_u_src_item, _u_row.get("raw_sha256"))
        _u_rights = _u_row.get("rights")
        _u_vis = _u_row.get("visibility")
        _u_rights_ok = (
            (isinstance(_u_rights, Mapping) and _u_rights.get("public_export_allowed") is True and str(_u_vis or "").strip() == "public_safe")
            or ("rights" not in _u_row and "visibility" not in _u_row)
        )
        _u_revoked_or_deleted = any(
            applies(op, "registration", _u_row.get("record_id") or _u_rk, (_u_oid, _u_row.get("person_uid")))
            for op in [*revocations, *deletions]
        )
        _u_public_allowed = bool(
            _u_oid
            and _u_evidenced
            and _u_src_item.manifest_sha is not None
            and _u_rights_ok
            and not _u_revoked_or_deleted
        )
        if not _u_public_allowed:
            ten_year_lineage_inputs.append(
                {
                    "input_id": _u_rk,
                    "domain": "unresolved_registrations",
                    "disposition": "RESTRICTED",
                    "output_ids": [],
                    "source_sha256": _u_sha,
                }
            )
            continue
        _u_org_name = str(_orgs_by_id_a5[_u_oid].get("canonical_name") or _orgs_by_id_a5[_u_oid].get("short_name") or "")
        _u_reg_type = str(_u_row.get("registration_type") or "").strip().upper()
        _u_raw_role = str(_u_row.get("role") or "").strip()
        _u_role_code = normalize_coach_role_code(_u_raw_role) if _u_raw_role else "PLAYER"
        _u_st_raw = str(_u_row.get("registration_status_raw") or _u_row.get("registration_status") or "注册完成").strip()
        _u_st_code, _u_st_zh = normalize_registration_status_zh(_u_row.get("status"), _u_st_raw)
        _u_raw_prio = _u_row.get("source_priority")
        try:
            _u_prio = int(_u_raw_prio) if _u_raw_prio is not None else 100
        except (TypeError, ValueError):
            _u_prio = 100
        if _u_reg_type in {"COACH", "STAFF"} or (_u_raw_role and _u_role_code != "PLAYER"):
            staff_snapshots.append(
                {
                    "record_key": _u_rk,
                    "organization_id": _u_oid,
                    "organization_name": _u_org_name,
                    "season": _u_season,
                    "person_uid": None,
                    "person_name": _u_name,
                    "role": _u_role_code if _u_role_code != "PLAYER" else "STAFF",
                    "identity_track": "UNDECIDED",
                    "published_at": _u_row.get("published_at"),
                    "source_url": _u_row.get("source_url"),
                    "source_priority": _u_prio,
                    "_source_sha256": _u_sha,
                }
            )
            ten_year_lineage_inputs.append(
                {
                    "input_id": _u_rk,
                    "domain": "unresolved_registrations",
                    "disposition": "PROJECTED_ACTIVE",
                    "output_ids": [f"club:{_u_oid}"],
                    "source_sha256": _u_sha,
                }
            )
        elif _u_reg_type == "FOREIGN":
            _u_en_clean = clean_foreign_english_name(
                _u_row.get("player_en") or _u_row.get("player_name_en"),
                zh_name=_u_name,
            )
            foreign_rows.append(
                {
                    "record_key": _u_rk,
                    "organization_id": _u_oid,
                    "club_official": _u_org_name,
                    "organization_name": _u_org_name,
                    "season": _u_season,
                    "player_uid": None,
                    "person_uid": None,
                    "player_zh": _u_name,
                    "player_en": _u_en_clean,
                    "registration_type": "FOREIGN",
                    "status_code": _u_st_code,
                    "registration_status": _u_st_code,
                    "registration_status_raw": _u_st_raw,
                    "display_status": _u_st_zh,
                    "identity_track": "UNDECIDED",
                    "published_at": _u_row.get("published_at"),
                    "source_url": _u_row.get("source_url"),
                    "source_priority": _u_prio,
                    "field_states": _u_row.get("field_states") if isinstance(_u_row.get("field_states"), Mapping) else {},
                    "_source_sha256": _u_sha,
                }
            )
            _unresolved_lineage_by_rk[_u_rk] = {
                "input_id": _u_rk,
                "domain": "unresolved_registrations",
                "disposition": "PROJECTED_ACTIVE",
                "output_ids": [f"club:{_u_oid}"],
                "source_sha256": _u_sha,
            }
        else:
            master_rows.append(
                {
                    "record_key": _u_rk,
                    "organization_id": _u_oid,
                    "club_official": _u_org_name,
                    "organization_name": _u_org_name,
                    "season": _u_season,
                    "person_uid": None,
                    "player_uid": None,
                    "player": _u_name,
                    "player_name": _u_name,
                    "registration_type": "DOMESTIC",
                    "contract_category": str(_u_row.get("contract_category") or "").strip() or None,
                    "contract_expires_on": _u_row.get("contract_expires_on"),
                    "contract_term_raw": str(_u_row.get("contract_term_raw") or "").strip() or None,
                    "former_club_raw": str(_u_row.get("former_club_raw") or "").strip() or None,
                    "registration_stage": str(_u_row.get("registration_stage") or "").strip(),
                    "registration_method": str(_u_row.get("registration_method") or "").strip(),
                    "status_code": _u_st_code,
                    "registration_status": _u_st_code,
                    "registration_status_raw": _u_st_raw,
                    "display_status": _u_st_zh,
                    "identity_track": "UNDECIDED",
                    "published_at": _u_row.get("published_at"),
                    "source_url": _u_row.get("source_url"),
                    "source_priority": _u_prio,
                    "field_states": _u_row.get("field_states") if isinstance(_u_row.get("field_states"), Mapping) else {},
                    "_source_sha256": _u_sha,
                }
            )
            _unresolved_lineage_by_rk[_u_rk] = {
                "input_id": _u_rk,
                "domain": "unresolved_registrations",
                "disposition": "PROJECTED_ACTIVE",
                "output_ids": [f"club:{_u_oid}"],
                "source_sha256": _u_sha,
            }

    _apply_staff_projection(staging, clubs, staff_snapshots, extra_inputs=[*history, source])
    # REQ-265 M1-2: Enforce FK organization_id normalization on master_rows & foreign_rows before dedup
    for _row_list in (master_rows, foreign_rows):
        for _r in _row_list:
            if not isinstance(_r, dict):
                continue
            _cur_oid = str(_r.get("organization_id") or "").strip().upper()
            if not _cur_oid.startswith("ORG-CBA-"):
                _r_season = str(_r.get("season") or "").strip() or None
                for _ck in ("organization_id", "club_official", "organization_name", "club"):
                    _cval = str(_r.get(_ck) or "").strip()
                    if not _cval:
                        continue
                    _cres = _club_reg_a5.resolve_strict(_cval, season=_r_season)
                    if _cres.is_resolved and _cres.organization_id:
                        _r["organization_id"] = _cres.organization_id
                        break
    for _fr in foreign_rows:
        if isinstance(_fr, dict):
            _f_zh = str(_fr.get("player_zh") or _fr.get("canonical_name") or _fr.get("player_name") or "").strip()
            for _enk in ("player_en", "player_name_en"):
                if _enk in _fr:
                    _fr[_enk] = clean_foreign_english_name(_fr.get(_enk), zh_name=_f_zh)

    # REQ-260-2 / REQ-261: Cross-source same-season domestic & foreign deduplication + ABSORBED_SAME_EVENT accounting
    _dedup_fallback_sha = str(source.manifest_sha or hashlib.sha256(b"cross-source-dedup").hexdigest())
    _absorbed_rks: set[str] = set()
    if master_rows:
        master_rows, _abs_dom_inputs, _cross_dom_conflicts = deduplicate_cross_source_domestic_rows(
            master_rows, fallback_sha256=_dedup_fallback_sha
        )
        ten_year_lineage_inputs.extend(_abs_dom_inputs)
        for _ai in _abs_dom_inputs:
            _iid = str(_ai.get("input_id") or "")
            for _rk_u in _unresolved_lineage_by_rk:
                if _rk_u in _iid:
                    _absorbed_rks.add(_rk_u)
        req260_conflicts.extend(_cross_dom_conflicts)
    if foreign_rows:
        foreign_rows, _abs_for_inputs = deduplicate_cross_source_foreign_rows(
            foreign_rows, fallback_sha256=_dedup_fallback_sha
        )
        ten_year_lineage_inputs.extend(_abs_for_inputs)
        for _ai in _abs_for_inputs:
            _iid = str(_ai.get("input_id") or "")
            for _rk_u in _unresolved_lineage_by_rk:
                if _rk_u in _iid:
                    _absorbed_rks.add(_rk_u)
    for _rk_u, _lin_entry in _unresolved_lineage_by_rk.items():
        if _rk_u not in _absorbed_rks:
            ten_year_lineage_inputs.append(_lin_entry)

    # REQ-263 Module A2: 3-tier deterministic 10-year registration anchoring & role_tenures backfill
    from .veteran_bridges import (
        backfill_coach_seats_after_anchoring,
        refresh_historical_person_last_registered,
        wire_ten_year_veteran_bridges,
    )

    verified_ten_year_revocations: List[Dict[str, Any]] = []
    _coach_backfill_state: Dict[str, Any] = {}
    _identity_resolution_metrics: Dict[str, Any] = {}
    wire_ten_year_veteran_bridges(
        staging=staging,
        source=source,
        history=history,
        master_rows=master_rows,
        persons=persons,
        staff_snapshots=staff_snapshots,
        reg_doc=reg_doc,
        unmerge_rows=unmerge_rows,
        blocked_ten_year_targets=blocked_ten_year_targets,
        organizations=clubs,
        person_state_by_uid=_person_state_by_uid,
        verified_ten_year_revocations=verified_ten_year_revocations,
        defer_coach_backfill=True,
        coach_backfill_state=_coach_backfill_state,
        resolution_metrics_out=_identity_resolution_metrics,
    )
    if master_rows:
        _newly_anchored_cnt = _anchor_ten_year_registrations(
            master_rows,
            persons=persons,
            roster_ledger=roster_ledger,
            season_stats=norm_season,
            game_logs=norm_games,
            organizations=clubs,
        )
        if blocked_ten_year_targets:
            for _bm in master_rows:
                if isinstance(_bm, dict) and str(_bm.get("record_key") or "").strip() in blocked_ten_year_targets:
                    _bm["person_uid"] = None
                    _bm["player_uid"] = None
                    _bm["identity_track"] = "UNDECIDED"
                    _bm.pop("anchoring_tier", None)
        backfill_coach_seats_after_anchoring(
            staging=staging,
            master_rows=master_rows,
            persons=persons,
            staff_snapshots=staff_snapshots,
            reg_doc=reg_doc,
            coach_backfill_state=_coach_backfill_state,
            organizations=clubs,
            target_season=target_season,
            person_state_by_uid=_person_state_by_uid,
        )
        _hist_last_reg_updated = refresh_historical_person_last_registered(
            persons,
            master_rows=master_rows,
            organizations=clubs,
        )
        if _newly_anchored_cnt > 0 or _hist_last_reg_updated:
            write_json(
                staging / "person_registry.json",
                {
                    **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
                    "persons": persons,
                },
            )

    # Persist updated master_rows (containing full atomic contract fields) into staging for MCP shards
    if master_rows:
        _unmerged_pers_uids = {
            str(u.get("person_uid") or "").strip()
            for u in (unmerge_rows or ())
            if isinstance(u, Mapping) and u.get("person_uid")
        } | set(isolated_uids or ())
        _persisted_master = []
        for _mrow in master_rows:
            if isinstance(_mrow, dict):
                _surl = str(_mrow.get("source_url") or "").strip()
                if _surl.lower().startswith("<redacted-") and _surl.endswith(">"):
                    _mrow["source_url"] = ""
                _muid = str(_mrow.get("person_uid") or _mrow.get("player_uid") or "").strip()
                if _muid and _muid in _unmerged_pers_uids and str(_mrow.get("season") or "").strip() == target_season:
                    continue
                _persisted_master.append(_mrow)
        master_rows = _persisted_master
        atomic(staging / "master_rows.jsonl", jsonl_bytes(master_rows))
    if foreign_rows:
        from ..mcp_domains.dataset_optional_domains import bridge_active_foreign_rows_to_persons

        foreign_rows = bridge_active_foreign_rows_to_persons(
            foreign_rows,
            persons=persons,
            organizations=clubs,
            roster_ledger=roster_ledger,
            season_stats=norm_season,
            game_logs=norm_games,
        )
        _for_bridged_updated = False
        for _fr_b in foreign_rows:
            if isinstance(_fr_b, Mapping) and _fr_b.get("identity_track") == "CONFIRMED" and str(_fr_b.get("season") or "").strip() == target_season:
                _fu = str(_fr_b.get("person_uid") or "").strip()
                _fc = str(_fr_b.get("club_official") or _fr_b.get("organization_name") or "").strip()
                if _fu and _fc and _fu in _person_state_by_uid and not _person_state_by_uid[_fu].get("current_club"):
                    _person_state_by_uid[_fu]["current_club"] = _fc
                    _for_bridged_updated = True
        if _for_bridged_updated:
            write_json(
                staging / "person_registry.json",
                {
                    **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
                    "persons": persons,
                },
            )
        for _frow in foreign_rows:
            if isinstance(_frow, dict):
                _surl = str(_frow.get("source_url") or "").strip()
                if _surl.lower().startswith("<redacted-") and _surl.endswith(">"):
                    _frow["source_url"] = ""
        atomic(staging / "foreign_rows.jsonl", jsonl_bytes(foreign_rows))

    cards_dir = out / "cards"
    public_site_root = out / "public_site"
    broken_links_total = 0
    club_ids: List[str] = []

    all_org_tokens: set[str] = set()
    club_tokens_by_oid: Dict[str, set[str]] = {}
    for org in clubs:
        oid = str(org.get("organization_id") or "").strip()
        if not oid:
            continue
        toks = {
            str(x).strip().casefold()
            for x in (oid, org.get("canonical_name"), org.get("short_name"), *(org.get("aliases") or ()))
            if x and str(x).strip()
        }
        club_tokens_by_oid[oid] = toks
        all_org_tokens.update(toks)

    end_year = int(target_season.split("-")[0])
    previous_season = f"{end_year - 1}-{end_year}"
    active_seasons = {target_season, previous_season}
    historic_uids_by_org = defaultdict(set)
    for row in roster_ledger:
        if row.get("season") == previous_season and row.get("person_uid"):
            historic_uids_by_org[row.get("organization_id")].add(row["person_uid"])
    for person in persons:
        if not isinstance(person, Mapping):
            continue
        puid = str(person.get("person_uid") or "").strip()
        if not puid:
            continue
        for t in person.get("role_tenures") or ():
            if not isinstance(t, Mapping):
                continue
            t_oid = str(t.get("organization_id") or "").strip()
            if not t_oid:
                continue
            t_start = str(t.get("season_start") or t.get("season") or "").strip()
            t_end = str(t.get("season_end") or t.get("season") or t_start).strip()
            if t_start and t_end and t_start <= previous_season <= t_end:
                historic_uids_by_org[t_oid].add(puid)
    retired = {
        person.get("person_uid") for person in persons if isinstance(person, Mapping)
        and not str(person.get("current_club") or "").strip()
        and (tenures := [row for row in person.get("role_tenures") or [] if isinstance(row, Mapping)])
        and all((row.get("season_end") or "") < previous_season and row.get("season_end") for row in tenures)
    }
    retired.difference_update(row.get("person_uid") for row in roster_ledger if row.get("season") in active_seasons)
    notices_by_person, notices_by_org = defaultdict(list), defaultdict(list)
    for notice in notices:
        for uid in notice["person_uids"]:
            notices_by_person[uid].append(notice)
        for oid in notice["organization_ids"]:
            notices_by_org[oid].append(notice)
    shared_notices = _base_ctx.get("shared_notices", notices)
    shared_notices_by_org = defaultdict(list)
    for s_notice in shared_notices:
        for oid in s_notice["organization_ids"]:
            shared_notices_by_org[oid].append(s_notice)


    import time as _time_pio

    _stage_timings_ms = dict(_base_ctx.get("_stage_timings_ms") or {})
    _t_prev_mark = float(_base_ctx.get("_t_stage_mark") or _time_pio.monotonic())
    _now_pio = _time_pio.monotonic()
    _stage_timings_ms["anchoring_and_foreign_bridge_ms"] = max(0, int(round((_now_pio - _t_prev_mark) * 1000)))
    _t_stage_mark = _now_pio
    _merged = dict(_base_ctx)
    _merged.update({k: v for k, v in locals().items() if k not in ("ctx", "_base_ctx", "_merged")})
    return _build_site_shards_and_receipt(_merged)


def _run_refresh_instance_shards(
    instance_dir: Path | str,
    output_dir: Path | str,
    *,
    history_dirs: Sequence[Path | str] = (),
    previous_output_dir: Optional[Path | str] = None,
    reject_synthetic_stubs: bool = True,
    build_single_bundle: bool = True,
    reference_year: int = 2026,
    local_archive_viewer: bool = True,
    counter_baselines: Optional[Mapping[str, int]] = None,
    enforce_production_floors: bool = False,
    profile_config: Optional[Path | str | Mapping[str, Any]] = None,
    attestation_key_file: Optional[Path | str] = None,
    skip_if_unchanged_batch: Optional[bool] = None,
    force_rebuild: bool = False,
    history_snapshot_dir: Optional[Path | str] = None,
    cbanet_snapshot_dir: Optional[Path | str] = None,
    fiba_snapshot_dir: Optional[Path | str] = None,
    tactical_snapshot_dir: Optional[Path | str] = None,
    _build_output_fn: Any = None,
) -> Dict[str, Any]:
    """Build, audit, and read back a complete local publication."""
    validate_profile_config(profile_config)
    if not Path(instance_dir).is_dir():
        raise ValueError("INSTANCE_DIR_NOT_FOUND")
    if skip_if_unchanged_batch is not False and not force_rebuild and previous_output_dir is not None:
        from .. import __version__ as _cur_eng_sc
        from .same_batch_short_circuit import check_unchanged_batch_short_circuit

        _sc_out = Path(output_dir)
        if _sc_out.is_symlink() or (_sc_out.exists() and not _sc_out.is_dir()):
            raise ValueError("INVALID_REFRESH_OUTPUT")
        _sc_receipt = check_unchanged_batch_short_circuit(
            instance_dir,
            previous_output_dir,
            current_engine_version=_cur_eng_sc,
            history_dirs=history_dirs,
            history_snapshot_dir=history_snapshot_dir,
            cbanet_snapshot_dir=cbanet_snapshot_dir,
            fiba_snapshot_dir=fiba_snapshot_dir,
            tactical_snapshot_dir=tactical_snapshot_dir,
            reference_year=reference_year,
            local_archive_viewer=local_archive_viewer,
            reject_synthetic_stubs=reject_synthetic_stubs,
            build_single_bundle=build_single_bundle,
            enforce_production_floors=enforce_production_floors,
            counter_baselines=counter_baselines,
            force_rebuild=force_rebuild,
            require_canonical_batch_id=(skip_if_unchanged_batch is None and not reject_synthetic_stubs),
        )
        if _sc_receipt is not None:
            return _sc_receipt
    out, paths = _refresh_candidate_inputs(instance_dir, output_dir, history_dirs)
    out.parent.mkdir(parents=True, exist_ok=True)
    lock_path = out.with_name(f".{out.name}.refresh-lock")
    descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(descriptor, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        transaction = RefreshPublication(out)
        blocked_scope = transaction.restricted.is_dir() and not out.is_dir()
        try:
            source = read_input(paths[0])
            source_observed_horizon = _resolve_authoritative_observed_until(source, (), out, {})
            revocations = persist_operations(
                refresh_rights_path(out), source, "public_rights_revocations.jsonl",
                observed_until=source_observed_horizon,
            )
            operation_ids = sorted(row["operation_id"] for row in revocations)
            if operation_ids and out.is_dir() and operation_ids != read_json(out / "refresh_applied_revocations.json", []):
                transaction.block_public()
                blocked_scope = True
            history = [read_input(root) for root in paths[1:]]
            deletions = persist_operations(
                out.with_name(f".{out.name}.refresh-deletions"), source, "source_deletions.jsonl",
                observed_until=source_observed_horizon,
            )
            previous = transaction.previous()
            ledger_previous = _resolve_ledger_previous_dir(out, previous, previous_output_dir)
            with TemporaryDirectory(prefix=f".{out.name}.candidate-", dir=out.parent) as scratch:
                candidate = Path(scratch)
                files = assemble_business_files(source, [item.files for item in history], [_old_business(previous)])
                key = refresh_attestation_key(out, create=True, key_file=attestation_key_file)
                from .pipeline import _build_refresh_output as _default_build_fn
                from .same_batch_short_circuit import (
                    compute_history_dirs_fingerprint,
                    compute_source_snapshot_fingerprint,
                )

                _src_fp_meta = compute_source_snapshot_fingerprint(instance_dir) or {}
                _hist_fp = compute_history_dirs_fingerprint(history_dirs)
                build_fn = _build_output_fn or _default_build_fn
                _build_kw: Dict[str, Any] = {
                    "previous": previous,
                    "ledger_previous": ledger_previous,
                    "history": history,
                    "public_rights_generation": local_public_rights_generation(out),
                    "revocations": revocations,
                    "deletions": deletions,
                    "reject_synthetic_stubs": reject_synthetic_stubs,
                    "build_single_bundle": build_single_bundle,
                    "reference_year": reference_year,
                    "attestation_key": key,
                    "local_archive_viewer": local_archive_viewer,
                    "counter_baselines": counter_baselines,
                    "enforce_production_floors": enforce_production_floors,
                }
                if force_rebuild:
                    _build_kw["force_rebuild"] = True
                if history_snapshot_dir is not None:
                    _build_kw["history_snapshot_dir"] = history_snapshot_dir
                if cbanet_snapshot_dir is not None:
                    _build_kw["cbanet_snapshot_dir"] = cbanet_snapshot_dir
                if fiba_snapshot_dir is not None:
                    _build_kw["fiba_snapshot_dir"] = fiba_snapshot_dir
                if tactical_snapshot_dir is not None:
                    _build_kw["tactical_snapshot_dir"] = tactical_snapshot_dir
                build_out = build_fn(source, files, candidate, **_build_kw)
                if isinstance(build_out, Mapping):
                    return dict(build_out)
                result, rows, tier_checks = build_out
                if operation_ids:
                    write_json(candidate / "refresh_applied_revocations.json", operation_ids)
                for item in [source, *history]:
                    item.assert_unchanged()
                if isinstance(result, dict):
                    result.setdefault("batch_id", _src_fp_meta.get("batch_id") or source.batch_id)
                    if _src_fp_meta.get("source_snapshot_fingerprint"):
                        result["source_snapshot_fingerprint"] = _src_fp_meta["source_snapshot_fingerprint"]
                    result["history_dirs_fingerprint"] = _hist_fp
                    _cand_man = candidate / "shards" / "shard_manifest.json"
                    if _cand_man.is_file():
                        result.setdefault(
                            "generation_id",
                            f"gen-{hashlib.sha256(_cand_man.read_bytes()).hexdigest()[:12]}",
                        )
                receipt = receipt_fields(transaction, source, history, candidate, result, rows, tier_checks)
                publish_fn = getattr(sys.modules.get("cba_kb.instance_refresh"), "publish_directory", publish_directory)
                published_receipt = transaction.publish(candidate, receipt, publish_fn, attestation_key=key)
                if previous_output_dir is not None and ledger_previous is not None:
                    try:
                        parent_res = out.parent.resolve()
                        lp_res = ledger_previous.resolve()
                        if lp_res.parent == parent_res and lp_res.name != out.name:
                            pin_path = out.parent / ".gc_pinned_predecessors.json"
                            if not pin_path.is_symlink():
                                edges: Dict[str, str] = {}
                                if pin_path.is_file():
                                    try:
                                        loaded_pins = json.loads(pin_path.read_text(encoding="utf-8"))
                                        if isinstance(loaded_pins, Mapping) and isinstance(loaded_pins.get("edges"), Mapping):
                                            for ck, pv in loaded_pins["edges"].items():
                                                if isinstance(ck, str) and isinstance(pv, str) and (out.parent / ck).is_dir():
                                                    edges[ck] = pv
                                    except (OSError, ValueError):
                                        edges = {}
                                edges[out.name] = lp_res.name
                                pin_doc = {
                                    "edges": edges,
                                    "latest_child": out.name,
                                    "latest_predecessor": lp_res.name,
                                }
                                atomic(pin_path, json.dumps(pin_doc, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")
                    except OSError:
                        pass
                return published_receipt
        except Exception as exc:
            if blocked_scope and not out.exists():
                raise ValueError("PUBLIC_SCOPE_BLOCKED") from None
            if isinstance(exc, json.JSONDecodeError):
                raise ValueError("REFRESH_JSON_INVALID") from None
            raise
