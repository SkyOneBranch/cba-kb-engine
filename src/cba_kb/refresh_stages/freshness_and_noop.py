"""Authoritative observed_until, freshness summary, ledger discovery, and noop short-circuit (REQ-269 M1)."""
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
import tarfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Mapping, Optional, Sequence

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

from .audits_and_gates import _audit_shard_projections, _read_json_if_exists, _write_single_bundle_tarball

_FORBIDDEN_MEDIA_EXTS = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".mp3", ".wav", ".m4a", ".aac")
_FORBIDDEN_SECRET_NAMES = ("mcp_acl", ".credentials", "client_secret", "token.json")
_TRACKING_PATTERNS = ("xsec_token=", "utm_", "share_id=", "sec_uid=")
_BARE_PLAYER_RE = re.compile(r"(?:>|\s)PLAYER(?:<|\s|$)")

def _parse_iso_epoch(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _is_valid_ledger_dir(candidate: Path, out_resolved: Path) -> Optional[tuple[Path, Mapping[str, Any], float]]:
    if candidate.is_symlink() or not candidate.is_dir():
        return None
    try:
        cand_res = candidate.resolve(strict=True)
    except OSError:
        return None
    if cand_res == out_resolved or cand_res.is_relative_to(out_resolved) or out_resolved.is_relative_to(cand_res):
        return None

    staging_dir = cand_res / "staging"
    shards_dir = cand_res / "shards"
    if staging_dir.is_symlink() or shards_dir.is_symlink() or not staging_dir.is_dir() or not shards_dir.is_dir():
        return None
    try:
        staging_res = staging_dir.resolve(strict=True)
        shards_res = shards_dir.resolve(strict=True)
    except OSError:
        return None
    if not staging_res.is_relative_to(cand_res) or not shards_res.is_relative_to(cand_res):
        return None

    cp_path = staging_res / "operational_checkpoint.json"
    man_path = shards_res / "shard_manifest.json"
    if cp_path.is_symlink() or man_path.is_symlink() or not cp_path.is_file() or not man_path.is_file():
        return None
    try:
        if not cp_path.resolve(strict=True).is_relative_to(cand_res) or not man_path.resolve(strict=True).is_relative_to(cand_res):
            return None
    except OSError:
        return None

    for opt_name in (
        "changes_ledger.json",
        "story_records.jsonl",
        "master_rows.jsonl",
        "foreign_rows.jsonl",
        "official_events.jsonl",
        "season_stats.jsonl",
        "career_stats.json",
        "invariant_memo.json",
    ):
        opt_path = staging_res / opt_name
        if opt_path.exists() or opt_path.is_symlink():
            if opt_path.is_symlink() or not opt_path.is_file():
                return None
            try:
                if not opt_path.resolve(strict=True).is_relative_to(cand_res):
                    return None
            except OSError:
                return None

    try:
        cp_obj = json.loads(cp_path.read_text(encoding="utf-8"))
        man_obj = json.loads(man_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cp_obj, Mapping) or not isinstance(man_obj, Mapping):
        return None
    try:
        mtime = max(cand_res.stat().st_mtime, cp_path.stat().st_mtime, man_path.stat().st_mtime)
    except OSError:
        mtime = 0.0
    return cand_res, cp_obj, mtime


def _resolve_ledger_previous_dir(
    out: Path,
    tx_previous: Path,
    explicit_previous_dir: Optional[Path | str],
) -> Optional[Path]:
    if tx_previous.is_dir() and not tx_previous.is_symlink():
        return tx_previous
    out_resolved = out.resolve(strict=False)
    if explicit_previous_dir is not None:
        exp = Path(explicit_previous_dir)
        if exp.is_symlink():
            return None
        tx_dir = exp / ".Transactions"
        probes: List[Path] = []
        if not tx_dir.is_symlink():
            probes.append(tx_dir / "previous")
        probes.append(exp)
        for probe in probes:
            valid = _is_valid_ledger_dir(probe, out_resolved)
            if valid is not None:
                return valid[0]
        return None
    if not out.parent.is_dir():
        return None
    candidates: List[tuple[tuple[float, float, str], Path]] = []
    for entry in out.parent.iterdir():
        if not ((entry.name.startswith("v2") and entry.name.endswith("_refresh_out")) or entry.name.startswith("engine_gen_")):
            continue
        valid = _is_valid_ledger_dir(entry, out_resolved)
        if valid is None:
            continue
        cand_res, cp_obj, mtime = valid
        freshness = cp_obj.get("freshness") if isinstance(cp_obj.get("freshness"), Mapping) else {}
        parsed_ts = _parse_iso_epoch(cp_obj.get("refreshed_at") or freshness.get("checked_at"))
        primary_ts = parsed_ts if parsed_ts is not None else mtime
        candidates.append(((primary_ts, mtime, entry.name), cand_res))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]

