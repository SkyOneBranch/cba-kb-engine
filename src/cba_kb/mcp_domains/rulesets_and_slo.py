"""Ruleset version resolution, active_rulesets summaries, domain_slo sanitization, and v3 contract validation (REQ-274)."""
from __future__ import annotations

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

_ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _norm_ts(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if _ISO_DAY_RE.fullmatch(s):
        return f"{s}T00:00:00Z"
    return s


def _ruleset_effective_ts(row: Mapping[str, Any], fallback_observed_until: Optional[str] = None) -> Optional[str]:
    for key in ("known_time", "effective_from", "observed_until"):
        ts = _norm_ts(row.get(key))
        if ts is not None and known_instant(ts) is not None:
            return ts
    fb = _norm_ts(fallback_observed_until)
    if fb is not None and known_instant(fb) is not None:
        return fb
    return None


def _is_cba_5v5_ruleset(row: Mapping[str, Any]) -> bool:
    for key in ("ruleset_id", "policy_id", "ruleset_version", "domain", "title"):
        val = str(row.get(key) or "").strip().upper()
        if "CBA_5V5" in val or "CBA-5V5" in val:
            return True
    doms = row.get("applicable_domains") or ()
    if isinstance(doms, (list, tuple)):
        for d in doms:
            if "CBA_5V5" in str(d or "").strip().upper():
                return True
    return False


def _filter_season_rulesets(
    rulesets: Sequence[Mapping[str, Any]],
    season: str,
    *,
    cutoff: Any = None,
    fallback_observed_until: Optional[str] = None,
) -> List[tuple[Mapping[str, Any], Optional[Any]]]:
    season_clean = str(season or "").strip()
    out: List[tuple[Mapping[str, Any], Optional[Any]]] = []
    for row in rulesets or ():
        if not isinstance(row, Mapping):
            continue
        if season_clean and season_clean.upper() != "ALL" and str(row.get("season") or "").strip() != season_clean:
            continue
        rv = row.get("ruleset_version")
        if not isinstance(rv, str) or not rv.strip():
            continue
        ts = _ruleset_effective_ts(row, fallback_observed_until=fallback_observed_until)
        inst = known_instant(ts) if ts is not None else None
        if cutoff is not None:
            if inst is None or not cutoff.includes(ts):
                continue
        elif inst is None:
            continue
        out.append((row, inst))
    return out


def _top_tie_versions(ranked: Sequence[tuple[Mapping[str, Any], Any]]) -> set[str]:
    if not ranked:
        return set()
    top_row, top_inst = ranked[0]
    top_pri = (
        0 if top_row.get("is_primary_cba_ruleset") is True else 1,
        0 if _is_cba_5v5_ruleset(top_row) else 1,
        top_inst,
    )
    return {
        str(r["ruleset_version"]).strip()
        for r, inst in ranked
        if (
            0 if r.get("is_primary_cba_ruleset") is True else 1,
            0 if _is_cba_5v5_ruleset(r) else 1,
            inst,
        ) == top_pri
    }


def resolve_ruleset_version(
    rulesets: Sequence[Mapping[str, Any]],
    season: str,
    *,
    cutoff: Any = None,
    fallback_observed_until: Optional[str] = None,
) -> str:
    """Deterministically resolve the active primary CBA ruleset_version for a season."""
    ranked = _rank_season_rulesets(
        rulesets,
        season,
        cutoff=cutoff,
        fallback_observed_until=fallback_observed_until,
    )
    versions = _top_tie_versions(ranked)
    if len(versions) == 1:
        return next(iter(versions))
    return "UNKNOWN"


def _rank_season_rulesets(
    rulesets: Sequence[Mapping[str, Any]],
    season: str,
    *,
    cutoff: Any = None,
    fallback_observed_until: Optional[str] = None,
) -> List[tuple[Mapping[str, Any], Any]]:
    """Unified precedence: is_primary_cba_ruleset > CBA_5V5 > latest timestamp > deterministic version."""
    matched = _filter_season_rulesets(
        rulesets,
        season,
        cutoff=cutoff,
        fallback_observed_until=fallback_observed_until,
    )
    if not matched:
        return []
    by_version = sorted(matched, key=lambda item: str(item[0].get("ruleset_version") or "").strip())
    by_recency = sorted(by_version, key=lambda item: item[1], reverse=True)
    return sorted(
        by_recency,
        key=lambda item: (
            0 if item[0].get("is_primary_cba_ruleset") is True else 1,
            0 if _is_cba_5v5_ruleset(item[0]) else 1,
        ),
    )


def build_active_rulesets_summary(
    rulesets: Sequence[Mapping[str, Any]],
    season: str,
    *,
    cutoff: Any = None,
    fallback_observed_until: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return structured active ruleset summaries consistent with resolve_ruleset_version()."""
    ranked = _rank_season_rulesets(
        rulesets,
        season,
        cutoff=cutoff,
        fallback_observed_until=fallback_observed_until,
    )
    top_versions = _top_tie_versions(ranked)
    is_ambiguous = len(top_versions) > 1
    top_pri = (
        (
            0 if ranked[0][0].get("is_primary_cba_ruleset") is True else 1,
            0 if _is_cba_5v5_ruleset(ranked[0][0]) else 1,
            ranked[0][1],
        )
        if ranked
        else None
    )
    summaries: List[Dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for row, inst in ranked:
        rid = str(row.get("ruleset_id") or row.get("policy_id") or "").strip() or None
        rver = str(row.get("ruleset_version") or "").strip()
        rss = str(row.get("season") or "").strip()
        dedup_key = (rid or "", rver, rss)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        row_pri = (
            0 if row.get("is_primary_cba_ruleset") is True else 1,
            0 if _is_cba_5v5_ruleset(row) else 1,
            inst,
        )
        in_top_tier = row_pri == top_pri
        entry: Dict[str, Any] = {
            "ruleset_id": rid,
            "ruleset_version": rver,
            "season": rss,
            "is_primary_cba_ruleset": bool(row.get("is_primary_cba_ruleset") is True),
            "resolution_status": "AMBIGUOUS" if (is_ambiguous and in_top_tier) else ("RESOLVED" if (not is_ambiguous and in_top_tier) else "SECONDARY"),
            "is_resolved_primary": bool(not is_ambiguous and in_top_tier),
            "effective_from": row.get("effective_from"),
            "known_time": row.get("known_time"),
        }
        if row.get("title"):
            entry["title"] = str(row.get("title")).strip()
        if isinstance(row.get("applicable_domains"), list):
            entry["applicable_domains"] = [str(d).strip() for d in row["applicable_domains"] if str(d).strip()]
        summaries.append(entry)
    return summaries


def _safe_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if re.fullmatch(r"-?[0-9]{1,18}", s):
            try:
                return int(s)
            except ValueError:
                return None
    return None


_SAFE_SLO_DOMAIN_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")
_ALLOWED_SLO_WARNING_CODES = frozenset({
    "ZERO_GROWTH_WARNING", "STALE_SOURCE_WARNING", "COVERAGE_DROP_WARNING", "FRESHNESS_SLA_BREACH",
    "SCHEMA_DRIFT_WARNING", "LOW_CONFIDENCE_WARNING", "UPSTREAM_HEALTH_DEGRADED", "PARTIAL_INGEST_WARNING",
    "EMPTY_DOMAIN_WARNING", "INGEST_LAG_WARNING", "ROW_DELTA_NEGATIVE_WARNING", "SLO_BREACH", "SLO_DEGRADED",
    "DOMAIN_ROW_DROP", "DOMAIN_ZERO_GROWTH_EXCEEDED", "SHENZHEN_ORTHOGONAL_LOW_NET",
})
_KNOWN_SLO_DOMAINS = frozenset({
    "games", "rosters", "news_articles", "evidence_chunks", "official_events", "career_stats",
    "person_registry", "organizations", "content_envelopes", "social_signals", "rulesets",
    "match_results", "registration_roster", "social_posts", "injury_availability_events", "club_injuries",
})


def _sanitize_slo_warning_allowlist(
    raw: Any,
    sanitize_fn: Callable[[Any], Optional[str]],
    allowed_domains: Optional[set[str]] = None,
) -> Optional[str]:
    """Closed-enum allowlist sanitization for public slo_warnings."""
    if raw is None:
        return None
    valid_domains = _KNOWN_SLO_DOMAINS | (allowed_domains or set())
    if isinstance(raw, Mapping):
        code_cand = str(raw.get("code") or "").strip().upper()
        dom_cand = str(raw.get("domain") or "").strip().lower()
        if code_cand in _ALLOWED_SLO_WARNING_CODES:
            if dom_cand and _SAFE_SLO_DOMAIN_KEY_RE.fullmatch(dom_cand) and dom_cand in valid_domains:
                return f"{code_cand}: {dom_cand}"
            return code_cand
        return "SLO_WARNING_REDACTED"
    text = str(raw).strip()
    if not text:
        return None
    pre = sanitize_fn(text)
    if not pre:
        return None
    matched_code: Optional[str] = None
    matched_domain: Optional[str] = None
    for raw_tok in pre.replace(":", " ").split():
        tok = raw_tok.strip()
        if not tok or any(ch in tok for ch in ("=", "/", "\\", ".", "@", "?")):
            continue
        if matched_code is None and tok in _ALLOWED_SLO_WARNING_CODES:
            matched_code = tok
        elif matched_domain is None and _SAFE_SLO_DOMAIN_KEY_RE.fullmatch(tok) and tok in valid_domains:
            matched_domain = tok
    if matched_code is not None:
        if matched_domain is not None:
            return f"{matched_code}: {matched_domain}"
        return matched_code
    return "SLO_WARNING_REDACTED"


def extract_desensitized_domain_slo(
    health_doc: Mapping[str, Any],
    sanitize_fn: Callable[[Any], Optional[str]],
) -> Optional[Dict[str, Any]]:
    """Extract and strictly allowlist-sanitize domain_slo telemetry from source_health.json."""
    raw_slo = health_doc.get("domain_slo")
    if not isinstance(raw_slo, Mapping):
        return None
    clean_domains: Dict[str, Dict[str, Optional[int]]] = {}
    raw_domains = raw_slo.get("domains")
    if isinstance(raw_domains, Mapping):
        for dom_k, dom_v in sorted(raw_domains.items()):
            dk = str(dom_k or "").strip()
            if not _SAFE_SLO_DOMAIN_KEY_RE.fullmatch(dk) or not isinstance(dom_v, Mapping):
                continue
            row_count = _safe_int(dom_v.get("row_count") if "row_count" in dom_v else dom_v.get("current_rows"))
            row_delta = _safe_int(dom_v.get("row_delta"))
            zero_days = _safe_int(dom_v.get("zero_growth_days"))
            clean_domains[dk] = {
                "row_count": row_count,
                "row_delta": row_delta,
                "zero_growth_days": zero_days,
            }
    sz_net_7d = _safe_int(raw_slo.get("shenzhen_orthogonal_net_7d"))
    media_net_7d = _safe_int(raw_slo.get("media_orthogonal_net_7d"))
    distinct_media_7d = _safe_int(raw_slo.get("distinct_media_sources_7d"))
    raw_warnings = raw_slo.get("slo_warnings")
    clean_warnings: List[str] = []
    if isinstance(raw_warnings, list):
        for w in raw_warnings:
            san = _sanitize_slo_warning_allowlist(w, sanitize_fn, allowed_domains=set(clean_domains.keys()))
            if san:
                clean_warnings.append(san)
    return {
        "domains": clean_domains,
        "shenzhen_orthogonal_net_7d": sz_net_7d,
        "media_orthogonal_net_7d": media_net_7d,
        "distinct_media_sources_7d": distinct_media_7d,
        "slo_warnings": clean_warnings,
    }


def _identity_resolution_metrics_for_status(dataset: Any) -> Dict[str, Any]:
    cp = getattr(dataset, "operational_checkpoint", None) or {}
    if isinstance(cp, Mapping) and isinstance(cp.get("identity_resolution_metrics"), Mapping):
        raw = cp["identity_resolution_metrics"]
        return {
            "minted_historical_seed_count": int(raw.get("minted_historical_seed_count") or 0),
            "bridged_existing_pers_count": int(raw.get("bridged_existing_pers_count") or 0),
            "grassroots_bridged_count": int(raw.get("grassroots_bridged_count") or 0),
            "signing_audit_summary": dict(raw.get("signing_audit_summary") or {}),
        }
    return {
        "minted_historical_seed_count": 0,
        "bridged_existing_pers_count": 0,
        "grassroots_bridged_count": 0,
        "signing_audit_summary": {},
    }


def build_kb_status_payload(dataset: Any, auth_context: Any) -> Dict[str, Any]:
    """Build kb_status MCP response payload with upstream health, domain_slo, and identity metrics."""
    tier = auth_context.effective_tier
    if tier_allows_internal(tier):
        story_count = len(dataset.stories)
    else:
        story_count = sum(
            1
            for s in dataset.stories
            if isinstance(s.get("visibility_policy"), Mapping)
            and s["visibility_policy"].get("public_export_allowed") is True
        )

    freshness = (
        dataset.published_projection_view.get("freshness")
        or dataset.operational_checkpoint.get("freshness")
        or {
            "as_of": dataset.observed_until,
            "source_health": "UNKNOWN",
            "is_stale": False,
            "notice_zh": f"数据观察截止至 {dataset.observed_until}",
            "domains": {},
        }
    )
    from .. import __version__ as _engine_version
    from .definitions import TIERED_TOOL_DEFINITIONS
    from .upstream_health import _parse_safe_semver, probe_explicit_collector_version

    _shard_dir = getattr(dataset, "_shard_dir", None)
    upstream_health = probe_upstream_collector_health(shard_dir=_shard_dir)
    cp = getattr(dataset, "operational_checkpoint", None)
    _ds_sh = getattr(dataset, "source_health", None)
    _explicit_col_ver = probe_explicit_collector_version(shard_dir=_shard_dir) or (
        _parse_safe_semver(_ds_sh.get("collector_version")) if isinstance(_ds_sh, Mapping) else None
    ) or (_parse_safe_semver(cp.get("collector_version")) if isinstance(cp, Mapping) else None)
    _has_v32_dataset = bool(getattr(dataset, "external_entity_ids", None)) or any(
        isinstance(s, Mapping)
        and (
            bool(str(s.get("competition_phase") or "").strip())
            or s.get("rim_fga") is not None
            or s.get("mid_fga") is not None
            or (
                isinstance(s.get("metrics"), Mapping)
                and (s["metrics"].get("rim_fga") is not None or s["metrics"].get("mid_fga") is not None)
            )
        )
        for s in (getattr(dataset, "season_stats", ()) or ())
    )
    _has_v33_dataset = bool(getattr(dataset, "raw_injury_availability_events", None)) or bool(
        getattr(dataset, "_has_v33_injury_extension", False)
    )
    _dom_slo = upstream_health.get("domain_slo")
    _inferred_col_ver = "1.1.5" if _has_v33_dataset else ("1.1.0" if _has_v32_dataset else None)
    if _inferred_col_ver is None and isinstance(_dom_slo, Mapping):
        if (
            _dom_slo.get("media_orthogonal_net_7d") is not None
            or _dom_slo.get("distinct_media_sources_7d") is not None
        ):
            _inferred_col_ver = "1.0.4"
        else:
            _inferred_col_ver = "1.0.3"
    if _explicit_col_ver is not None:
        collector_version: Optional[str] = _explicit_col_ver
    elif _has_v33_dataset:
        collector_version = "1.1.5"
    elif _has_v32_dataset:
        collector_version = "1.1.0"
        if upstream_health.get("collector_version") in ("1.0.3", "1.0.4"):
            upstream_health = {**upstream_health, "collector_version": "1.1.0"}
    else:
        collector_version = _parse_safe_semver(upstream_health.get("collector_version")) or _inferred_col_ver
    domain_freshness, has_partial_domain_degradation, upstream_health = resolve_dataset_domain_freshness(
        dataset, upstream_health=upstream_health
    )
    quarantined_games = list(getattr(dataset, "quarantined_games", ()) or ())
    payload: Dict[str, Any] = {
        "engine_version": _engine_version,
        "collector_version": collector_version,
        "mcp_tools_count": len(TIERED_TOOL_DEFINITIONS),
        "release_id": dataset.release_id,
        "code_commit": dataset.code_commit,
        "observed_until": dataset.observed_until,
        "freshness": freshness,
        "upstream_collector_health": upstream_health,
        "domain_slo": upstream_health.get("domain_slo"),
        "domain_freshness": domain_freshness,
        "has_partial_domain_degradation": has_partial_domain_degradation,
        "quarantined_games_count": len(quarantined_games),
        "quarantined_games": quarantined_games,
        "identity_resolution_metrics": _identity_resolution_metrics_for_status(dataset),
        "entity_counts": {
            "persons": len(dataset.persons),
            "organizations": len(dataset.organizations),
        },
        "available_clubs": build_available_clubs_catalog(dataset.club_registry, dataset.organizations),
        "story_count": story_count,
        "overseas_tenure_count": len(dataset.overseas_tenures),
        "youth_tenure_count": len(dataset.youth_tenures),
        "effective_tier": tier,
        "capabilities": {
            "visibility": tier_visibility(tier),
            "quote_spans_allowed": tier_allows_quote_spans(tier),
            "internal_clues_allowed": tier_allows_internal(tier),
            "full_game_logs_filter": tier != "public",
        },
    }
    from .multi_competition_and_pulse import enrich_kb_status_with_cbanet_and_pulse
    return enrich_kb_status_with_cbanet_and_pulse(payload, dataset)


def _parse_ver_tuple(ver: Any) -> Optional[tuple[int, ...]]:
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



from .domain_freshness import resolve_dataset_domain_freshness  # noqa: E402,F401
from .contract_v35_validator import validate_cross_repo_contract_v3_5  # noqa: E402,F401
from .contract_v36_validator import validate_cross_repo_contract_v3_6  # noqa: E402,F401
