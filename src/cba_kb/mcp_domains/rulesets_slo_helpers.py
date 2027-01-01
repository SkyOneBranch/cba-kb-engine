"""Cross-repo contract v3.0..v3.4 validators (ENG-298-E1 refactor)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from ..known_time import known_instant
from .roster_and_origins import build_available_clubs_catalog
from ..mcp_auth import (
    tier_allows_internal,
    tier_allows_quote_spans,
    tier_visibility,
)
from .upstream_health import probe_upstream_collector_health

def _parse_ver_tuple(ver: Any) -> Optional[Tuple[int, ...]]:
    if not isinstance(ver, str) or not ver.strip():
        return None
    parts = [int(x) for x in re.findall(r"\d+", ver)]
    return tuple(parts) if parts else None


def validate_cross_repo_contract_v3(contract: Any) -> List[str]:
    """Stdlib validator for docs/contracts/cross_repo_contract_v3.json."""
    errors: List[str] = []
    if not isinstance(contract, Mapping):
        return ["contract must be a JSON object"]
    if str(contract.get("contract_version") or "").strip() != "3.0.0":
        errors.append("contract_version must be '3.0.0'")
    col_ver = _parse_ver_tuple(contract.get("upstream_collector_min_version"))
    if col_ver is None or col_ver < (1, 0, 3):
        errors.append("upstream_collector_min_version must be >= 1.0.3")
    eng_ver = _parse_ver_tuple(contract.get("engine_min_version"))
    if eng_ver is None or eng_ver < (2, 7, 4):
        errors.append("engine_min_version must be >= 2.7.4")

    for list_key in ("core_snapshot_members", "extended_snapshot_members"):
        val = contract.get(list_key)
        if not isinstance(val, list) or not val or not all(isinstance(x, str) and x.strip() for x in val):
            errors.append(f"{list_key} must be a non-empty list of strings")

    for obj_key in ("ruleset_versions_contract", "domain_slo_contract", "engine_output_contract"):
        if not isinstance(contract.get(obj_key), Mapping):
            errors.append(f"{obj_key} must be a JSON object")

    rs_c = contract.get("ruleset_versions_contract")
    if isinstance(rs_c, Mapping):
        req_f = set(rs_c.get("supported_fields") or ())
        for need in ("ruleset_version", "season", "is_primary_cba_ruleset", "raw_sha256", "ruleset_id"):
            if need not in req_f:
                errors.append(f"ruleset_versions_contract missing supported field {need}")

    slo_c = contract.get("domain_slo_contract")
    if isinstance(slo_c, Mapping):
        req_slo = set(slo_c.get("required_fields") or ())
        for need in ("domains", "shenzhen_orthogonal_net_7d", "slo_warnings"):
            if need not in req_slo:
                errors.append(f"domain_slo_contract missing required field {need}")

    out_c = contract.get("engine_output_contract")
    if isinstance(out_c, Mapping):
        if out_c.get("internal_overlay_filename") != "internal_overlay.tar.gz":
            errors.append("engine_output_contract.internal_overlay_filename must be 'internal_overlay.tar.gz'")
        if out_c.get("public_core_filename") != "shared_core.tar.gz":
            errors.append("engine_output_contract.public_core_filename must be 'shared_core.tar.gz'")
        tools_cnt = out_c.get("mcp_tools_count")
        if type(tools_cnt) is not int or tools_cnt != 11:
            errors.append("engine_output_contract.mcp_tools_count must be integer 11")
        excerpt_max = out_c.get("public_excerpt_max_chars")
        if type(excerpt_max) is not int or excerpt_max != 80:
            errors.append("engine_output_contract.public_excerpt_max_chars must be integer 80")
        exclusions = out_c.get("public_core_zero_byte_exclusions")
        if not isinstance(exclusions, list) or not all(isinstance(x, str) and x.strip() for x in exclusions):
            errors.append("engine_output_contract.public_core_zero_byte_exclusions must be a non-empty list of strings")
        else:
            joined_ex = " ".join(exclusions)
            for must_excl in (
                "physical_combine_metrics.jsonl",
                "evidence_chunks.jsonl",
                "content_envelopes.jsonl",
                "evidence_corpus.jsonl",
            ):
                if must_excl not in joined_ex:
                    errors.append(f"engine_output_contract.public_core_zero_byte_exclusions missing {must_excl}")
        id_metrics = out_c.get("identity_resolution_metrics")
        if not isinstance(id_metrics, list) or not all(isinstance(x, str) and x.strip() for x in id_metrics):
            errors.append("engine_output_contract.identity_resolution_metrics must be a non-empty list of strings")
        else:
            id_set = set(id_metrics)
            for req_m in (
                "minted_historical_seed_count",
                "bridged_existing_pers_count",
                "grassroots_bridged_count",
                "signing_audit_summary",
            ):
                if req_m not in id_set:
                    errors.append(f"engine_output_contract.identity_resolution_metrics missing {req_m}")

    return errors


def validate_cross_repo_contract_v3_1(contract: Any) -> List[str]:
    """Stdlib validator for docs/contracts/cross_repo_contract_v3_1.json (REQ-275 ENG-275-E5)."""
    errors: List[str] = []
    if not isinstance(contract, Mapping):
        return ["contract must be a JSON object"]
    if str(contract.get("contract_version") or "").strip() != "3.1.0":
        errors.append("contract_version must be '3.1.0'")
    col_ver = _parse_ver_tuple(contract.get("upstream_collector_min_version"))
    if col_ver is None or col_ver < (1, 0, 4):
        errors.append("upstream_collector_min_version must be >= 1.0.4")
    eng_ver = _parse_ver_tuple(contract.get("engine_min_version"))
    if eng_ver is None or eng_ver < (2, 7, 5):
        errors.append("engine_min_version must be >= 2.7.5")
    agt_ver = _parse_ver_tuple(contract.get("downstream_agent_min_version"))
    if agt_ver is None or agt_ver < (0, 3, 1):
        errors.append("downstream_agent_min_version must be >= 0.3.1")
    slo_c = contract.get("domain_slo_contract")
    if not isinstance(slo_c, Mapping):
        errors.append("domain_slo_contract must be a JSON object")
    else:
        req_slo = set(slo_c.get("required_fields") or ())
        for need in ("domains", "shenzhen_orthogonal_net_7d", "media_orthogonal_net_7d", "distinct_media_sources_7d", "slo_warnings"):
            if need not in req_slo:
                errors.append(f"domain_slo_contract missing {need}")
    wire = contract.get("wire_schema_v3_1")
    if not isinstance(wire, Mapping):
        errors.append("wire_schema_v3_1 must be a JSON object")
    else:
        if wire.get("mcp_tools_count") != 15:
            errors.append("wire_schema_v3_1.mcp_tools_count must be 15")
        if set(wire.get("new_tools") or ()) != {"get_player_form", "get_team_profile", "get_research_pack", "resolve_assertions"}:
            errors.append("wire_schema_v3_1.new_tools mismatch")
        if set(wire.get("research_pack_top_level_blocks") or ()) != {
            "entity_profile", "advanced_form", "event_timeline", "matchup_context", "orthogonal_evidence", "claims_whitelist"
        }:
            errors.append("wire_schema_v3_1.research_pack_top_level_blocks mismatch")
    sq_c = contract.get("runtime_sqlite_contract")
    if not isinstance(sq_c, Mapping) or sq_c.get("filename") != "runtime_index.sqlite3" or sq_c.get("journal_mode") != "DELETE":
        errors.append("runtime_sqlite_contract invalid")
    return errors


def validate_cross_repo_contract_v3_2(contract: Any) -> List[str]:
    """Complete stdlib validator for docs/contracts/cross_repo_contract_v3_2.json (REQ-280 ENG-280-E4)."""
    errors: List[str] = []
    if not isinstance(contract, Mapping):
        return ["contract must be a JSON object"]

    required_top_keys = {
        "schema",
        "contract_version",
        "backward_compatible_with",
        "transport",
        "min_versions",
        "official_pbp_status",
        "activated_snapshot_extensions_v3_2",
        "career_stats_v3_2_optional_fields",
        "content_envelopes_v3_2_source_kinds",
        "identity_candidate_draft_v2",
        "engine_mcp_contract_v3_2",
        "agent_mcp_contract_v1",
    }
    missing_top = sorted(required_top_keys - set(contract.keys()))
    if missing_top:
        errors.append(f"missing required top-level fields: {missing_top}")

    if str(contract.get("schema") or "").strip() != "cba-kb.cross-repo-contract.v3.2":
        errors.append("schema must be 'cba-kb.cross-repo-contract.v3.2'")
    if str(contract.get("contract_version") or "").strip() != "3.2.0":
        errors.append("contract_version must be '3.2.0'")
    if not isinstance(contract.get("backward_compatible_with"), list) or contract.get("backward_compatible_with") != ["3.1.0", "3.0.0"]:
        errors.append("backward_compatible_with must be ['3.1.0', '3.0.0']")
    if contract.get("transport") != "immutable_snapshot_and_one_way_jsonl":
        errors.append("transport must be 'immutable_snapshot_and_one_way_jsonl'")
    if contract.get("official_pbp_status") != "UNAVAILABLE_404_SEALED":
        errors.append("official_pbp_status must be 'UNAVAILABLE_404_SEALED'")

    ext_act = contract.get("activated_snapshot_extensions_v3_2")
    if not isinstance(ext_act, list) or ext_act != [
        "external_entity_ids.jsonl",
        "game_logs_by_season/<season>.jsonl",
        "roster_change_events.jsonl",
    ]:
        errors.append("activated_snapshot_extensions_v3_2 mismatch")

    env_kinds = contract.get("content_envelopes_v3_2_source_kinds")
    if not isinstance(env_kinds, list) or env_kinds != ["rss", "html_list", "json_list"]:
        errors.append("content_envelopes_v3_2_source_kinds must be ['rss', 'html_list', 'json_list']")

    min_vers = contract.get("min_versions")
    if not isinstance(min_vers, Mapping):
        errors.append("min_versions must be a JSON object")
    else:
        for repo_k, floor in (
            ("cba-kb-collector", (1, 1, 0)),
            ("cba-kb-engine", (2, 8, 0)),
            ("cba-kb-research-agent", (0, 4, 0)),
        ):
            vt = _parse_ver_tuple(min_vers.get(repo_k))
            if vt is None or vt < floor:
                errors.append(f"min_versions[{repo_k}] must be >= {'.'.join(map(str, floor))}")

    cs_opt = contract.get("career_stats_v3_2_optional_fields")
    if not isinstance(cs_opt, Mapping):
        errors.append("career_stats_v3_2_optional_fields must be a JSON object")
    else:
        if not isinstance(cs_opt.get("competition_phase"), list) or cs_opt.get("competition_phase") != ["REGULAR", "PLAYOFFS"]:
            errors.append("career_stats_v3_2_optional_fields.competition_phase invalid")
        for fld in ("rim_fgm", "rim_fga", "mid_fgm", "mid_fga", "games_started"):
            if cs_opt.get(fld) != "int | null":
                errors.append(f"career_stats_v3_2_optional_fields.{fld} must be 'int | null'")

    id_v2 = contract.get("identity_candidate_draft_v2")
    if not isinstance(id_v2, Mapping):
        errors.append("identity_candidate_draft_v2 must be a JSON object")
    else:
        if not isinstance(id_v2.get("tracks"), list) or id_v2.get("tracks") != [
            "B1_ACTIVE_BRIDGE",
            "B2_RETIRED_SINGLE_CLUB_CLUSTER",
            "B2_RETIRED_CROSS_CLUB_REVIEW",
        ]:
            errors.append("identity_candidate_draft_v2.tracks mismatch")
        if id_v2.get("auto_merged") is not False:
            errors.append("identity_candidate_draft_v2.auto_merged must be False")
        if id_v2.get("requires_human_signature") is not True:
            errors.append("identity_candidate_draft_v2.requires_human_signature must be True")

    eng_c = contract.get("engine_mcp_contract_v3_2")
    if not isinstance(eng_c, Mapping):
        errors.append("engine_mcp_contract_v3_2 must be a JSON object")
    else:
        if eng_c.get("mcp_tools_count") != 15 or isinstance(eng_c.get("mcp_tools_count"), bool):
            errors.append("engine_mcp_contract_v3_2.mcp_tools_count must be 15")
        if eng_c.get("runtime_sqlite_filename") != "runtime_index.sqlite3":
            errors.append("engine_mcp_contract_v3_2.runtime_sqlite_filename must be 'runtime_index.sqlite3'")
        if eng_c.get("runtime_sqlite_zero_wal_shm") is not True:
            errors.append("engine_mcp_contract_v3_2.runtime_sqlite_zero_wal_shm must be True")
        if not isinstance(eng_c.get("runtime_sqlite_forbidden_in_tarballs"), list) or eng_c.get("runtime_sqlite_forbidden_in_tarballs") != [
            "*.sqlite3",
            "*-wal",
            "*-shm",
        ]:
            errors.append("engine_mcp_contract_v3_2.runtime_sqlite_forbidden_in_tarballs must be ['*.sqlite3', '*-wal', '*-shm']")
        if not isinstance(eng_c.get("research_pack_v3_2_additions"), list) or eng_c.get("research_pack_v3_2_additions") != [
            "career_seasons_summary",
            "shot_zone_profile",
            "external_ids",
        ]:
            errors.append("engine_mcp_contract_v3_2.research_pack_v3_2_additions mismatch")

    agt_c = contract.get("agent_mcp_contract_v1")
    if not isinstance(agt_c, Mapping):
        errors.append("agent_mcp_contract_v1 must be a JSON object")
    else:
        if agt_c.get("agent_mcp_tools_count") != 5 or isinstance(agt_c.get("agent_mcp_tools_count"), bool):
            errors.append("agent_mcp_contract_v1.agent_mcp_tools_count must be 5")
        if not isinstance(agt_c.get("agent_mcp_tools"), list) or agt_c.get("agent_mcp_tools") != [
            "get_briefing_pack",
            "verify_draft",
            "commit_delivery",
            "start_research",
            "get_research_result",
        ]:
            errors.append("agent_mcp_contract_v1.agent_mcp_tools mismatch")
        if not isinstance(agt_c.get("supported_audiences"), list) or agt_c.get("supported_audiences") != ["club_scout", "club_media"]:
            errors.append("agent_mcp_contract_v1.supported_audiences mismatch")
        if not isinstance(agt_c.get("entrypoints"), list) or agt_c.get("entrypoints") != ["cli", "agent_mcp", "dingtalk_stream"]:
            errors.append("agent_mcp_contract_v1.entrypoints mismatch")
        if not isinstance(agt_c.get("anti_self_ingestion_markers"), list) or agt_c.get("anti_self_ingestion_markers") != [
            "DERIVED_BRIEFING_DO_NOT_INGEST",
            "cba_kb_generated_briefing",
        ]:
            errors.append("agent_mcp_contract_v1.anti_self_ingestion_markers mismatch")

    return errors


def validate_cross_repo_contract_v3_3(contract: Any) -> List[str]:
    """Complete stdlib validator for docs/contracts/cross_repo_contract_v3_3.json (REQ-281 ENG-281-E3)."""
    errors: List[str] = []
    if not isinstance(contract, Mapping):
        return ["contract must be a JSON object"]

    required_top_keys = {
        "schema", "contract_version", "backward_compatible_with", "transport", "min_versions",
        "official_pbp_status", "activated_snapshot_extensions_v3_3", "injury_availability_event_v3_3_schema",
        "engine_mcp_contract_v3_3", "agent_mcp_contract_v1_1",
    }
    missing_top = sorted(required_top_keys - set(contract.keys()))
    if missing_top:
        errors.append(f"missing required top-level fields: {missing_top}")

    if str(contract.get("schema") or "").strip() != "cba-kb.cross-repo-contract.v3.3":
        errors.append("schema must be 'cba-kb.cross-repo-contract.v3.3'")
    if str(contract.get("contract_version") or "").strip() != "3.3.0":
        errors.append("contract_version must be '3.3.0'")
    if not isinstance(contract.get("backward_compatible_with"), list) or contract.get("backward_compatible_with") != [
        "3.2.0",
        "3.1.0",
        "3.0.0",
    ]:
        errors.append("backward_compatible_with must be ['3.2.0', '3.1.0', '3.0.0']")
    if contract.get("transport") != "immutable_snapshot_and_one_way_jsonl":
        errors.append("transport must be 'immutable_snapshot_and_one_way_jsonl'")
    if contract.get("official_pbp_status") != "UNAVAILABLE_404_SEALED":
        errors.append("official_pbp_status must be 'UNAVAILABLE_404_SEALED'")

    ext_act = contract.get("activated_snapshot_extensions_v3_3")
    if not isinstance(ext_act, list) or ext_act != [
        "injury_availability_events.jsonl",
        "external_entity_ids.jsonl",
        "game_logs_by_season/<season>.jsonl",
        "roster_change_events.jsonl",
    ]:
        errors.append("activated_snapshot_extensions_v3_3 mismatch")

    min_vers = contract.get("min_versions")
    if not isinstance(min_vers, Mapping):
        errors.append("min_versions must be a JSON object")
    else:
        for repo_k, floor in (
            ("cba-kb-collector", (1, 1, 5)),
            ("cba-kb-engine", (2, 8, 1)),
            ("cba-kb-research-agent", (0, 5, 0)),
        ):
            vt = _parse_ver_tuple(min_vers.get(repo_k))
            if vt is None or vt < floor:
                errors.append(f"min_versions[{repo_k}] must be >= {'.'.join(map(str, floor))}")

    inj_sc = contract.get("injury_availability_event_v3_3_schema")
    if not isinstance(inj_sc, Mapping):
        errors.append("injury_availability_event_v3_3_schema must be a JSON object")
    else:
        if inj_sc.get("primary_key") != ["event_id"]:
            errors.append("injury_availability_event_v3_3_schema.primary_key must be ['event_id']")
        if inj_sc.get("availability_codes") != [
            "SEASON_ENDING_OUT",
            "OUT_INDEFINITE",
            "OUT_WEEKS",
            "DAY_TO_DAY",
            "RETURNED_TO_PLAY",
        ]:
            errors.append("injury_availability_event_v3_3_schema.availability_codes mismatch")
        if inj_sc.get("epistemic_bases") != [
            "OFFICIAL_MEDICAL_NOTICE",
            "CLUB_OFFICIAL_ANNOUNCEMENT",
            "COACH_OR_PRESS_STATEMENT",
            "TIER_AB_MEDIA_REPORT",
        ]:
            errors.append("injury_availability_event_v3_3_schema.epistemic_bases mismatch")
        if inj_sc.get("authority_tiers") != ["A", "B"]:
            errors.append("injury_availability_event_v3_3_schema.authority_tiers must be ['A', 'B']")
        if inj_sc.get("mutates_registration_status") is not False:
            errors.append("injury_availability_event_v3_3_schema.mutates_registration_status must be False")

    eng_c = contract.get("engine_mcp_contract_v3_3")
    if not isinstance(eng_c, Mapping):
        errors.append("engine_mcp_contract_v3_3 must be a JSON object")
    else:
        if eng_c.get("mcp_tools_count") != 15 or isinstance(eng_c.get("mcp_tools_count"), bool):
            errors.append("engine_mcp_contract_v3_3.mcp_tools_count must be 15")
        if eng_c.get("server_info_matches_package_version") is not True:
            errors.append("engine_mcp_contract_v3_3.server_info_matches_package_version must be True")
        if eng_c.get("runtime_sqlite_filename") != "runtime_index.sqlite3":
            errors.append("engine_mcp_contract_v3_3.runtime_sqlite_filename must be 'runtime_index.sqlite3'")
        if eng_c.get("runtime_sqlite_zero_wal_shm") is not True:
            errors.append("engine_mcp_contract_v3_3.runtime_sqlite_zero_wal_shm must be True")
        if eng_c.get("runtime_sqlite_forbidden_in_tarballs") != ["*.sqlite3", "*-wal", "*-shm"]:
            errors.append("engine_mcp_contract_v3_3.runtime_sqlite_forbidden_in_tarballs mismatch")
        if eng_c.get("research_pack_v3_3_additions") != [
            "availability_status",
            "injury_events",
            "career_seasons_summary",
            "shot_zone_profile",
            "external_ids",
        ]:
            errors.append("engine_mcp_contract_v3_3.research_pack_v3_3_additions mismatch")
        if eng_c.get("availability_status_required_keys") != [
            "team_completed_games", "player_games_played", "last_played_game_id", "last_played_game_date",
            "days_since_last_game", "consecutive_team_games_missed", "rolling_window_start_date",
            "rolling_window_end_date", "absence_flag", "active_injury_status", "active_injury_epistemic_basis",
        ]:
            errors.append("engine_mcp_contract_v3_3.availability_status_required_keys mismatch")

    agt_c = contract.get("agent_mcp_contract_v1_1")
    if not isinstance(agt_c, Mapping):
        errors.append("agent_mcp_contract_v1_1 must be a JSON object")
    else:
        if agt_c.get("agent_mcp_tools_count") != 5 or isinstance(agt_c.get("agent_mcp_tools_count"), bool):
            errors.append("agent_mcp_contract_v1_1.agent_mcp_tools_count must be 5")
        if agt_c.get("supported_audiences") != ["club_scout", "club_media"]:
            errors.append("agent_mcp_contract_v1_1.supported_audiences mismatch")
        if agt_c.get("entrypoints") != ["cli", "agent_mcp", "dingtalk_stream"]:
            errors.append("agent_mcp_contract_v1_1.entrypoints mismatch")
        if agt_c.get("sre_alert_tiers") != ["P0", "P1", "P2", "P3"]:
            errors.append("agent_mcp_contract_v1_1.sre_alert_tiers mismatch")
        if agt_c.get("injury_top_banner_and_assertion_circuit_breaker") is not True:
            errors.append("agent_mcp_contract_v1_1.injury_top_banner_and_assertion_circuit_breaker must be True")
        if agt_c.get("anti_self_ingestion_markers") != [
            "DERIVED_BRIEFING_DO_NOT_INGEST",
            "cba_kb_generated_briefing",
        ]:
            errors.append("agent_mcp_contract_v1_1.anti_self_ingestion_markers mismatch")

    return errors


def validate_cross_repo_contract_v3_4(contract: Any) -> List[str]:
    """Complete stdlib validator for docs/contracts/cross_repo_contract_v3_4.json (REQ-282 ENG-282-E3)."""
    errors: List[str] = []
    if not isinstance(contract, Mapping):
        return ["contract must be a JSON object"]
    req_top = {
        "schema", "contract_version", "backward_compatible_with", "transport",
        "min_versions", "official_pbp_status", "collector_v3_4_guarantees",
        "engine_mcp_contract_v3_4", "agent_mcp_contract_v1_2",
    }
    miss = sorted(req_top - set(contract.keys()))
    if miss:
        errors.append(f"missing required top-level fields: {miss}")
    if contract.get("schema") != "cba-kb.cross-repo-contract.v3.4":
        errors.append("schema must be 'cba-kb.cross-repo-contract.v3.4'")
    if contract.get("contract_version") != "3.4.0":
        errors.append("contract_version must be '3.4.0'")
    if contract.get("backward_compatible_with") != ["3.3.0", "3.2.0", "3.1.0", "3.0.0"]:
        errors.append("backward_compatible_with mismatch")
    if contract.get("transport") != "immutable_snapshot_and_one_way_jsonl":
        errors.append("transport mismatch")
    if contract.get("official_pbp_status") != "UNAVAILABLE_404_SEALED":
        errors.append("official_pbp_status mismatch")
    mv = contract.get("min_versions")
    if not isinstance(mv, Mapping):
        errors.append("min_versions must be a JSON object")
    else:
        for rk, fl in (("cba-kb-collector", (1, 2, 0)), ("cba-kb-engine", (2, 8, 2)), ("cba-kb-research-agent", (0, 6, 0))):
            vt = _parse_ver_tuple(mv.get(rk))
            if vt is None or vt < fl:
                errors.append(f"min_versions[{rk}] below floor")
    cg = contract.get("collector_v3_4_guarantees")
    if not isinstance(cg, Mapping):
        errors.append("collector_v3_4_guarantees must be a JSON object")
    else:
        if cg.get("boxscore_team_score_conservation_checked") is not True or cg.get("debut_player_career_auto_backfill") is not True:
            errors.append("collector_v3_4_guarantees boolean checks invalid")
        if cg.get("career_stats_season_totals_optional_key") != "season_totals":
            errors.append("career_stats_season_totals_optional_key mismatch")
        if cg.get("career_season_totals_fields") != [
            "points_total", "rebounds_total", "assists_total", "steals_total", "blocks_total",
            "fgm_total", "fga_total", "tpm_total", "tpa_total", "ftm_total", "fta_total",
        ]:
            errors.append("career_season_totals_fields mismatch")
        if cg.get("content_envelope_optional_quotes_key") != "attributed_quotes" or cg.get("attributed_quote_max_chars") != 80:
            errors.append("attributed_quotes guarantees mismatch")
        if cg.get("instance_state_index_isolation") is not True:
            errors.append("instance_state_index_isolation must be True")
    ec = contract.get("engine_mcp_contract_v3_4")
    if not isinstance(ec, Mapping):
        errors.append("engine_mcp_contract_v3_4 must be a JSON object")
    else:
        if ec.get("mcp_tools_count") != 15 or isinstance(ec.get("mcp_tools_count"), bool):
            errors.append("engine_mcp_contract_v3_4.mcp_tools_count must be 15")
        if ec.get("server_info_matches_package_version") is not True:
            errors.append("server_info_matches_package_version must be True")
        if ec.get("team_naming_contexts") != [
            "competition_name", "display_competition_name", "corporate_name", "short_tag", "historical_season_names",
        ]:
            errors.append("team_naming_contexts mismatch")
        if ec.get("game_dossier_v3_4_additions") != [
            "team_names", "atomic_fact_units", "news_value_score", "news_value_signals", "quarter_inflections",
        ]:
            errors.append("game_dossier_v3_4_additions mismatch")
        if ec.get("news_value_signal_codes") != [
            "EXACT_CAREER_MILESTONE", "SEASON_RECORD_EXTREME", "UPSET_WIN", "QUARTER_INFLECTION",
            "STAR_UNDERPERFORMANCE", "PLAYER_SEASON_HIGH", "KEY_INJURY_MATCHUP", "STREAK_EXTENDED_OR_BROKEN",
        ]:
            errors.append("news_value_signal_codes mismatch")
        if ec.get("entity_resolution_fallback_modes") != [
            "EXACT", "ALIAS", "PINYIN_HOMOPHONE", "CLUB_SCOPED_EDIT_DISTANCE_1", "AMBIGUOUS_REJECTED", "NOT_FOUND_REJECTED",
        ]:
            errors.append("entity_resolution_fallback_modes mismatch")
        if ec.get("single_game_envelope_org_cardinality_lock") != 2 or ec.get("foreign_roster_active_person_bridging") is not True:
            errors.append("envelope lock or foreign bridging mismatch")
    ac = contract.get("agent_mcp_contract_v1_2")
    if not isinstance(ac, Mapping):
        errors.append("agent_mcp_contract_v1_2 must be a JSON object")
    else:
        if ac.get("agent_mcp_tools_count") != 5 or isinstance(ac.get("agent_mcp_tools_count"), bool):
            errors.append("agent_mcp_tools_count must be 5")
        if ac.get("dual_briefing_consumers") != ["hosted_research_agent", "muse_client"]:
            errors.append("dual_briefing_consumers mismatch")
        if ac.get("offseason_cadence_mode") != "WEEKLY_OFFSEASON_DIGEST":
            errors.append("offseason_cadence_mode mismatch")
        if ac.get("verification_tracks") != ["FIRST_ORDER_ATOMIC_FACT_UNIT", "SECOND_ORDER_ATTRIBUTED_MEDIA_CONTEXT"]:
            errors.append("verification_tracks mismatch")
        if ac.get("dingtalk_entrypoints") != ["fixed_template_6x3", "controlled_nl_qa_max_5_hops"]:
            errors.append("dingtalk_entrypoints mismatch")
        if ac.get("content_brief_v1_additions") != ["content_briefs", "svg_cards"]:
            errors.append("content_brief_v1_additions mismatch")
        if ac.get("ops_alert_dedup_window_hours") != 24:
            errors.append("ops_alert_dedup_window_hours must be 24")
        if ac.get("anti_self_ingestion_markers") != ["DERIVED_BRIEFING_DO_NOT_INGEST", "cba_kb_generated_briefing"]:
            errors.append("anti_self_ingestion_markers mismatch")
    return errors

