"""Wire Contract v3.6.0 validator (REQ-291 / Phase 3 Stage 5)."""
from __future__ import annotations

from typing import Any, List, Mapping

REQUIRED_DOMAINS_V3_6 = [
    "match_results",
    "game_logs",
    "domestic_registration",
    "foreign_registration",
    "official_announcements",
    "content_envelopes",
    "career_stats",
    "injury_availability_events",
]
REQUIRED_ENTRY_KEYS_V3_6 = [
    "status",
    "observed_until",
    "last_succeeded_batch_id",
    "source_provider",
    "degraded_reason",
]
ALLOWED_STATUSES_V3_6 = [
    "HEALTHY",
    "DEGRADED_STALE",
    "FAILED",
    "PENDING_BACKFILL",
]
ALLOWED_PROVIDERS_V3_6 = [
    "cbaleague_official",
    "sina_cba_db",
    "tier_ab_media",
    "mixed_verified",
]


def validate_cross_repo_contract_v3_6(contract: Mapping[str, Any]) -> List[str]:
    """Validate Wire Contract v3.6.0 (REQ-291 / Phase 3 Stage 5)."""
    errors: List[str] = []
    if not isinstance(contract, Mapping):
        return ["contract must be a JSON object"]
    if contract.get("schema") != "cba-kb.cross-repo-contract.v3.6":
        errors.append("schema must be cba-kb.cross-repo-contract.v3.6")
    if contract.get("contract_version") != "3.6.0":
        errors.append("contract_version must be 3.6.0")
    if contract.get("backward_compatible_with") != [
        "3.5.0", "3.4.0", "3.3.0", "3.2.0", "3.1.0", "3.0.0",
    ]:
        errors.append("backward_compatible_with mismatch")
    if contract.get("transport") != "immutable_snapshot_and_one_way_jsonl":
        errors.append("transport mismatch")
    if contract.get("official_pbp_status") != "UNAVAILABLE_404_SEALED":
        errors.append("official_pbp_status mismatch")

    mv = contract.get("min_versions")
    if (
        not isinstance(mv, Mapping)
        or mv.get("cba-kb-collector") != "1.3.2"
        or mv.get("cba-kb-engine") != "2.9.1"
        or mv.get("cba-kb-research-agent") != "0.7.1"
    ):
        errors.append("min_versions mismatch")

    df = contract.get("domain_freshness_v3_6_schema")
    if not isinstance(df, Mapping):
        errors.append("domain_freshness_v3_6_schema must be a JSON object")
    else:
        if df.get("required_domains") != REQUIRED_DOMAINS_V3_6:
            errors.append("domain_freshness_v3_6_schema.required_domains mismatch")
        if df.get("domain_entry_required_keys") != REQUIRED_ENTRY_KEYS_V3_6:
            errors.append("domain_freshness_v3_6_schema.domain_entry_required_keys mismatch")
        if df.get("allowed_statuses") != ALLOWED_STATUSES_V3_6:
            errors.append("domain_freshness_v3_6_schema.allowed_statuses mismatch")
        if df.get("allowed_source_providers") != ALLOWED_PROVIDERS_V3_6:
            errors.append("domain_freshness_v3_6_schema.allowed_source_providers mismatch")
        if df.get("forbid_false_global_healthy_on_partial_5xx") is not True:
            errors.append("forbid_false_global_healthy_on_partial_5xx must be True")

    er = contract.get("envelope_reconciliation_v3_6_schema")
    if not isinstance(er, Mapping):
        errors.append("envelope_reconciliation_v3_6_schema must be a JSON object")
    else:
        if er.get("filename") != "envelope_reconciliation.json":
            errors.append("envelope_reconciliation_v3_6_schema.filename mismatch")
        if er.get("required_counts") != [
            "raw_ingested_count",
            "inherited_historical_count",
            "deduplicated_dropped_count",
            "quality_or_dead_source_quarantined_count",
            "revoked_or_expired_count",
            "approved_snapshot_count",
        ]:
            errors.append("envelope_reconciliation_v3_6_schema.required_counts mismatch")
        expected_invariant = (
            "raw_ingested_count + inherited_historical_count "
            "- deduplicated_dropped_count "
            "- quality_or_dead_source_quarantined_count "
            "- revoked_or_expired_count == approved_snapshot_count"
        )
        if er.get("invariant") != expected_invariant:
            errors.append("envelope_reconciliation_v3_6_schema.invariant mismatch")

    ec = contract.get("engine_mcp_contract_v3_6")
    if not isinstance(ec, Mapping):
        errors.append("engine_mcp_contract_v3_6 must be a JSON object")
    else:
        if ec.get("mcp_tools_count") != 15 or isinstance(ec.get("mcp_tools_count"), bool):
            errors.append("engine_mcp_contract_v3_6.mcp_tools_count must be 15")
        if ec.get("server_info_matches_package_version") is not True:
            errors.append("server_info_matches_package_version must be True")
        pg = ec.get("resolve_entity_param_governance")
        if not isinstance(pg, Mapping):
            errors.append("resolve_entity_param_governance must be a JSON object")
        else:
            if pg.get("alias_keys_to_query") != [
                "name", "person_name", "player_name", "club_name", "team_name",
            ]:
                errors.append("alias_keys_to_query mismatch")
            if pg.get("preserved_disambiguation_keys") != [
                "club", "team", "organization_id", "season",
            ]:
                errors.append("preserved_disambiguation_keys mismatch")
            if pg.get("unknown_filter_behavior") != "STRUCTURED_UNSUPPORTED_PARAMETER_ERROR":
                errors.append("unknown_filter_behavior mismatch")
            if pg.get("forbid_silent_disambiguation_drop") is not True:
                errors.append("forbid_silent_disambiguation_drop must be True")
        if ec.get("unanchored_player_isolation_granularity") != "PER_GAME_QUARANTINE_PRESERVING_INV_CONSERVATION":
            errors.append("unanchored_player_isolation_granularity mismatch")
        slo_s = ec.get("refresh_slo_ceiling_seconds")
        if slo_s != 240 or isinstance(slo_s, bool):
            errors.append("refresh_slo_ceiling_seconds must be 240")

    ac = contract.get("agent_mcp_contract_v1_3")
    if not isinstance(ac, Mapping):
        errors.append("agent_mcp_contract_v1_3 must be a JSON object")
    else:
        if ac.get("agent_mcp_tools_count") != 5 or isinstance(ac.get("agent_mcp_tools_count"), bool):
            errors.append("agent_mcp_tools_count must be 5")
        if ac.get("supported_audiences") != ["owner", "club_scout", "club_media", "public"]:
            errors.append("supported_audiences mismatch")
        if ac.get("entrypoints") != ["cli", "agent_mcp", "dingtalk_stream"]:
            errors.append("entrypoints mismatch")
        if ac.get("briefing_generation_readiness_gate") is not True:
            errors.append("briefing_generation_readiness_gate must be True")
        if ac.get("per_domain_cutoff_watermark_required") is not True:
            errors.append("per_domain_cutoff_watermark_required must be True")
        if ac.get("delivery_lifecycle_stages") != [
            "SHOULD_BRIEF", "DATA_READY", "DRAFT_BUILT", "VERIFIED",
            "SUBMITTED", "CHANNEL_ACKED", "ADOPTED",
        ]:
            errors.append("delivery_lifecycle_stages mismatch")
        if ac.get("anti_self_ingestion_markers") != [
            "DERIVED_BRIEFING_DO_NOT_INGEST", "cba_kb_generated_briefing",
        ]:
            errors.append("anti_self_ingestion_markers mismatch")
    return errors
