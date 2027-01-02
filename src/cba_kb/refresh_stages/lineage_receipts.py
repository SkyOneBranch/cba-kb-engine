"""Lineage accounting ledger, sharded bundle finalization, invariants, and refresh receipt (REQ-280 ENG-280-E1)."""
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



def _finalize_lineage_shards_and_receipt(ctx: Mapping[str, Any]) -> Any:
    """Assemble lineage accounting ledger, evidence corpus, changes ledger, shards, SQLite, audits, and receipt."""
    _u = dict(ctx)
    source, out, previous, ledger_previous = _u["source"], _u["out"], _u["previous"], _u["ledger_previous"]
    target_season, reference_year, observed_until = _u["target_season"], _u["reference_year"], _u["observed_until"]
    staging, cards_dir, public_site_root = _u["staging"], _u["cards_dir"], _u["public_site_root"]
    reject_synthetic_stubs, build_single_bundle, local_archive_viewer = (
        _u["reject_synthetic_stubs"], _u["build_single_bundle"], _u["local_archive_viewer"],
    )
    counter_baselines, enforce_production_floors = _u["counter_baselines"], _u["enforce_production_floors"]
    persons, organizations, clubs, club_ids = _u["persons"], _u["organizations"], _u["clubs"], _u["club_ids"]
    master_rows, foreign_rows = _u["master_rows"], _u["foreign_rows"]
    overseas_tenures, social_posts, shard_stories, story_count = (
        _u["overseas_tenures"], _u["social_posts"], _u["shard_stories"], _u["story_count"],
    )
    match_results_list, withheld_anomalies_all = _u["match_results_list"], _u["withheld_anomalies_all"]
    seed_uids = _u["seed_uids"]
    _person_state_by_uid, _bio_reported_clubs = _u["_person_state_by_uid"], _u["_bio_reported_clubs"]
    pre_revocation_person_orgs, undecided_by_org, blocked_ten_year_targets = (
        _u["pre_revocation_person_orgs"], _u["undecided_by_org"], _u["blocked_ten_year_targets"],
    )
    verified_ten_year_revocations = _u.get("verified_ten_year_revocations") or ()
    req260_canonical_facts, req260_reg_dispositions, ten_year_lineage_inputs = (
        _u["req260_canonical_facts"], _u["req260_reg_dispositions"], _u["ten_year_lineage_inputs"],
    )
    registration_transitions, stats_dispositions, minor_blocked_posts = (
        _u["registration_transitions"], _u["stats_dispositions"], _u["minor_blocked_posts"],
    )
    overseas_profile_links_absorbed, youth_placeholders_isolated = (
        _u["overseas_profile_links_absorbed"], _u["youth_placeholders_isolated"],
    )
    source_manifest, collector_manifest, checkpoint, files, copied_files = (
        _u["source_manifest"], _u["collector_manifest"], _u["checkpoint"], _u["files"], _u["copied_files"],
    )
    history, revocations, unmerge_rows, deletions = (
        _u["history"], _u["revocations"], _u["unmerge_rows"], _u["deletions"],
    )
    quarantine, source_quarantine, contract_admission = (
        _u["quarantine"], _u["source_quarantine"], _u["contract_admission"],
    )
    admission_digest, control_digest, business_digest, operational_freshness_digest = (
        _u["admission_digest"], _u["control_digest"], _u["business_digest"], _u["operational_freshness_digest"],
    )
    public_rights_generation, attestation_key, broken_links_total = (
        _u["public_rights_generation"], _u["attestation_key"], _u["broken_links_total"],
    )
    norm_season, norm_games = _u["norm_season"], _u["norm_games"]
    generation_id = _u["generation_id"]
    projected_clubs, projected_persons, projection_view = (
        _u["projected_clubs"], _u["projected_persons"], _u["projection_view"],
    )
    public_stats, dispositions, unresolved_person_queries = (
        _u["public_stats"], _u["dispositions"], _u["unresolved_person_queries"],
    )
    _club_honors_doc, _club_season_standings = _u["_club_honors_doc"], _u["_club_season_standings"]
    _cur_dirty_hashes, _dirty_cache_reused_persons = _u["_cur_dirty_hashes"], _u["_dirty_cache_reused_persons"]
    _rce_rows, _inj_rows, _has_cross_gl_backfill, _id_res_metrics = (
        _u["_rce_rows"], _u.get("_inj_rows") or (), _u["_has_cross_gl_backfill"], _u["_id_res_metrics"],
    )
    del _u
    from .dirty_cache import finalize_runtime_sqlite_and_manifest, save_dirty_hashes

    # Bidirectional 100% Lineage Accounting Ledger (real input hashes, fail-closed on orphans/unaccounted)
    lineage_inputs: List[Dict[str, Any]] = list(ten_year_lineage_inputs)
    lineage_outputs: List[Dict[str, Any]] = []
    default_sha = (
        str(source_manifest).lower()
        if isinstance(source_manifest, str) and len(source_manifest) == 64
        else hashlib.sha256(generation_id.encode("utf-8")).hexdigest()
    )

    # Register real organization & person registry source inputs with exact record SHA-256
    org_input_sha: Dict[str, str] = {}
    for c in organizations:
        if isinstance(c, Mapping) and c.get("organization_id"):
            oid_c = str(c["organization_id"])
            c_sha = hashlib.sha256(json.dumps(c, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            org_input_sha[oid_c] = c_sha
            lineage_inputs.append({
                "input_id": f"organization:{oid_c}",
                "domain": "organization_profiles",
                "disposition": "PROJECTED_ACTIVE",
                "output_ids": [f"club:{oid_c}"],
                "source_sha256": c_sha,
            })

    person_input_sha: Dict[str, str] = {}
    for p in persons:
        if isinstance(p, Mapping) and p.get("person_uid"):
            uid_p = str(p["person_uid"])
            p_sha = hashlib.sha256(json.dumps(p, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            person_input_sha[uid_p] = p_sha
            lineage_inputs.append({
                "input_id": f"person:{uid_p}",
                "domain": "person_registry",
                "disposition": "PROJECTED_ACTIVE",
                "output_ids": [f"person:{uid_p}"],
                "source_sha256": p_sha,
            })

    seen_reg_input_ids: set[str] = {str(e.get("input_id") or "") for e in lineage_inputs}
    valid_person_uids = {p["person_uid"] for p in projected_persons}
    valid_club_oids = {c["organization_id"] for c in projected_clubs}
    for idx_f, fact in enumerate(req260_canonical_facts):
        ev_refs = [r for r in (fact.get("evidence_refs") or ()) if isinstance(r, str) and len(r) == 64]
        src_sha = ev_refs[0].lower() if ev_refs else default_sha
        fid = str(fact.get("fact_id") or f"FACT-{idx_f}")
        if fid in seen_reg_input_ids:
            fid = f"{fid}#{idx_f}"
        seen_reg_input_ids.add(fid)
        uid_f = str(fact.get("person_uid") or "")
        oid_f = str(fact.get("organization_id") or "")
        is_pub = fact.get("public_export_allowed") is True and fact.get("visibility") == "public_safe"
        out_targets = [
            *(["person:" + uid_f] if uid_f in valid_person_uids else []),
            *(["club:" + oid_f] if oid_f in valid_club_oids else []),
        ]
        lineage_inputs.append({
            "input_id": fid,
            "domain": "registration_roster",
            "disposition": "PROJECTED_ACTIVE" if (is_pub and out_targets) else "RESTRICTED",
            "output_ids": out_targets if is_pub else [],
            "source_sha256": src_sha,
        })
    for idx_d, (rid, disp, r_sha) in enumerate(req260_reg_dispositions):
        valid_r_sha = str(r_sha).lower() if isinstance(r_sha, str) and len(r_sha) == 64 else default_sha
        disp_id = str(rid)
        if disp_id in seen_reg_input_ids:
            disp_id = f"{disp_id}#disp-{idx_d}"
        seen_reg_input_ids.add(disp_id)
        lineage_inputs.append({
            "input_id": disp_id,
            "domain": "registration_roster",
            "disposition": str(disp),
            "output_ids": [],
            "source_sha256": valid_r_sha,
        })

    # story_candidates.jsonl -> CANDIDATE_HELD (never publicly promoted)
    story_cand_by_id: Dict[str, Dict[str, Any]] = {}
    story_cand_anon: List[Dict[str, Any]] = []
    for item in [*history, source]:
        item_files = item.expanded_files() if hasattr(item, "expanded_files") else item.files
        if "story_candidates.jsonl" in item_files:
            for sc in json_objects(item_files["story_candidates.jsonl"], "STORY_CANDIDATES_INVALID"):
                cid = str(sc.get("candidate_id") or "").strip()
                if cid:
                    story_cand_by_id[cid] = sc
                else:
                    story_cand_anon.append(sc)
    for idx_sc, sc in enumerate([*story_cand_by_id.values(), *story_cand_anon]):
        sc_id = str(sc.get("candidate_id") or "").strip() or f"CAND-{idx_sc}"
        if sc_id in seen_reg_input_ids:
            continue
        seen_reg_input_ids.add(sc_id)
        lineage_inputs.append({
            "input_id": sc_id,
            "domain": "story_candidates",
            "disposition": "CANDIDATE_HELD",
            "output_ids": [],
            "source_sha256": hashlib.sha256(json.dumps(sc, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        })
    (staging / "story_candidates.jsonl").unlink(missing_ok=True)

    # negative_receipts.jsonl -> EXPIRED_TTL vs RESTRICTED
    neg_by_id: Dict[str, Dict[str, Any]] = {}
    neg_anon: List[Dict[str, Any]] = []
    for item in [*history, source]:
        item_files = item.expanded_files() if hasattr(item, "expanded_files") else item.files
        if "negative_receipts.jsonl" in item_files:
            for nr in json_objects(item_files["negative_receipts.jsonl"], "NEGATIVE_RECEIPTS_INVALID"):
                rid = str(nr.get("receipt_id") or "").strip()
                if rid:
                    neg_by_id[rid] = nr
                else:
                    neg_anon.append(nr)
    for idx_nr, nr in enumerate([*neg_by_id.values(), *neg_anon]):
        nr_id = str(nr.get("receipt_id") or "").strip() or f"NEG-{idx_nr}"
        if nr_id in seen_reg_input_ids:
            continue
        seen_reg_input_ids.add(nr_id)
        exp_str = str(nr.get("expires_at") or "").strip()
        is_expired = bool(exp_str and exp_str[:10] <= observed_until[:10])
        lineage_inputs.append({
            "input_id": nr_id,
            "domain": "negative_receipts",
            "disposition": "EXPIRED_TTL" if is_expired else "RESTRICTED",
            "output_ids": [],
            "source_sha256": hashlib.sha256(json.dumps(nr, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        })

    # Blocked minor athlete social posts -> RESTRICTED
    for idx_mp, mp in enumerate(minor_blocked_posts):
        mp_id = str(mp.get("post_id") or f"MINOR-POST-{idx_mp}")
        lineage_inputs.append({
            "input_id": mp_id,
            "domain": "social_posts_minor_guard",
            "disposition": "RESTRICTED",
            "output_ids": [],
            "source_sha256": hashlib.sha256(json.dumps(mp, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        })

    # External overseas profile-link rows (non-tenure index) -> ABSORBED_SAME_EVENT
    for idx_ov, ov in enumerate(overseas_profile_links_absorbed):
        ov_id = str(ov.get("record_id") or f"OVERSEAS-LINK-{idx_ov}")
        if ov_id in seen_reg_input_ids:
            ov_id = f"{ov_id}#ov-{idx_ov}"
        seen_reg_input_ids.add(ov_id)
        lineage_inputs.append({
            "input_id": ov_id,
            "domain": "overseas_profile_links",
            "disposition": "ABSORBED_SAME_EVENT",
            "output_ids": [],
            "source_sha256": hashlib.sha256(json.dumps(ov, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        })

    # Legacy youth placeholder rows isolated -> RESTRICTED
    for idx_yp, yp in enumerate(youth_placeholders_isolated):
        yp_id = str(yp.get("record_id") or f"YOUTH-PLACEHOLDER-{idx_yp}")
        if yp_id in seen_reg_input_ids:
            yp_id = f"{yp_id}#yp-{idx_yp}"
        seen_reg_input_ids.add(yp_id)
        lineage_inputs.append({
            "input_id": yp_id,
            "domain": "youth_national_tenures_isolated",
            "disposition": "RESTRICTED",
            "output_ids": [],
            "source_sha256": hashlib.sha256(json.dumps(yp, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        })

    for c in projected_clubs:
        oid_c = c["organization_id"]
        lineage_outputs.append({
            "output_id": f"club:{oid_c}",
            "domain": "club_projection",
            "source_input_ids": [f"organization:{oid_c}"],
            "source_sha256s": [org_input_sha[oid_c]],
        })
    for p in projected_persons:
        uid_p = p["person_uid"]
        lineage_outputs.append({
            "output_id": f"person:{uid_p}",
            "domain": "person_projection",
            "source_input_ids": [f"person:{uid_p}"],
            "source_sha256s": [person_input_sha[uid_p]],
        })
    # Register UNDECIDED historical club roster plain-text outputs so forward & reverse lineage match 100%
    for oid_u, u_rows in undecided_by_org.items():
        for u_row in u_rows:
            rk = str(u_row.get("record_key") or "").strip()
            r_sha = str(u_row.get("raw_sha256") or default_sha).lower()
            if rk:
                lineage_outputs.append({
                    "output_id": f"club_historical_roster:{oid_u}:{rk}",
                    "domain": "club_historical_roster",
                    "source_input_ids": [rk],
                    "source_sha256s": [r_sha],
                })
    lineage_ledger = build_lineage_accounting_ledger(lineage_inputs, lineage_outputs).to_dict()
    if lineage_ledger["summary"]["unaccounted_inputs"] != 0 or lineage_ledger["summary"]["orphan_outputs"] != 0:
        raise ValueError(
            f"LINEAGE_LEDGER_INTEGRITY_FAILED:"
            f"unaccounted={lineage_ledger['summary']['unaccounted_inputs']}:"
            f"orphans={lineage_ledger['summary']['orphan_outputs']}"
        )
    write_json(out / "lineage_accounting_ledger.json", lineage_ledger)
    write_json(staging / "lineage_accounting_ledger.json", lineage_ledger)

    # 5c. REQ-265 Module 2: Build paragraph-indexed evidence corpus & four-time changes ledger for shards
    from ..evidence_search import build_changes_ledger, build_evidence_corpus_records

    _raw_event_rows: List[Mapping[str, Any]] = []
    _ev_jsonl_path = staging / "official_events.jsonl"
    if _ev_jsonl_path.is_file():
        _raw_event_rows = [
            r for r in _parse_json_or_jsonl_bytes(_ev_jsonl_path.read_bytes()) if isinstance(r, Mapping)
        ]
    _verified_ev_shas: set[str] = set()
    for _fk, _fblob in files.items():
        if isinstance(_fk, str) and _fk.startswith("evidence/") and isinstance(_fblob, (bytes, bytearray)):
            _edig = Path(_fk).stem.lower()
            if len(_edig) == 64 and hashlib.sha256(_fblob).hexdigest() == _edig:
                _verified_ev_shas.add(_edig)
    _validated_ev_fps: set[str] = set()
    _ev_rec_path = staging / EVIDENCE_RECEIPT
    if _ev_rec_path.is_file():
        try:
            _validated_ev_fps = {
                str(x).strip().lower()
                for x in json.loads(_ev_rec_path.read_bytes())
                if isinstance(x, str)
            }
        except (OSError, ValueError):
            _validated_ev_fps = set()
    _ev_chunks_rows: List[Mapping[str, Any]] = []
    _ev_chunks_path = staging / "evidence_chunks.jsonl"
    if _ev_chunks_path.is_file():
        _ev_chunks_rows = [
            r for r in _parse_json_or_jsonl_bytes(_ev_chunks_path.read_bytes()) if isinstance(r, Mapping)
        ]
    _attested_chunk_fps: set[str] = set()
    for _batch in [*(history or ()), source]:
        if getattr(_batch, "manifest_sha", None) is None:
            continue
        _bfiles = getattr(_batch, "files", None)
        if not isinstance(_bfiles, Mapping):
            continue
        for _ckey in ("evidence_chunks.jsonl", "data/evidence_chunks.jsonl"):
            _cbytes = _bfiles.get(_ckey)
            if isinstance(_cbytes, (bytes, bytearray)):
                for _crow in _parse_json_or_jsonl_bytes(bytes(_cbytes)):
                    if isinstance(_crow, Mapping):
                        _attested_chunk_fps.add(
                            hashlib.sha256(canonical_json_bytes(dict(_crow))).hexdigest()
                        )
    atomic(staging / "attested_evidence_chunks.json", canonical_json_bytes(sorted(_attested_chunk_fps)) + b"\n")
    _ev_chunks_tagged: List[Dict[str, Any]] = [
        {
            **dict(r),
            "_manifest_attested": (
                hashlib.sha256(canonical_json_bytes(dict(r))).hexdigest() in _attested_chunk_fps
            ),
        }
        for r in _ev_chunks_rows
    ]
    _evidence_docs = build_evidence_corpus_records(
        stories=shard_stories,
        official_events_rows=_raw_event_rows,
        evidence_files=files,
        club_honors=_club_honors_doc,
        verified_shas=_verified_ev_shas,
        validated_rows=frozenset(_validated_ev_fps),
        revocations=revocations,
        deletions=deletions,
        evidence_chunks=_ev_chunks_tagged,
        chunks_manifest_attested=False,
    )
    atomic(staging / "evidence_corpus.jsonl", jsonl_bytes(_evidence_docs))
    _effective_ledger_prev = (
        ledger_previous
        if (ledger_previous is not None and ledger_previous.is_dir())
        else (previous if previous.is_dir() else None)
    )
    _changes_ledger = build_changes_ledger(
        previous_dir=_effective_ledger_prev,
        current_stories=shard_stories,
        current_master_rows=master_rows,
        current_foreign_rows=foreign_rows,
        current_official_events=_raw_event_rows,
        current_season_stats=norm_season,
        current_match_results=match_results_list,
        current_game_logs=norm_games,
        current_club_season_standings=_club_season_standings,
        current_social_posts=social_posts,
        current_evidence_chunks=_ev_chunks_rows,
        current_roster_change_events=_rce_rows,
        has_historical_season_gamelog_backfill=_has_cross_gl_backfill,
        current_observed_until=observed_until,
        current_public_rights_generation=public_rights_generation,
        revocations=revocations,
        deletions=deletions,
    )
    write_json(staging / "changes_ledger.json", _changes_ledger)

    # 6. Publish validated effective control files & build sharded bundle + optional single tarball
    import time as _time_lr

    _lr_timings = dict(ctx.get("_stage_timings_ms") or {})
    _t_lr_prev = float(ctx.get("_t_stage_mark") or _time_lr.monotonic())
    _t_lr_start = float(ctx.get("_t_refresh_start") or _t_lr_prev)
    _now_lr = _time_lr.monotonic()
    _lr_timings["lineage_and_changes_ms"] = max(0, int(round((_now_lr - _t_lr_prev) * 1000)))
    _lr_timings["total_ms"] = max(0, int(round((_now_lr - _t_lr_start) * 1000)))

    atomic(staging / "public_rights_revocations.jsonl", jsonl_bytes(revocations or ()))
    atomic(staging / "source_deletions.jsonl", jsonl_bytes(deletions or ()))
    from .materialized_views import MATERIALIZED_VIEWS_FILENAME, build_materialized_analytics

    _t_mat_start = _time_lr.monotonic()
    _prev_dirty_hashes = ctx.get("_prev_dirty_hashes") or {}
    _prev_mat_fp = _prev_dirty_hashes.get("_materialized_views_fingerprint") if isinstance(_prev_dirty_hashes, Mapping) else None
    _prev_mat_sha = _prev_dirty_hashes.get("_materialized_views_content_sha256") if isinstance(_prev_dirty_hashes, Mapping) else None
    _prev_mat_path: Optional[Path] = None
    for _cand_prev in (previous, ledger_previous):
        if _cand_prev is not None and _cand_prev.is_dir():
            _cand_mat = _cand_prev / "staging" / MATERIALIZED_VIEWS_FILENAME
            if _cand_mat.is_file():
                _prev_mat_path = _cand_mat
                break
    _mat_summary, _mat_reused = build_materialized_analytics(
        staging,
        previous_mat_path=_prev_mat_path,
        previous_fingerprint=str(_prev_mat_fp) if _prev_mat_fp else None,
        previous_content_sha256=str(_prev_mat_sha) if _prev_mat_sha else None,
        history_snapshot_dir=ctx.get("history_snapshot_dir"),
        cbanet_snapshot_dir=ctx.get("cbanet_snapshot_dir"),
        fiba_snapshot_dir=ctx.get("fiba_snapshot_dir"),
        instance_dir=getattr(source, "path", None),
    )
    _cp_hist_path = staging / "operational_checkpoint.json"
    if _cp_hist_path.is_file():
        _cp_hist_doc = _read_json_if_exists(_cp_hist_path, {})
        if isinstance(_cp_hist_doc, dict):
            _cp_hist_doc["historical_archive_mounted"] = bool(_mat_summary.get("historical_archive_mounted"))
            _cp_hist_doc["history_manifest_sha256"] = _mat_summary.get("history_manifest_sha256")
            _cp_hist_doc["cbanet_archive_mounted"] = bool(_mat_summary.get("cbanet_archive_mounted"))
            _cp_hist_doc["cbanet_manifest_sha256"] = _mat_summary.get("cbanet_manifest_sha256")
            _cp_hist_doc["cbanet_db_path"] = _mat_summary.get("cbanet_db_path")
            _cp_hist_doc["cbanet_dir"] = _mat_summary.get("cbanet_dir")
            _cp_hist_doc["cbanet_subsystem_match_counts"] = dict(_mat_summary.get("cbanet_subsystem_match_counts") or {})
            _cp_hist_doc["cbanet_cross_person_trajectory_count"] = int(_mat_summary.get("cbanet_cross_person_trajectory_count") or 0)
            _cp_hist_doc["fan_pulse_count"] = int(_mat_summary.get("fan_pulse_count") or 0)
            _cp_hist_doc["fiba_archive_mounted"] = bool(_mat_summary.get("fiba_archive_mounted"))
            _cp_hist_doc["fiba_manifest_sha256"] = _mat_summary.get("fiba_manifest_sha256")
            _cp_hist_doc["fiba_db_path"] = _mat_summary.get("fiba_db_path")
            _cp_hist_doc["fiba_dir"] = _mat_summary.get("fiba_dir")
            _cp_hist_doc["fiba_age_group_match_counts"] = dict(_mat_summary.get("fiba_age_group_match_counts") or {})
            _cp_hist_doc["fiba_format_match_counts"] = dict(_mat_summary.get("fiba_format_match_counts") or {})
            write_json(_cp_hist_path, _cp_hist_doc)
    _cur_dirty_hashes["_materialized_views_fingerprint"] = _mat_summary["input_fingerprint"]
    _cur_dirty_hashes["_materialized_views_content_sha256"] = _mat_summary["content_sha256"]
    _materialized_views_ms = max(0, int(round((_time_lr.monotonic() - _t_mat_start) * 1000)))

    shards_dir = out / "shards"
    _t_shards_start = _time_lr.monotonic()
    build_sharded_bundle(
        staging, shards_dir, reject_synthetic_stubs=reject_synthetic_stubs, attestation_key=attestation_key,
        public_rights_generation=public_rights_generation,
        public_projection_view=projection_view,
    )
    _shards_pack_ms = max(0, int(round((_time_lr.monotonic() - _t_shards_start) * 1000)))
    save_dirty_hashes(out, _cur_dirty_hashes)
    _ext_rows_for_sq = []
    if (staging / "external_entity_ids.jsonl").is_file():
        for _ln in (staging / "external_entity_ids.jsonl").read_text(encoding="utf-8").splitlines():
            if _ln.strip():
                _ext_rows_for_sq.append(json.loads(_ln))
    from ..mcp_domains.domain_freshness import normalize_domain_freshness
    from ..mcp_domains.upstream_health import _parse_safe_semver, _sanitize_upstream_error_token

    _staged_quarantined_games: List[Dict[str, Any]] = []
    if (staging / "quarantined_games.jsonl").is_file():
        for _qln in (staging / "quarantined_games.jsonl").read_text(encoding="utf-8").splitlines():
            if _qln.strip():
                _staged_quarantined_games.append(json.loads(_qln))
    _staged_sh_doc = _read_json_if_exists(staging / "source_health.json", None)
    _sq_collector_version = _parse_safe_semver(_staged_sh_doc.get("collector_version")) if isinstance(_staged_sh_doc, Mapping) else None
    _sq_domain_freshness, _sq_has_partial_deg = normalize_domain_freshness(
        _staged_sh_doc if isinstance(_staged_sh_doc, Mapping) else None,
        default_observed_until=observed_until,
        default_batch_id=getattr(source, "batch_id", None),
        global_is_degraded=bool(isinstance(_staged_sh_doc, Mapping) and _staged_sh_doc.get("is_degraded") is True),
        sanitize_fn=_sanitize_upstream_error_token,
    )
    _t_sqlite_start = _time_lr.monotonic()
    _runtime_sq_meta = finalize_runtime_sqlite_and_manifest(
        out, shards_dir, attestation_key=attestation_key,
        evidence_docs=_evidence_docs, game_logs=norm_games, roster_events=_rce_rows,
        season_stats=norm_season, external_entity_ids=_ext_rows_for_sq,
        injury_events=_inj_rows,
        runtime_meta={
            "collector_version": _sq_collector_version,
            "domain_freshness": _sq_domain_freshness,
            "has_partial_domain_degradation": _sq_has_partial_deg,
            "quarantined_games": list(_staged_quarantined_games),
            "quarantined_games_count": len(_staged_quarantined_games),
        },
    )
    _sqlite_build_ms = max(0, int(round((_time_lr.monotonic() - _t_sqlite_start) * 1000)))
    single_sha: Optional[str] = None
    if build_single_bundle:
        single_sha = _write_single_bundle_tarball(staging, out / "instance_bundle.tar.gz")

    # 7. Deterministic audits (fail-closed)
    audit_fn = getattr(
        sys.modules.get("cba_kb.instance_refresh"),
        "_run_deterministic_audits",
        _run_deterministic_audits,
    )
    audit_summary = audit_fn(
        staging=staging,
        public_site_dir=public_site_root,
        shards_dir=shards_dir,
        broken_links_total=broken_links_total,
        reject_synthetic_stubs=reject_synthetic_stubs,
    )

    # 7b. REQ-262 / REQ-264: Three-party reconcile signals summary + Explainable Semantic Invariant Gate
    upstream_reconcile = _read_json_if_exists(staging / "active_status_reconcile_signals.json", None)
    _reconcile_reg = ClubRegistry(organizations=clubs)
    reconcile_mismatches: List[Dict[str, Any]] = []
    for _buid, _binfo in sorted(_bio_reported_clubs.items()):
        _reg_c = (_person_state_by_uid.get(_buid) or {}).get("current_club")
        _bio_c = _binfo.get("bio_reported_club")
        _r_reg = _reconcile_reg.resolve_strict(str(_reg_c or ""), season=target_season) if _reg_c else None
        _r_bio = _reconcile_reg.resolve_strict(str(_bio_c or ""), season=target_season) if _bio_c else None
        _oid_reg = _r_reg.organization_id if (_r_reg and _r_reg.status == "RESOLVED") else (_reg_c or "")
        _oid_bio = _r_bio.organization_id if (_r_bio and _r_bio.status == "RESOLVED") else (_bio_c or "")
        if (_oid_bio or "") != (_oid_reg or ""):
            reconcile_mismatches.append({
                "person_uid": _buid,
                "bio_or_api_reported_club": _bio_c,
                "authoritative_2026_2027_club": _reg_c,
                "registered_season": _binfo.get("registered_season"),
            })
    _up_signals = upstream_reconcile.get("signals", []) if isinstance(upstream_reconcile, Mapping) else []
    _up_summary_counts = dict(upstream_reconcile.get("summary_counts") or {}) if isinstance(upstream_reconcile, Mapping) else {}
    _up_divergent = [
        s for s in _up_signals
        if isinstance(s, Mapping) and str(s.get("signal_class") or "") != "CONSISTENT_ACTIVE"
    ]
    write_json(
        out / "reconcile_signals_summary.json",
        {
            "schema": "cba-kb.reconcile-signals-summary.v1",
            "target_season": target_season,
            "upstream_signals_present": upstream_reconcile is not None,
            "upstream_signal_count": len(_up_signals),
            "upstream_summary_counts": _up_summary_counts,
            "upstream_divergent_signal_count": len(_up_divergent),
            "upstream_divergent_signals": _up_divergent,
            "local_reconcile_mismatch_count": len(reconcile_mismatches),
            "mismatches": reconcile_mismatches,
        },
    )
    from ..semantic_invariants import PRODUCTION_COUNTER_BASELINES, run_semantic_invariants
    _non_retired_person_uids = {
        str(p.get("person_uid") or "").strip()
        for p in persons
        if isinstance(p, Mapping) and p.get("person_uid")
        and not str(p.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-")
        and not (
            not str(p.get("current_club") or "").strip()
            and bool([t for t in (p.get("role_tenures") or ()) if isinstance(t, Mapping)])
            and all(
                str(t.get("season_end") or t.get("season") or "") < "2025-2026"
                and str(t.get("season_end") or t.get("season") or "")
                for t in (p.get("role_tenures") or ())
                if isinstance(t, Mapping)
            )
        )
    }
    _public_stat_uids_all = {
        str(s.get("person_uid") or "").strip()
        for s in public_stats
        if isinstance(s, Mapping) and str(s.get("person_uid") or "").strip()
    }
    _public_stat_uids_html = _public_stat_uids_all & _non_retired_person_uids
    _auto_baselines = {
        "ppv_persons_count": len(persons),
        "html_persons_count": len(_non_retired_person_uids),
        "html_career_stats_persons": len(_public_stat_uids_html),
        "mcp_sharded_career_stats_persons": len(_public_stat_uids_html),
        "overseas_tenures_count": len(overseas_tenures),
        "enabled_invariants": 16,
    }
    if enforce_production_floors:
        for _k, _v in PRODUCTION_COUNTER_BASELINES.items():
            _auto_baselines[_k] = max(_auto_baselines.get(_k, 0), _v)
        _auto_baselines["enabled_invariants"] = 16
        _auto_baselines["html_recent_games_persons"] = max(_auto_baselines.get("html_recent_games_persons", 0), 15)
        _auto_baselines["mcp_public_game_logs_persons"] = max(_auto_baselines.get("mcp_public_game_logs_persons", 0), 15)
    if counter_baselines:
        for _k, _v in counter_baselines.items():
            if isinstance(_v, int):
                _auto_baselines[_k] = max(_auto_baselines.get(_k, 0), _v)
    prior_person_orgs: Dict[str, Set[str]] = {
        uid: set(orgs) for uid, orgs in pre_revocation_person_orgs.items()
    }
    for s_uid in seed_uids:
        prior_person_orgs.setdefault(s_uid, set())
    if previous.is_dir():
        prev_ppv = _read_json_if_exists(previous / "published_projection_view.json", {})
        if isinstance(prev_ppv, Mapping):
            for pp in prev_ppv.get("persons") or ():
                if isinstance(pp, Mapping) and pp.get("person_uid"):
                    uid_p = str(pp["person_uid"]).strip()
                    p_orgs = prior_person_orgs.setdefault(uid_p, set())
                    for fk in ("organization_id", "primary_organization_id"):
                        if pp.get(fk):
                            p_orgs.add(str(pp[fk]).strip())
                    for t in pp.get("role_tenures") or ():
                        if isinstance(t, Mapping) and t.get("organization_id"):
                            p_orgs.add(str(t["organization_id"]).strip())
        prev_reg = _read_json_if_exists(previous / "staging" / "person_registry.json", {})
        if isinstance(prev_reg, Mapping):
            for pp in prev_reg.get("persons") or ():
                if isinstance(pp, Mapping) and pp.get("person_uid"):
                    uid_p = str(pp["person_uid"]).strip()
                    p_orgs = prior_person_orgs.setdefault(uid_p, set())
                    for fk in ("organization_id", "primary_organization_id"):
                        if pp.get(fk):
                            p_orgs.add(str(pp[fk]).strip())
                    for t in pp.get("role_tenures") or ():
                        if isinstance(t, Mapping) and t.get("organization_id"):
                            p_orgs.add(str(t["organization_id"]).strip())
    prior_stat_orgs: Dict[str, Set[str]] = {}
    for sd in stats_dispositions:
        if (
            isinstance(sd, Mapping)
            and sd.get("domain") == "season_stats"
            and sd.get("disposition") in ("RESTRICTED", "WITHDRAWN")
            and sd.get("person_uid")
        ):
            st_uid = str(sd["person_uid"]).strip()
            s_orgs = prior_stat_orgs.setdefault(st_uid, set())
            if sd.get("organization_id"):
                s_orgs.add(str(sd["organization_id"]).strip())
    verified_unmerge_credit_rows = [
        u for u in unmerge_rows
        if isinstance(u, Mapping)
        and not str(u.get("decision_id") or "").strip()
        and any(
            verified_evidence(item, str(u.get(pk) or "").strip().lower())
            for pk in ("authority_proof_sha256", "raw_sha256", "evidence_sha256")
            if str(u.get(pk) or "").strip()
            for item in (source, *history)
            if getattr(item, "manifest_sha", None) is not None
        )
    ]
    _seen_credit_keys = {
        (str(r.get("decision_id") or "").strip(), str(r.get("record_key") or "").strip())
        for r in verified_unmerge_credit_rows
        if isinstance(r, Mapping)
    }
    for _vrev in verified_ten_year_revocations:
        if isinstance(_vrev, Mapping):
            _vk = (str(_vrev.get("decision_id") or "").strip(), str(_vrev.get("record_key") or "").strip())
            if _vk not in _seen_credit_keys:
                _seen_credit_keys.add(_vk)
                verified_unmerge_credit_rows.append(dict(_vrev))
    from .. import __version__ as _pkg_ver_pre
    from .materialized_views import classify_refresh_kind as _classify_rk_pre
    _eff_prev_for_inv = previous if (previous.is_dir() and not previous.is_symlink()) else (
        ledger_previous if (ledger_previous is not None and ledger_previous.is_dir() and not ledger_previous.is_symlink()) else None
    )
    _pre_rk = _classify_rk_pre(_eff_prev_for_inv, current_engine_version=_pkg_ver_pre, total_ms=0)
    _allow_inv_memo = (_pre_rk.get("refresh_kind") == "incremental_same_version")
    _t_inv_start = _time_lr.monotonic()
    _loaded_inv_shards: Dict[str, Any] = {}
    invariant_report = run_semantic_invariants(
        out,
        counter_baselines=_auto_baselines,
        fail_closed=True,
        attestation_key=attestation_key,
        revocations=revocations,
        deletions=deletions,
        unmerge_rows=verified_unmerge_credit_rows,
        registration_transitions=registration_transitions,
        prior_dir=_eff_prev_for_inv,
        prior_person_uids=set(prior_person_orgs) if prior_person_orgs else None,
        prior_person_orgs=prior_person_orgs,
        prior_stat_orgs=prior_stat_orgs,
        blocked_unmerge_targets=blocked_ten_year_targets,
        allow_invariant_memo=_allow_inv_memo,
        _out_loaded_shards=_loaded_inv_shards,
    )
    _invariants_ms = max(0, int(round((_time_lr.monotonic() - _t_inv_start) * 1000)))

    import_stages = {
        "SAVED_RAW": {
            "status": "PASSED",
            "passed": True,
            "manifest_sha256": source_manifest,
            "batch_id": source.batch_id,
            "immutable_verified": True,
        },
        "CONTRACT_ADMITTED": {
            "status": "PASSED",
            "passed": True,
            **dict(contract_admission),
        },
        "PROJECTED": {
            "status": "PASSED",
            "passed": True,
            "semantic_invariants_passed": bool(invariant_report.get("passed")),
            "total_violations": int(invariant_report.get("total_violations") or 0),
            "noop_business_short_circuit": False,
        },
        "ACTIVATED": {
            "status": "PENDING",
            "passed": False,
        },
    }

    sz_undecided_10y, league_undecided_10y = count_ten_year_undecided_rows(master_rows)

    from .. import __version__ as _pkg_ver_rec

    from .materialized_views import classify_refresh_kind

    _raw_rec_rel = str(checkpoint.get("release_id") or "").strip()
    _eff_rec_rel = _raw_rec_rel if (_raw_rec_rel and _raw_rec_rel.lower() != "unknown") else f"v{_pkg_ver_rec}"
    tier_checks = _audit_shard_projections(
        shards_dir,
        attestation_key,
        preloaded_files=_loaded_inv_shards.get("files"),
        preloaded_dataset=_loaded_inv_shards.get("dataset"),
    )
    from .veteran_bridges import apply_output_dir_permissions
    apply_output_dir_permissions(out, staging, shards_dir, cards_dir, public_site_root)
    _total_ms_final = max(0, int(round((_time_lr.monotonic() - _t_lr_start) * 1000)))
    _eff_prev_for_kind = previous if previous.is_dir() else (ledger_previous if (ledger_previous is not None and ledger_previous.is_dir()) else None)
    _refresh_kind_meta = classify_refresh_kind(
        _eff_prev_for_kind, current_engine_version=_pkg_ver_rec, total_ms=_total_ms_final,
    )
    from .lineage_site_helpers import evaluate_shared_core_capacity_telemetry, measure_shared_core_extracted_bytes
    _sc_cap_telemetry = evaluate_shared_core_capacity_telemetry(measure_shared_core_extracted_bytes(shards_dir))
    from .cbamatch_tactical_mount import extract_tactical_summary_fields, probe_approved_tactical_mount
    _tactical_probe = probe_approved_tactical_mount(
        instance_dir=getattr(source, "path", None),
        tactical_snapshot_dir=ctx.get("tactical_snapshot_dir"),
    )
    # 8. Redacted refresh receipt
    receipt = {
        "shared_core_extracted_bytes": _sc_cap_telemetry["shared_core_extracted_bytes"],
        "shared_core_cap_bytes": _sc_cap_telemetry["shared_core_cap_bytes"],
        "shared_core_cap_ratio": _sc_cap_telemetry["shared_core_cap_ratio"],
        "shared_core_hard_cap_exceeded": _sc_cap_telemetry["shared_core_hard_cap_exceeded"],
        "capacity_warning": _sc_cap_telemetry["capacity_warning"],
        "capacity_warning_message": _sc_cap_telemetry["capacity_warning_message"],
        **_refresh_kind_meta,
        "release_id": _eff_rec_rel,
        "observed_until": observed_until,
        "copied_files": copied_files,
        "story_count": story_count,
        "season_stats_count": len(norm_season),
        "game_logs_count": len(norm_games),
        "match_results_count": len(match_results_list),
        "withheld_implausible_numbers_count": len(withheld_anomalies_all),
        "shenzhen_ten_year_undecided_rows": sz_undecided_10y,
        "league_ten_year_undecided_rows": league_undecided_10y,
        "clubs": club_ids,
        "shard_manifest_sha256": hashlib.sha256((shards_dir / "shard_manifest.json").read_bytes()).hexdigest(),
        "single_bundle_sha256": single_sha,
        "audit_passed": True,
        "audits": audit_summary,
        "semantic_invariants_passed": bool(invariant_report.get("passed")),
        "semantic_invariant_violations": int(invariant_report.get("total_violations") or 0),
        "invariant_memo_used": bool(invariant_report.get("invariant_memo_used")),
        "invariant_memo_reused_html_pages": int(invariant_report.get("invariant_memo_reused_html_pages") or 0),
        "invariant_memo_reused_historical_seasons": int(invariant_report.get("invariant_memo_reused_historical_seasons") or 0),
        "unresolved_person_queries": unresolved_person_queries,
        "reference_year": reference_year,
        "local_archive_viewer": local_archive_viewer,
        "enforce_production_floors": bool(enforce_production_floors),
        "reject_synthetic_stubs": bool(reject_synthetic_stubs),
        "noop_business_short_circuit": False,
        "business_content_digest": business_digest,
        "control_operations_digest": control_digest,
        "contract_admission_digest": admission_digest,
        "operational_freshness_digest": operational_freshness_digest,
        "unsupported_domains": list(contract_admission.get("unsupported_domains") or ()),
        "import_stages": import_stages,
        "changes_ledger_prior_generation_id": _changes_ledger.get("prior_generation_id"),
        "minted_historical_seed_count": int(_id_res_metrics.get("minted_historical_seed_count") or 0),
        "bridged_existing_pers_count": int(_id_res_metrics.get("bridged_existing_pers_count") or 0),
        "grassroots_bridged_count": int(_id_res_metrics.get("grassroots_bridged_count") or 0),
        "identity_resolution_metrics": dict(_id_res_metrics),
        "runtime_index_sha256": _runtime_sq_meta["runtime_index_sha256"],
        "dirty_cache_reused_persons": _dirty_cache_reused_persons,
        "materialized_views_reused": bool(_mat_reused),
        "materialized_views_reused_clubs": int(_mat_summary.get("reused_clubs") or 0),
        "materialized_views_fingerprint": _mat_summary["input_fingerprint"],
        "historical_archive_mounted": bool(_mat_summary.get("historical_archive_mounted")),
        "history_manifest_sha256": _mat_summary.get("history_manifest_sha256"),
        "historical_archive_cutoff_season": _mat_summary.get("historical_archive_cutoff_season"),
        "historical_archive_quality_counts": dict(_mat_summary.get("historical_archive_quality_counts") or {}),
        "cbanet_archive_mounted": bool(_mat_summary.get("cbanet_archive_mounted")),
        "cbanet_manifest_sha256": _mat_summary.get("cbanet_manifest_sha256"),
        "cbanet_db_path": _mat_summary.get("cbanet_db_path"),
        "cbanet_dir": _mat_summary.get("cbanet_dir"),
        "cbanet_subsystem_match_counts": dict(_mat_summary.get("cbanet_subsystem_match_counts") or {}),
        "cbanet_cross_person_trajectory_count": int(_mat_summary.get("cbanet_cross_person_trajectory_count") or 0),
        "fan_pulse_count": int(_mat_summary.get("fan_pulse_count") or 0),
        "fiba_archive_mounted": bool(_mat_summary.get("fiba_archive_mounted")),
        "fiba_manifest_sha256": _mat_summary.get("fiba_manifest_sha256"),
        "fiba_db_path": _mat_summary.get("fiba_db_path"),
        "fiba_dir": _mat_summary.get("fiba_dir"),
        "fiba_age_group_match_counts": dict(_mat_summary.get("fiba_age_group_match_counts") or {}),
        "fiba_format_match_counts": dict(_mat_summary.get("fiba_format_match_counts") or {}),
        **extract_tactical_summary_fields(None, _tactical_probe),
        "career_calibration_ledger_sha256": _mat_summary.get("career_calibration_ledger_sha256"),
        "career_calibration_entry_count": int(_mat_summary.get("career_calibration_entry_count") or 0),
        "collector_version": _sq_collector_version,
        "domain_freshness": _sq_domain_freshness,
        "has_partial_domain_degradation": _sq_has_partial_deg,
        "quarantined_games_count": len(_staged_quarantined_games),
        "quarantined_games": list(_staged_quarantined_games),
        "stage_timings_ms": {
            **_lr_timings,
            "materialized_views_ms": _materialized_views_ms,
            "shards_pack_ms": _shards_pack_ms,
            "sqlite_build_ms": _sqlite_build_ms,
            "invariants_ms": _invariants_ms,
            "shards_sqlite_and_invariants_ms": max(0, int(round((_time_lr.monotonic() - _now_lr) * 1000))),
            "total_ms": _total_ms_final,
        },
    }
    if source_manifest is not None:
        receipt["source_manifest_sha256"] = source_manifest
    if quarantine:
        receipt["demand_receipts_quarantined"] = quarantine
    if collector_manifest is not None:
        receipt["collector_manifest_sha256"] = collector_manifest
    if source_quarantine:
        receipt["input_rows_quarantined"] = dict(source_quarantine)
    _cp_lr_path = staging / "operational_checkpoint.json"
    if _cp_lr_path.is_file():
        _cp_lr_doc = _read_json_if_exists(_cp_lr_path, {})
        if isinstance(_cp_lr_doc, dict):
            _cp_lr_doc["stage_timings_ms"] = dict(receipt["stage_timings_ms"])
            write_json(_cp_lr_path, _cp_lr_doc)
    return receipt, dispositions, tier_checks