_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_HEX64_RE_REFRESH = re.compile(r"^[0-9a-f]{64}\Z")


def _extract_iso_date(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    m = _ISO_DATE_PREFIX_RE.match(val.strip())
    if not m:
        return None
    from datetime import date as _date
    try:
        _date.fromisoformat(m.group(1))
        return m.group(1)
    except ValueError:
        return None


def _parse_domain_coverage_and_runs(source: Any) -> tuple[Optional[Mapping[str, Any]], List[Dict[str, Any]]]:
    files_map = source.expanded_files() if hasattr(source, "expanded_files") else getattr(source, "files", {})
    dc_doc: Optional[Mapping[str, Any]] = None
    dc_blob = files_map.get("domain_coverage.json")
    if dc_blob is not None:
        try:
            parsed_dc = json.loads(dc_blob.decode("utf-8"))
            if isinstance(parsed_dc, Mapping) and isinstance(parsed_dc.get("freshness"), Mapping):
                dc_doc = parsed_dc
        except (ValueError, UnicodeDecodeError):
            dc_doc = None

    runs_rows: List[Dict[str, Any]] = []
    if "runs.jsonl" in files_map:
        runs_rows = json_objects(files_map["runs.jsonl"], "RUNS_JSONL_INVALID")
    elif hasattr(source, "path") and isinstance(source.path, Path) and source.path.is_dir():
        for cand in (source.path.parent / "runs.jsonl", source.path.parent.parent / "runs.jsonl"):
            if cand.is_file():
                try:
                    runs_rows = json_objects(cand.read_bytes(), "RUNS_JSONL_INVALID")
                    break
                except ValueError:
                    runs_rows = []
    return dc_doc, runs_rows


def _resolve_authoritative_observed_until(
    source: Any,
    history: Sequence[Any],
    staging: Path,
    checkpoint: Mapping[str, Any],
) -> str:
    """Resolve authoritative observed_until before projection/age gates."""
    files_map = source.expanded_files() if hasattr(source, "expanded_files") else getattr(source, "files", {})
    candidates: List[str] = []

    source_cp_blob = files_map.get("operational_checkpoint.json")
    source_pinned_cp = False
    if source_cp_blob:
        try:
            parsed_scp = json.loads(source_cp_blob.decode("utf-8"))
            if isinstance(parsed_scp, Mapping):
                d_scp = _extract_iso_date(parsed_scp.get("observed_until"))
                if d_scp:
                    candidates.append(d_scp)
                    source_pinned_cp = True
        except (ValueError, UnicodeDecodeError):
            pass

    dc_doc, runs_rows = _parse_domain_coverage_and_runs(source)
    has_upstream_freshness = dc_doc is not None or bool(runs_rows)

    if dc_doc is not None:
        fr = dc_doc["freshness"]
        for k in ("last_success_at", "last_attempt_at", "checked_at"):
            d_val = _extract_iso_date(fr.get(k))
            if d_val:
                candidates.append(d_val)
        srcs = fr.get("sources")
        if isinstance(srcs, Mapping):
            for sv in srcs.values():
                if isinstance(sv, Mapping):
                    for k in ("last_success_at", "last_attempt_at"):
                        d_val = _extract_iso_date(sv.get(k))
                        if d_val:
                            candidates.append(d_val)

    for r_row in runs_rows[-5:]:
        if isinstance(r_row, Mapping):
            for k in ("last_success_at", "checked_at"):
                d_val = _extract_iso_date(r_row.get(k))
                if d_val:
                    candidates.append(d_val)

    manifest_blob = files_map.get("manifest.json")
    if manifest_blob:
        try:
            m_doc = json.loads(manifest_blob.decode("utf-8"))
            if isinstance(m_doc, Mapping):
                for k in ("observed_until", "generated_at", "created_at"):
                    d_val = _extract_iso_date(m_doc.get(k))
                    if d_val:
                        candidates.append(d_val)
        except (ValueError, UnicodeDecodeError):
            pass

    # Inspect input record dates when source didn't explicitly pin a narrower checkpoint,
    # or when upstream freshness signals are present.
    if (not source_pinned_cp) or has_upstream_freshness:
        for fname in ("registration_roster.jsonl", "foreign_rows.jsonl", "official_events.jsonl"):
            blob = files_map.get(fname)
            if not blob:
                continue
            for row in _parse_json_or_jsonl_bytes(blob):
                if isinstance(row, Mapping):
                    for k in ("published_at", "effective_at", "observed_until"):
                        d_val = _extract_iso_date(row.get(k))
                        if d_val:
                            candidates.append(d_val)

    if not candidates:
        cp_date = _extract_iso_date(checkpoint.get("observed_until"))
        if cp_date:
            candidates.append(cp_date)
    return max(candidates) if candidates else "2026-11-28"


def _compute_freshness_summary(source: Any, observed_until: str) -> Dict[str, Any]:
    dc_doc, runs_rows = _parse_domain_coverage_and_runs(source)
    summary: Dict[str, Any] = {
        "as_of": observed_until,
        "checked_at": None,
        "last_success_at": None,
        "source_health": "OK",
        "consecutive_failures": 0,
        "downstream_status": "OK",
        "is_stale": False,
        "notice_zh": f"数据观察截止至 {observed_until}",
        "domains": {},
    }
    if dc_doc is not None:
        dc_fr = dc_doc["freshness"]
        dc_sources = dc_fr.get("sources") if isinstance(dc_fr.get("sources"), Mapping) else {}
        domain_keys = ("domestic", "coaches", "notices", "national_games", "fiba_reports", "club_injuries")
        domains_map: Dict[str, Dict[str, Any]] = {}
        for dk in domain_keys:
            dv = dc_sources.get(dk)
            if isinstance(dv, Mapping):
                d_status = str(dv.get("status") or "UNKNOWN").strip().upper()
                d_stale = bool(dv.get("stale"))
                d_entry: Dict[str, Any] = {
                    "status": d_status,
                    "stale": d_stale,
                    "last_success_at": dv.get("last_success_at"),
                }
                if dk == "club_injuries" and (d_status != "SUCCEEDED" or d_stale):
                    d_entry["note_zh"] = "俱乐部伤病直抓暂未启用/未更新"
                domains_map[dk] = d_entry
        core_3 = ("domestic", "coaches", "notices")
        core_all_present = all(k in domains_map for k in core_3)
        core_ok = core_all_present and all(
            domains_map[k]["status"] == "SUCCEEDED" and not domains_map[k]["stale"]
            for k in core_3
        )
        top_stale = bool(dc_fr.get("stale"))
        last_succ = str(dc_fr.get("last_success_at") or "").strip() or None
        checked_at = str(dc_fr.get("last_attempt_at") or "").strip() or last_succ
        date_basis = (last_succ or checked_at or observed_until)[:10]
        elapsed_stale = False
        if date_basis:
            from datetime import date as _date
            try:
                d_basis = _date.fromisoformat(date_basis[:10])
                try:
                    ref_date = _date.fromisoformat(observed_until[:10]) if observed_until else _date.today()
                except ValueError:
                    ref_date = _date.today()
                crit_h = dc_fr.get("stale_critical_hours")
                try:
                    max_days = max(1, int(float(crit_h) // 24)) if crit_h is not None else 14
                except (TypeError, ValueError):
                    max_days = 14
                if (ref_date - d_basis).days > max_days:
                    elapsed_stale = True
            except ValueError:
                pass
        is_stale = top_stale or elapsed_stale or (not core_ok)
        if top_stale or elapsed_stale:
            src_health = "STALE"
        elif core_ok:
            src_health = "OK"
        else:
            src_health = "DEGRADED"
        notice_parts = [
            f"数据截止至 {date_basis}（上游源暂未更新）" if is_stale else f"数据观察截止至 {date_basis}"
        ]
        if "club_injuries" in domains_map and domains_map["club_injuries"].get("note_zh"):
            notice_parts.append(domains_map["club_injuries"]["note_zh"])
        summary = {
            "as_of": date_basis,
            "checked_at": checked_at,
            "last_success_at": last_succ,
            "source_health": src_health,
            "consecutive_failures": 0 if src_health == "OK" else 1,
            "downstream_status": src_health,
            "is_stale": is_stale,
            "notice_zh": " · ".join(notice_parts),
            "domains": domains_map,
        }
    elif runs_rows:
        last_run = runs_rows[-1]
        checked_at = str(last_run.get("checked_at") or "").strip() or None
        last_succ = str(last_run.get("last_success_at") or "").strip() or None
        raw_health = str(last_run.get("source_health") or "").strip().upper()
        src_health = raw_health if raw_health else "UNKNOWN"
        raw_down = str(last_run.get("downstream_status") or "").strip().upper()
        down_st = raw_down if raw_down else "UNKNOWN"
        try:
            consec_fail = int(last_run.get("consecutive_failures") or 0)
        except (TypeError, ValueError):
            consec_fail = 0
        date_basis = (last_succ or checked_at or observed_until)[:10]
        is_stale = (
            consec_fail > 0
            or src_health in {"STALE", "DEGRADED", "FAILED", "ERROR"}
            or down_st in {"STALE", "DEGRADED", "FAILED", "ERROR"}
        )
        if not is_stale and date_basis:
            from datetime import date as _date
            try:
                d_basis = _date.fromisoformat(date_basis[:10])
                eval_candidates = [_date.today()]
                if checked_at:
                    try:
                        eval_candidates.append(_date.fromisoformat(checked_at[:10]))
                    except ValueError:
                        pass
                if observed_until:
                    try:
                        eval_candidates.append(_date.fromisoformat(str(observed_until)[:10]))
                    except ValueError:
                        pass
                eval_date = max(eval_candidates)
                if (eval_date - d_basis).days > 14:
                    is_stale = True
            except ValueError:
                pass
        summary = {
            "as_of": date_basis,
            "checked_at": checked_at,
            "last_success_at": last_succ,
            "source_health": src_health,
            "consecutive_failures": consec_fail,
            "downstream_status": down_st,
            "is_stale": is_stale,
            "notice_zh": (
                f"数据截止至 {date_basis}（上游源暂未更新）"
                if is_stale
                else f"数据观察截止至 {date_basis}"
            ),
        }
    return summary

def _compute_refresh_digests(
    source: Any,
    history: Sequence[Any],
    previous: Path,
    revocations: Sequence[Mapping[str, Any]],
    deletions: Sequence[Mapping[str, Any]],
    contract_admission: Mapping[str, Any],
) -> tuple[str, str, str]:
    """Compute separated business_content_digest, control_operations_digest, and admission_digest."""
    skip_business = set(OPERATIONAL_METADATA_FILES) | set(CONTROLS) | {
        "manifest.json",
        "shard_manifest.json",
        "collector_shard_manifest.json",
        ".identity-links.lock",
        "identity_unmerge_ledger.jsonl",
        "shared_core.tar.gz",
    }
    upstream_business_hashes: Dict[str, str] = {}
    for item_idx, item in enumerate([*history, source]):
        item_files = item.expanded_files() if hasattr(item, "expanded_files") else getattr(item, "files", {})
        prefix = f"h{item_idx}:" if item is not source else "src:"
        for name, blob in sorted(item_files.items()):
            if name in skip_business or Path(name).name in skip_business:
                continue
            upstream_business_hashes[f"{prefix}{name}"] = hashlib.sha256(blob).hexdigest()

    # Include unmerge rows + revocations + deletions + coverage_scope across BOTH history and source
    control_file_names = set(CONTROLS) | {"identity_unmerge_ledger.jsonl"}
    item_control_file_hashes: Dict[str, str] = {}
    unmerge_records: List[Any] = []
    for cand in (previous / "staging" / "identity_unmerge_ledger.jsonl",):
        if cand.is_file():
            unmerge_records.extend(jsonl_rows(cand.read_bytes()))
    for item_idx, item in enumerate([*history, source]):
        item_files = item.expanded_files() if hasattr(item, "expanded_files") else getattr(item, "files", {})
        prefix = f"h{item_idx}:" if item is not source else "src:"
        for name, blob in sorted(item_files.items()):
            fname = Path(name).name
            if fname in control_file_names:
                item_control_file_hashes[f"{prefix}{name}"] = hashlib.sha256(blob).hexdigest()
            if fname == "identity_unmerge_ledger.jsonl":
                unmerge_records.extend(jsonl_rows(blob))
            elif fname == "identity_links.jsonl":
                unmerge_rows_in_links = []
                for r in jsonl_rows(blob):
                    if isinstance(r, Mapping) and (r.get("status") in ("UNMERGED", "REVOKED") or "operated_at" in r):
                        unmerge_records.append(r)
                        unmerge_rows_in_links.append(evidence_row_fingerprint(r))
                if unmerge_rows_in_links:
                    item_control_file_hashes[f"{prefix}{name}#unmerge"] = tree_hash(sorted(unmerge_rows_in_links))

    expanded_src = source.expanded_files() if hasattr(source, "expanded_files") else getattr(source, "files", {})
    control_payload = {
        "revocations": sorted(
            (dict(r) for r in revocations if isinstance(r, Mapping)),
            key=lambda x: str(x.get("operation_id") or ""),
        ),
        "deletions": sorted(
            (dict(d) for d in deletions if isinstance(d, Mapping)),
            key=lambda x: str(x.get("operation_id") or ""),
        ),
        "unmerge_fingerprints": sorted({
            evidence_row_fingerprint(r) for r in unmerge_records if isinstance(r, Mapping)
        }),
        "item_control_file_hashes": item_control_file_hashes,
        "source_revocations_sha": (
            hashlib.sha256(expanded_src["public_rights_revocations.jsonl"]).hexdigest()
            if "public_rights_revocations.jsonl" in expanded_src else None
        ),
        "source_deletions_sha": (
            hashlib.sha256(expanded_src["source_deletions.jsonl"]).hexdigest()
            if "source_deletions.jsonl" in expanded_src else None
        ),
        "source_coverage_scope_sha": (
            hashlib.sha256(expanded_src["coverage_scope.json"]).hexdigest()
            if "coverage_scope.json" in expanded_src else None
        ),
    }
    admission_family_payload = {
        "schema_family": contract_admission.get("schema_family"),
        "admitted_domains": contract_admission.get("admitted_domains"),
        "unsupported_domains": contract_admission.get("unsupported_domains"),
    }
    return (
        tree_hash(upstream_business_hashes),
        tree_hash(control_payload),
        tree_hash(admission_family_payload),
    )


def _compute_operational_freshness_digest(source: Any) -> tuple[bool, str]:
    dc_doc, runs_rows = _parse_domain_coverage_and_runs(source)
    has_freshness = dc_doc is not None or bool(runs_rows)
    payload = {
        "has_freshness": has_freshness,
        "domain_coverage": dc_doc.get("freshness") if isinstance(dc_doc, Mapping) else None,
        "last_run": runs_rows[-1] if runs_rows else None,
    }
    return has_freshness, tree_hash(payload)


def _can_short_circuit_noop(
    previous: Path,
    source: Any,
    history: Sequence[Any],
    business_digest: str,
    control_digest: str,
    admission_digest: str,
    has_upstream_freshness: bool,
    operational_freshness_digest: str,
    reference_year: int,
    local_archive_viewer: bool,
    counter_baselines: Optional[Mapping[str, int]],
    enforce_production_floors: bool,
    reject_synthetic_stubs: bool = True,
    history_snapshot_dir: Optional[Path | str] = None,
    cbanet_snapshot_dir: Optional[Path | str] = None,
    fiba_snapshot_dir: Optional[Path | str] = None,
    tactical_snapshot_dir: Optional[Path | str] = None,
) -> bool:
    """Return True iff only upstream freshness heartbeat advanced while business/control/admission unchanged."""
    if not previous.is_dir() or not has_upstream_freshness:
        return False
    try:
        prior_receipt = _read_json_if_exists(previous / RECEIPT, {})
    except (OSError, ValueError):
        return False
    if not isinstance(prior_receipt, Mapping):
        return False
    if (prior_receipt.get("replacement") or {}).get("stage") != "CONFIRMED":
        return False
    if prior_receipt.get("operational_freshness_digest") == operational_freshness_digest:
        return False
    if prior_receipt.get("business_content_digest") != business_digest:
        return False
    if prior_receipt.get("control_operations_digest") != control_digest:
        return False
    if prior_receipt.get("contract_admission_digest") != admission_digest:
        return False
    if prior_receipt.get("reference_year") != reference_year:
        return False
    if bool(prior_receipt.get("local_archive_viewer", True)) != bool(local_archive_viewer):
        return False

    from .. import __version__ as _cur_eng_noop
    from .materialized_views import (
        MATERIALIZED_VIEWS_FILENAME as _MV_FNAME,
        MATERIALIZED_VIEWS_IMPL_VERSION as _MV_IMPL,
        MATERIALIZED_VIEWS_SCHEMA as _MV_SCHEMA,
    )

    if not (isinstance(prior_receipt.get("engine_version"), str) and prior_receipt.get("engine_version") == _cur_eng_noop):
        return False
    if not (isinstance(prior_receipt.get("materialized_views_impl_version"), str) and prior_receipt.get("materialized_views_impl_version") == _MV_IMPL):
        return False
    from .cbanet_multi_mount import cbanet_mount_matches_published, probe_approved_cbanet_mount
    from .historical_mount_bridge import probe_approved_history_mount

    _hm_noop = probe_approved_history_mount(getattr(source, "path", None), history_snapshot_dir=history_snapshot_dir)
    if bool(prior_receipt.get("historical_archive_mounted", False)) != bool(_hm_noop["historical_archive_mounted"]):
        return False
    if str(prior_receipt.get("history_manifest_sha256") or "") != str(_hm_noop.get("history_manifest_sha256") or ""):
        return False
    _cm_noop = probe_approved_cbanet_mount(getattr(source, "path", None), cbanet_snapshot_dir=cbanet_snapshot_dir)
    from .fiba_national_mount import fiba_mount_matches_published as _fiba_match_noop, probe_approved_fiba_mount as _probe_fiba_noop
    if not _fiba_match_noop(prior_receipt, _probe_fiba_noop(getattr(source, "path", None), fiba_snapshot_dir=fiba_snapshot_dir)):
        return False
    from .cbamatch_tactical_mount import (
        probe_approved_tactical_mount as _probe_tact_noop,
        tactical_mount_matches_published as _tact_match_noop,
    )
    if not _tact_match_noop(prior_receipt, _probe_tact_noop(getattr(source, "path", None), tactical_snapshot_dir=tactical_snapshot_dir)):
        return False
    prev_mv_p = previous / "staging" / _MV_FNAME
    if not (prev_mv_p.is_file() and not prev_mv_p.is_symlink()):
        return False
    try:
        prev_mv_doc = _read_json_if_exists(prev_mv_p, {})
    except (OSError, ValueError):
        return False
    if (
        not isinstance(prev_mv_doc, Mapping)
        or not isinstance(prev_mv_doc.get("schema"), str)
        or prev_mv_doc.get("schema") != _MV_SCHEMA
        or not isinstance(prev_mv_doc.get("impl_version"), str)
        or prev_mv_doc.get("impl_version") != _MV_IMPL
    ):
        return False
    if not cbanet_mount_matches_published(prior_receipt, _cm_noop, prev_output_dir=previous, prev_mv_doc=prev_mv_doc):
        return False

    # Security non-bypass: never short-circuit if source OR history carries control/unmerge files (at any path).
    blocking_ctrl = {"public_rights_revocations.jsonl", "source_deletions.jsonl", "identity_unmerge_ledger.jsonl"}
    for item in [*history, source]:
        item_files = item.expanded_files() if hasattr(item, "expanded_files") else getattr(item, "files", {})
        for name, blob in item_files.items():
            fname = Path(name).name
            if fname in blocking_ctrl and blob.strip():
                return False
            if fname == "identity_links.jsonl":
                for r in jsonl_rows(blob):
                    if isinstance(r, Mapping) and (r.get("status") in ("UNMERGED", "REVOKED") or "operated_at" in r):
                        return False
    if history and not prior_receipt.get("control_operations_digest"):
        return False

    required_paths = (
        previous / "published_projection_view.json",
        previous / "shards" / "shard_manifest.json",
        previous / "public_site",
        previous / "staging" / "operational_checkpoint.json",
        previous / "semantic_invariant_report.json",
        previous / INVENTORY,
        previous / "content_diff.json",
    )
    if not all(p.exists() for p in required_paths):
        return False

    if reject_synthetic_stubs and prior_receipt.get("reject_synthetic_stubs") is False:
        return False
    if enforce_production_floors and not bool(prior_receipt.get("enforce_production_floors")):
        return False

    if counter_baselines or enforce_production_floors:
        from ..semantic_invariants import PRODUCTION_COUNTER_BASELINES

        prev_inv = _read_json_if_exists(previous / "semantic_invariant_report.json", {})
        if (
            not isinstance(prev_inv, Mapping)
            or prev_inv.get("passed") is not True
            or int(prev_inv.get("total_violations") or 0) != 0
            or bool(prev_inv.get("counter_lock_failures"))
        ):
            return False
        prev_metrics = prev_inv.get("counter_metrics") or {}
        required_baselines: Dict[str, int] = {}
        if enforce_production_floors:
            for k, v in PRODUCTION_COUNTER_BASELINES.items():
                required_baselines[k] = max(required_baselines.get(k, 0), int(v))
            required_baselines["enabled_invariants"] = max(required_baselines.get("enabled_invariants", 0), 16)
            required_baselines["html_recent_games_persons"] = max(required_baselines.get("html_recent_games_persons", 0), 15)
            required_baselines["mcp_public_game_logs_persons"] = max(required_baselines.get("mcp_public_game_logs_persons", 0), 15)
        if counter_baselines:
            for k, v in counter_baselines.items():
                if isinstance(v, int):
                    required_baselines[k] = max(required_baselines.get(k, 0), v)
        for k, v in required_baselines.items():
            if int(prev_metrics.get(k, 0)) < v:
                return False
    return True


def _apply_noop_heartbeat_short_circuit(
    source: Any,
    history: Sequence[Any],
    previous: Path,
    out: Path,
    *,
    attestation_key: bytes,
    reject_synthetic_stubs: bool,
    build_single_bundle: bool,
    reference_year: int,
    local_archive_viewer: bool,
    public_rights_generation: Any,
    contract_admission: Mapping[str, Any],
    business_digest: str,
    control_digest: str,
    admission_digest: str,
    operational_freshness_digest: str,
    refresh_start_monotonic: Optional[float] = None,
) -> tuple[dict, list, dict]:
    """Reuse verified HTML/projection outputs while advancing operational freshness & checkpoint."""
    import time as _time_noop

    _t0_noop = _time_noop.monotonic()
    prior_receipt = _read_json_if_exists(previous / RECEIPT, {})
    for child in sorted(previous.iterdir()):
        if child.name == RECEIPT:
            continue
        dest = out / child.name
        if child.is_dir():
            shutil.copytree(child, dest, dirs_exist_ok=True)
        elif child.is_file():
            shutil.copy2(child, dest)

    staging = out / "staging"
    shards_dir = out / "shards"
    public_site_root = out / "public_site"
    cards_dir = out / "cards"

    checkpoint = _read_json_if_exists(staging / "operational_checkpoint.json", {})
    observed_until = _resolve_authoritative_observed_until(source, history, staging, checkpoint)
    freshness_summary = _compute_freshness_summary(source, observed_until)
    effective_as_of = str(freshness_summary.get("as_of") or observed_until)

    # Update operational_checkpoint.json
    cp_doc = dict(checkpoint) if isinstance(checkpoint, Mapping) else {}
    expanded_src = source.expanded_files() if hasattr(source, "expanded_files") else getattr(source, "files", {})
    if "operational_checkpoint.json" in expanded_src:
        try:
            src_cp = json.loads(expanded_src["operational_checkpoint.json"].decode("utf-8"))
            if isinstance(src_cp, Mapping):
                cp_doc.update(src_cp)
        except (ValueError, UnicodeDecodeError):
            pass
    cp_doc["observed_until"] = effective_as_of
    cp_doc["freshness"] = freshness_summary
    cp_doc.pop("stage_timings_ms", None)
    write_json(staging / "operational_checkpoint.json", cp_doc)

    # Update published_projection_view.json freshness & as_of
    updated_ppv: Optional[Dict[str, Any]] = None
    for ppv_path in (out / "published_projection_view.json", staging / "published_projection_view.json"):
        ppv_doc = _read_json_if_exists(ppv_path, {})
        if isinstance(ppv_doc, dict) and ppv_doc:
            ppv_doc["as_of"] = effective_as_of
            ppv_doc["freshness"] = freshness_summary
            write_json(ppv_path, ppv_doc)
            if updated_ppv is None:
                updated_ppv = ppv_doc

    # Refresh shards & single bundle so KnowledgeDataset.from_sharded_dir sees updated checkpoint/freshness
    build_sharded_bundle(
        staging,
        shards_dir,
        reject_synthetic_stubs=reject_synthetic_stubs,
        attestation_key=attestation_key,
        public_rights_generation=public_rights_generation,
        public_projection_view=updated_ppv,
    )
    if (out / "runtime_index.sqlite3").is_file():
        from ..club_sharding import _attestation
        sq_sha = hashlib.sha256((out / "runtime_index.sqlite3").read_bytes()).hexdigest()
        man_p = shards_dir / "shard_manifest.json"
        man_doc = json.loads(man_p.read_text(encoding="utf-8"))
        man_doc["runtime_index_sha256"] = sq_sha
        man_doc["runtime_index_relpath"] = "../runtime_index.sqlite3"
        man_doc.pop("engine_attestation", None)
        if attestation_key is not None:
            man_doc["engine_attestation"] = _attestation(man_doc, attestation_key)
        atomic(man_p, (json.dumps(man_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    single_sha: Optional[str] = None
    if build_single_bundle:
        single_sha = _write_single_bundle_tarball(staging, out / "instance_bundle.tar.gz")

    tier_checks = _audit_shard_projections(shards_dir, attestation_key)
    dispositions_doc = _read_json_if_exists(out / "content_diff.json", {})
    dispositions = list(dispositions_doc.get("records") or ()) if isinstance(dispositions_doc, Mapping) else []

    os.chmod(out, 0o751)
    for priv_dir in (staging, shards_dir, cards_dir):
        if priv_dir.is_dir():
            os.chmod(priv_dir, 0o700)
    if public_site_root.is_dir():
        os.chmod(public_site_root, 0o755)
        for p in public_site_root.rglob("*"):
            if p.is_dir():
                os.chmod(p, 0o755)
            elif p.is_file():
                os.chmod(p, 0o644)

    _now_noop = _time_noop.monotonic()
    _noop_ms = max(0, int(round((_now_noop - _t0_noop) * 1000)))
    _t0_total = refresh_start_monotonic if refresh_start_monotonic is not None else _t0_noop
    _total_noop_ms = max(_noop_ms, int(round((_now_noop - _t0_total) * 1000)))
    _noop_timings = {"noop_short_circuit_ms": _noop_ms, "total_ms": _total_noop_ms}
    cp_doc["materialized_views_reused"] = True
    cp_doc["stage_timings_ms"] = dict(_noop_timings)
    write_json(staging / "operational_checkpoint.json", cp_doc)

    import_stages = {
        "SAVED_RAW": {
            "status": "PASSED",
            "passed": True,
            "manifest_sha256": source.manifest_sha,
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
            "semantic_invariants_passed": bool(prior_receipt.get("semantic_invariants_passed", True)),
            "total_violations": int(prior_receipt.get("semantic_invariant_violations") or 0),
            "noop_business_short_circuit": True,
            "materialized_views_reused": True,
            "stage_timings_ms": dict(_noop_timings),
        },
        "ACTIVATED": {
            "status": "PENDING",
            "passed": False,
        },
    }
    from .. import __version__ as _pkg_ver_noop

    from .materialized_views import classify_refresh_kind

    _raw_noop_rel = str(cp_doc.get("release_id") or prior_receipt.get("release_id") or "").strip()
    _eff_noop_rel = _raw_noop_rel if (_raw_noop_rel and _raw_noop_rel.lower() != "unknown") else f"v{_pkg_ver_noop}"
    _noop_kind_meta = classify_refresh_kind(
        previous if previous.is_dir() else None, current_engine_version=_pkg_ver_noop, total_ms=_total_noop_ms,
    )
    _noop_cbanet_mounted = bool(prior_receipt.get("cbanet_archive_mounted", False))
    _noop_cbanet_db = prior_receipt.get("cbanet_db_path") if _noop_cbanet_mounted else None
    _noop_cbanet_dir = prior_receipt.get("cbanet_dir") if _noop_cbanet_mounted else None
    if _noop_cbanet_mounted and (not _noop_cbanet_db or not _noop_cbanet_dir):
        _noop_mv_ca = (_read_json_if_exists(staging / "materialized_analytics_v1.json", {}) or {}).get("cbanet_archive") or {}
        if isinstance(_noop_mv_ca, Mapping):
            _noop_cbanet_db = _noop_cbanet_db or _noop_mv_ca.get("cbanet_db_path")
            _noop_cbanet_dir = _noop_cbanet_dir or _noop_mv_ca.get("cbanet_dir")
    receipt = {
        **_noop_kind_meta,
        "release_id": _eff_noop_rel,
        "observed_until": effective_as_of,
        "copied_files": int(prior_receipt.get("copied_files") or 0),
        "story_count": int(prior_receipt.get("story_count") or 0),
        "season_stats_count": int(prior_receipt.get("season_stats_count") or 0),
        "game_logs_count": int(prior_receipt.get("game_logs_count") or 0),
        "clubs": list(prior_receipt.get("clubs") or ()),
        "shard_manifest_sha256": hashlib.sha256((shards_dir / "shard_manifest.json").read_bytes()).hexdigest(),
        "single_bundle_sha256": single_sha,
        "audit_passed": True,
        "audits": prior_receipt.get("audits") or {},
        "semantic_invariants_passed": bool(prior_receipt.get("semantic_invariants_passed", True)),
        "semantic_invariant_violations": int(prior_receipt.get("semantic_invariant_violations") or 0),
        "unresolved_person_queries": list(prior_receipt.get("unresolved_person_queries") or ()),
        "reference_year": reference_year,
        "local_archive_viewer": local_archive_viewer,
        "enforce_production_floors": bool(prior_receipt.get("enforce_production_floors")),
        "reject_synthetic_stubs": bool(reject_synthetic_stubs),
        "noop_business_short_circuit": True,
        "materialized_views_reused": True,
        "historical_archive_mounted": bool(prior_receipt.get("historical_archive_mounted", False)),
        "history_manifest_sha256": prior_receipt.get("history_manifest_sha256"),
        "cbanet_archive_mounted": _noop_cbanet_mounted,
        "cbanet_manifest_sha256": prior_receipt.get("cbanet_manifest_sha256") if _noop_cbanet_mounted else None,
        "cbanet_db_path": _noop_cbanet_db,
        "cbanet_dir": _noop_cbanet_dir,
        "cbanet_subsystem_match_counts": dict(prior_receipt.get("cbanet_subsystem_match_counts") or {}),
        "cbanet_cross_person_trajectory_count": int(prior_receipt.get("cbanet_cross_person_trajectory_count") or 0),
        "fan_pulse_count": int(prior_receipt.get("fan_pulse_count") or 0),
        "fiba_archive_mounted": bool(prior_receipt.get("fiba_archive_mounted", False)),
        "fiba_manifest_sha256": prior_receipt.get("fiba_manifest_sha256") if prior_receipt.get("fiba_archive_mounted") else None,
        "fiba_db_path": prior_receipt.get("fiba_db_path") if prior_receipt.get("fiba_archive_mounted") else None,
        "fiba_dir": prior_receipt.get("fiba_dir") if prior_receipt.get("fiba_archive_mounted") else None,
        "tactical_archive_mounted": bool(prior_receipt.get("tactical_archive_mounted", False)),
        "tactical_manifest_sha256": prior_receipt.get("tactical_manifest_sha256") if prior_receipt.get("tactical_archive_mounted") else None,
        "tactical_db_path": prior_receipt.get("tactical_db_path") if prior_receipt.get("tactical_archive_mounted") else None,
        "tactical_dir": prior_receipt.get("tactical_dir") if prior_receipt.get("tactical_archive_mounted") else None,
        "tactical_match_count": int(prior_receipt.get("tactical_match_count") or 0) if prior_receipt.get("tactical_archive_mounted") else 0,
        "career_calibration_ledger_sha256": prior_receipt.get("career_calibration_ledger_sha256"),
        "career_calibration_entry_count": int(prior_receipt.get("career_calibration_entry_count") or 0),
        "stage_timings_ms": dict(_noop_timings),
        "business_content_digest": business_digest,
        "control_operations_digest": control_digest,
        "contract_admission_digest": admission_digest,
        "operational_freshness_digest": operational_freshness_digest,
        "unsupported_domains": list(contract_admission.get("unsupported_domains") or ()),
        "import_stages": import_stages,
        "changes_ledger_prior_generation_id": prior_receipt.get("changes_ledger_prior_generation_id"),
    }
    if source.manifest_sha is not None:
        receipt["source_manifest_sha256"] = source.manifest_sha
    return receipt, dispositions, tier_checks
