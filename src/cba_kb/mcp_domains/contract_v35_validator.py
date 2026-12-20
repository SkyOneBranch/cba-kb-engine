"""Wire Contract v3.5.0 validator (REQ-290 / Phase 3 Stage 4.5)."""
from __future__ import annotations

from typing import Any, List, Mapping


def validate_cross_repo_contract_v3_5(contract: Mapping[str, Any]) -> List[str]:
    """Validate Wire Contract v3.5.0 (REQ-290 / Phase 3 Stage 4.5)."""
    errors: List[str] = []
    if not isinstance(contract, Mapping):
        return ["contract must be a JSON object"]
    if contract.get("schema") != "cba-kb.cross-repo-contract.v3.5":
        errors.append("schema must be cba-kb.cross-repo-contract.v3.5")
    if contract.get("contract_version") != "3.5.0":
        errors.append("contract_version must be 3.5.0")
    if contract.get("backward_compatible_with") != ["3.4.0", "3.3.0", "3.2.0", "3.1.0", "3.0.0"]:
        errors.append("backward_compatible_with mismatch")
    if contract.get("transport") != "immutable_snapshot_and_one_way_jsonl":
        errors.append("transport mismatch")
    if contract.get("official_pbp_status") != "UNAVAILABLE_404_SEALED":
        errors.append("official_pbp_status mismatch")
    mv = contract.get("min_versions")
    if (
        not isinstance(mv, Mapping)
        or mv.get("cba-kb-collector") != "1.3.0"
        or mv.get("cba-kb-engine") != "2.9.0"
        or mv.get("cba-kb-research-agent") != "0.7.0"
    ):
        errors.append("min_versions mismatch")
    cg = contract.get("collector_v3_5_guarantees")
    if not isinstance(cg, Mapping):
        errors.append("collector_v3_5_guarantees must be a JSON object")
    else:
        for bk in (
            "career_season_totals_resumable_backfill",
            "persistent_unresolved_debut_queue",
            "source_health_exposes_unresolved_debut_uids",
            "dead_rsshub_weibo_isolated",
            "attributed_quotes_extraction_hardened",
            "boxscore_team_score_conservation_checked",
            "instance_state_index_isolation",
        ):
            if cg.get(bk) is not True:
                errors.append(f"collector_v3_5_guarantees.{bk} must be True")
        if cg.get("career_season_totals_fields") != [
            "points_total", "rebounds_total", "assists_total", "steals_total", "blocks_total",
            "fgm_total", "fga_total", "tpm_total", "tpa_total", "ftm_total", "fta_total",
        ]:
            errors.append("career_season_totals_fields mismatch")
    ec = contract.get("engine_mcp_contract_v3_5")
    if not isinstance(ec, Mapping):
        errors.append("engine_mcp_contract_v3_5 must be a JSON object")
    else:
        if ec.get("mcp_tools_count") != 15 or isinstance(ec.get("mcp_tools_count"), bool):
            errors.append("engine_mcp_contract_v3_5.mcp_tools_count must be 15")
        if ec.get("server_info_matches_package_version") is not True:
            errors.append("server_info_matches_package_version must be True")
        if ec.get("query_stats_and_games_modes") != [
            "season_stats", "game_logs", "matches", "standings", "daily_slate", "team_leaders",
        ]:
            errors.append("query_stats_and_games_modes mismatch")
        if ec.get("matches_schedule_scopes") != ["all", "upcoming", "completed"]:
            errors.append("matches_schedule_scopes mismatch")
        if ec.get("team_leaders_active_roster_only_default") is not True:
            errors.append("team_leaders_active_roster_only_default must be True")
        if ec.get("materialized_hot_views") != ["team_profile", "player_form", "team_leaders", "daily_slate"]:
            errors.append("materialized_hot_views mismatch")
        if ec.get("game_dossier_team_totals_rebound_splits") != ["oreb", "dreb"]:
            errors.append("game_dossier_team_totals_rebound_splits mismatch")
        if ec.get("pregame_baseline_atomic_fact_units") is not True:
            errors.append("pregame_baseline_atomic_fact_units must be True")
        if ec.get("sqlite_and_invariants_substage_timings") != ["shards_pack_ms", "sqlite_build_ms", "invariants_ms"]:
            errors.append("sqlite_and_invariants_substage_timings mismatch")
    ac = contract.get("agent_mcp_contract_v1_3")
    if not isinstance(ac, Mapping):
        errors.append("agent_mcp_contract_v1_3 must be a JSON object")
    else:
        if ac.get("agent_mcp_tools_count") != 5 or isinstance(ac.get("agent_mcp_tools_count"), bool):
            errors.append("agent_mcp_tools_count must be 5")
        if ac.get("dual_briefing_consumers") != ["hosted_research_agent", "muse_client"]:
            errors.append("dual_briefing_consumers mismatch")
        if ac.get("dingtalk_ws_keepalive_mode") != "IN_PLACE_RFC6455_PING_WITH_WRITE_LOCK":
            errors.append("dingtalk_ws_keepalive_mode mismatch")
        if ac.get("dingtalk_nl_qa_execution") != "ASYNC_BOUNDED_THREADPOOL_WITH_MSGID_DEDUP":
            errors.append("dingtalk_nl_qa_execution mismatch")
        if ac.get("non_whitelisted_group_notice_cooldown_hours") != 24:
            errors.append("non_whitelisted_group_notice_cooldown_hours must be 24")
        if ac.get("nl_qa_routing_mode") != "CONTROLLED_15_TOOL_CALLING_MAX_5_HOPS":
            errors.append("nl_qa_routing_mode mismatch")
        if ac.get("nl_qa_golden_eval_min_cases") != 25:
            errors.append("nl_qa_golden_eval_min_cases must be 25")
        if ac.get("completeness_gate_checks_finish_reason") is not True:
            errors.append("completeness_gate_checks_finish_reason must be True")
        if ac.get("audit_outbox_media_quote_timestamp_exempt") is not True:
            errors.append("audit_outbox_media_quote_timestamp_exempt must be True")
        if ac.get("anti_self_ingestion_markers") != ["DERIVED_BRIEFING_DO_NOT_INGEST", "cba_kb_generated_briefing"]:
            errors.append("anti_self_ingestion_markers mismatch")
    return errors
