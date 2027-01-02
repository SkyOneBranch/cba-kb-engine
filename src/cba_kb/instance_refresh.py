"""Thin compatibility facade for Data Plane instance refresh (REQ-269 M1).

Delegates implementation to ``cba_kb.refresh_stages`` while preserving all
historical module-level exports and dynamic ``_build_refresh_output`` lookup so
``monkeypatch.setattr(instance_refresh, "_build_refresh_output", ...)`` works.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from .common import publish_directory
from .refresh_stages.anchoring import (
    _anchor_ten_year_registrations,
    _legacy_registration,
    _merge_evidence_refs,
    _normalize_role_tenures,
    _parse_season_years,
    _tenure_key,
)
from .refresh_stages.audits_and_gates import (
    _FORBIDDEN_MEDIA_EXTS,
    _FORBIDDEN_SECRET_NAMES,
    _TRACKING_PATTERNS,
    _audit_shard_projections,
    _discover_configured_clubs,
    _load_table_rows,
    _old_business,
    _read_json_if_exists,
    _refresh_candidate_inputs,
    _run_deterministic_audits,
    _run_wiki_ratchet_gates,
    _should_skip_source_rel,
    _write_single_bundle_tarball,
    public_refresh_error,
    validate_profile_config,
)
from .refresh_stages.freshness_and_noop import (
    _apply_noop_heartbeat_short_circuit,
    _can_short_circuit_noop,
    _compute_freshness_summary,
    _compute_operational_freshness_digest,
    _compute_refresh_digests,
    _extract_iso_date,
    _is_valid_ledger_dir,
    _parse_domain_coverage_and_runs,
    _parse_iso_epoch,
    _resolve_authoritative_observed_until,
    _resolve_ledger_previous_dir,
)
from .refresh_stages.pipeline import _build_refresh_output, _run_refresh_instance_shards
from .refresh_stages.projections import (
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
from .static_site_builder import build_multi_club_public_site


def refresh_instance_shards(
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
) -> Dict[str, Any]:
    """Build, audit, and read back a complete local publication."""
    return _run_refresh_instance_shards(
        instance_dir,
        output_dir,
        history_dirs=history_dirs,
        previous_output_dir=previous_output_dir,
        reject_synthetic_stubs=reject_synthetic_stubs,
        build_single_bundle=build_single_bundle,
        reference_year=reference_year,
        local_archive_viewer=local_archive_viewer,
        counter_baselines=counter_baselines,
        enforce_production_floors=enforce_production_floors,
        profile_config=profile_config,
        attestation_key_file=attestation_key_file,
        skip_if_unchanged_batch=skip_if_unchanged_batch,
        force_rebuild=force_rebuild,
        history_snapshot_dir=history_snapshot_dir,
        cbanet_snapshot_dir=cbanet_snapshot_dir,
        fiba_snapshot_dir=fiba_snapshot_dir,
        tactical_snapshot_dir=tactical_snapshot_dir,
        _build_output_fn=_build_refresh_output,
    )


__all__ = [
    "_FORBIDDEN_MEDIA_EXTS",
    "_FORBIDDEN_SECRET_NAMES",
    "_TRACKING_PATTERNS",
    "_anchor_ten_year_registrations",
    "_append_notices",
    "_append_registration_sources",
    "_apply_collector_projection",
    "_apply_noop_heartbeat_short_circuit",
    "_apply_staff_projection",
    "_audit_shard_projections",
    "_build_refresh_output",
    "_can_short_circuit_noop",
    "_compute_freshness_summary",
    "_compute_operational_freshness_digest",
    "_compute_refresh_digests",
    "_discover_configured_clubs",
    "_extract_iso_date",
    "_is_valid_ledger_dir",
    "_legacy_registration",
    "_load_table_rows",
    "_merge_evidence_refs",
    "_normalize_role_tenures",
    "_old_business",
    "_parse_domain_coverage_and_runs",
    "_parse_iso_epoch",
    "_parse_season_years",
    "_project_stats",
    "_promote_and_cluster_stories",
    "_read_json_if_exists",
    "_refresh_candidate_inputs",
    "_resolve_authoritative_observed_until",
    "_resolve_ledger_previous_dir",
    "_run_deterministic_audits",
    "_run_wiki_ratchet_gates",
    "_should_skip_source_rel",
    "_stats_inputs",
    "_synthesize_retired_jerseys_into_honors",
    "_tenure_key",
    "_verified_notices",
    "_write_single_bundle_tarball",
    "build_multi_club_public_site",
    "public_refresh_error",
    "publish_directory",
    "refresh_instance_shards",
    "validate_profile_config",
]
