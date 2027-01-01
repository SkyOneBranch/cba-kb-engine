"""4-tier parameter governance & disambiguation matching for resolve_entity (REQ-291 ENG-291-E2).

100% Python stdlib. Enforces:
- Tier 1: Alias normalization (`name`, `person_name`, `player_name`, `club_name`, `team_name` -> `query`)
  with conflict detection when both `query` and an alias disagree.
- Tier 2: Preserved disambiguation keys (`club`, `team`, `organization_id`, `season`) normalized to ORG-CBA-*.
  Never silently drops disambiguation; returns DISAMBIGUATION_MISMATCH when candidates contradict club/season.
- Tier 3: Structured error (`STRUCTURED_UNSUPPORTED_PARAMETER_ERROR`) for unknown filter keys.
"""
from __future__ import annotations

import re

from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from .stats_bridge import _normalize_text

RESOLVE_STANDARD_KEYS: frozenset[str] = frozenset({
    "query",
    "entity_kind",
    "entity_type",
    "club_hint",
    "expected_generation_id",
    "as_of",
})

RESOLVE_ALIAS_KEYS: Tuple[str, ...] = (
    "name",
    "person_name",
    "player_name",
    "club_name",
    "team_name",
)

RESOLVE_DISAMBIGUATION_KEYS: Tuple[str, ...] = (
    "club",
    "team",
    "organization_id",
    "season",
)

RESOLVE_ALL_ACCEPTED_KEYS: frozenset[str] = (
    RESOLVE_STANDARD_KEYS | frozenset(RESOLVE_ALIAS_KEYS) | frozenset(RESOLVE_DISAMBIGUATION_KEYS)
)


def parse_resolve_entity_arguments(
    arguments: Mapping[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Parse and validate resolve_entity arguments across Tiers 1-3.

    Returns `(parsed_args, structured_error_response)`. Exactly one of the two is non-None.
    """
    unknown_keys = sorted(set(arguments.keys()) - RESOLVE_ALL_ACCEPTED_KEYS)
    if unknown_keys:
        return None, {
            "status": "INVALID_PARAMETERS",
            "matched": False,
            "error_code": "STRUCTURED_UNSUPPORTED_PARAMETER_ERROR",
            "unsupported_keys": unknown_keys,
            "message": f"Unsupported parameter(s) for resolve_entity: {', '.join(unknown_keys)}",
            "matches": [],
            "candidates": [],
            "clarification_needed": False,
        }

    raw_query = str(arguments.get("query") or "").strip()
    alias_values: List[Tuple[str, str]] = []
    for ak in RESOLVE_ALIAS_KEYS:
        if ak in arguments and arguments.get(ak) is not None:
            av = str(arguments.get(ak) or "").strip()
            if av:
                alias_values.append((ak, av))

    eff_query = raw_query
    if alias_values:
        if eff_query:
            q_norm = _normalize_text(eff_query)
            conflicts = [ak for ak, av in alias_values if _normalize_text(av) != q_norm]
            if conflicts:
                return None, {
                    "status": "INVALID_PARAMETERS",
                    "matched": False,
                    "error_code": "STRUCTURED_UNSUPPORTED_PARAMETER_ERROR",
                    "unsupported_keys": sorted(conflicts),
                    "conflict_keys": sorted(["query", *conflicts]),
                    "message": f"Conflicting query and alias parameter(s): {', '.join(sorted(conflicts))}",
                    "matches": [],
                    "candidates": [],
                    "clarification_needed": False,
                }
        else:
            first_k, first_v = alias_values[0]
            first_norm = _normalize_text(first_v)
            conflicts = [ak for ak, av in alias_values[1:] if _normalize_text(av) != first_norm]
            if conflicts:
                return None, {
                    "status": "INVALID_PARAMETERS",
                    "matched": False,
                    "error_code": "STRUCTURED_UNSUPPORTED_PARAMETER_ERROR",
                    "unsupported_keys": sorted(conflicts),
                    "conflict_keys": sorted([first_k, *conflicts]),
                    "message": f"Conflicting alias parameter(s): {', '.join(sorted([first_k, *conflicts]))}",
                    "matches": [],
                    "candidates": [],
                    "clarification_needed": False,
                }
            eff_query = first_v

    if not eff_query:
        raise ValueError("Missing required argument: query")

    entity_kind = str(arguments.get("entity_kind") or arguments.get("entity_type") or "any").strip() or "any"
    club_hint = str(arguments.get("club_hint") or "").strip()
    explicit_club_vals: List[Tuple[str, str]] = []
    for ck in ("club", "team", "organization_id"):
        cv = str(arguments.get(ck) or "").strip()
        if cv:
            explicit_club_vals.append((ck, cv))
    season_filter = str(arguments.get("season") or "").strip()

    all_club_filters: List[str] = [cv for _, cv in explicit_club_vals]
    if club_hint and club_hint not in all_club_filters:
        all_club_filters.append(club_hint)
    eff_club = all_club_filters[0] if all_club_filters else ""
    strict_disambiguation = bool(explicit_club_vals or season_filter)

    return {
        "query": eff_query,
        "entity_kind": entity_kind,
        "club_hint": eff_club,
        "explicit_club_vals": explicit_club_vals,
        "all_club_filters": all_club_filters,
        "season": season_filter,
        "strict_disambiguation": strict_disambiguation,
    }, None


def _match_single_disambiguation(
    dataset: Any,
    match_dict: Mapping[str, Any],
    *,
    club_filter: str = "",
    season_filter: str = "",
) -> bool:
    """Check whether a resolved entity match satisfies one club_filter and/or season_filter."""
    eid = str(match_dict.get("entity_id") or "").strip()
    ekind = str(match_dict.get("entity_kind") or "").strip()

    if ekind == "organization":
        if club_filter and not (
            dataset._club_matches(eid, club_filter)
            or dataset._club_matches(match_dict.get("canonical_name"), club_filter)
            or dataset._club_matches(match_dict.get("club"), club_filter)
        ):
            return False
        if season_filter:
            org = (getattr(dataset, "by_org_id", {}) or {}).get(eid)
            if isinstance(org, Mapping):
                seasons = [str(s).strip() for s in (org.get("seasons") or ()) if s]
                if seasons and season_filter not in seasons:
                    return False
        return True

    # Person entity
    p_obj = (getattr(dataset, "_person_by_uid", {}) or {}).get(eid)
    club_ok = not bool(club_filter)
    season_ok = not bool(season_filter)

    # Check direct person attributes
    if club_filter:
        if dataset._club_matches(match_dict.get("club"), club_filter):
            club_ok = True
        elif isinstance(p_obj, Mapping):
            for c_val in (
                p_obj.get("current_club"),
                p_obj.get("last_registered_club"),
                p_obj.get("primary_club"),
                p_obj.get("primary_organization_id"),
                p_obj.get("organization_id"),
                p_obj.get("current_organization_id"),
            ):
                if c_val and dataset._club_matches(c_val, club_filter):
                    club_ok = True
                    break

    # Check role_tenures
    if isinstance(p_obj, Mapping):
        for t_row in p_obj.get("role_tenures") or ():
            if not isinstance(t_row, Mapping):
                continue
            t_sea = str(t_row.get("season") or "").strip()
            t_club_match = not club_filter or any(
                tk and dataset._club_matches(tk, club_filter)
                for tk in (t_row.get("organization_name"), t_row.get("club"), t_row.get("organization_id"))
            )
            if club_filter and t_club_match:
                club_ok = True
            if season_filter and t_sea == season_filter and t_club_match:
                season_ok = True

    # Check roster_ledger, master_rows, foreign_rows, season_stats for active/historical registrations
    if (not club_ok) or (not season_ok):
        for rows in (
            getattr(dataset, "roster_ledger", ()) or (),
            getattr(dataset, "master_rows", ()) or (),
            getattr(dataset, "foreign_rows", ()) or (),
            getattr(dataset, "season_stats", ()) or (),
        ):
            for r in rows:
                if not isinstance(r, Mapping):
                    continue
                r_uid = str(r.get("person_uid") or r.get("player_uid") or "").strip()
                if r_uid != eid:
                    continue
                r_sea = str(r.get("season") or "").strip()
                r_club_match = not club_filter or any(
                    ck and dataset._club_matches(ck, club_filter)
                    for ck in (r.get("organization_id"), r.get("club"), r.get("club_official"), r.get("organization_name"), r.get("team_id"))
                )
                if club_filter and r_club_match:
                    club_ok = True
                if season_filter and r_sea == season_filter and r_club_match:
                    season_ok = True
                if club_ok and season_ok:
                    return True

    return club_ok and season_ok


def match_candidate_disambiguation(
    dataset: Any,
    match_dict: Mapping[str, Any],
    *,
    club_filter: str = "",
    club_filters: Sequence[str] = (),
    season_filter: str = "",
) -> bool:
    """Check whether a resolved entity match jointly satisfies ALL club constraints and season_filter."""
    effective_clubs: List[str] = []
    for raw_c in (club_filter, *(club_filters or ())):
        cs = str(raw_c or "").strip()
        if cs and cs not in effective_clubs:
            effective_clubs.append(cs)
    if len(effective_clubs) > 1:
        anchor = effective_clubs[0]
        for other in effective_clubs[1:]:
            if not (dataset._club_matches(anchor, other) or dataset._club_matches(other, anchor)):
                return False
    if not effective_clubs:
        return _match_single_disambiguation(dataset, match_dict, club_filter="", season_filter=season_filter)
    return all(
        _match_single_disambiguation(dataset, match_dict, club_filter=cf, season_filter=season_filter)
        for cf in effective_clubs
    )


def apply_strict_disambiguation(
    dataset: Any,
    matches: List[Dict[str, Any]],
    *,
    query: str,
    club_hint: str,
    club_filters: Sequence[str],
    season_filter: str,
    strict_disamb: bool,
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Jointly apply all club/team/organization_id and season filters; fail closed on strict mismatch."""
    has_constraints = bool(club_hint or club_filters or season_filter)
    if not (matches and has_constraints):
        return matches, None
    narrowed = [
        m for m in matches
        if match_candidate_disambiguation(
            dataset, m, club_filter=club_hint, club_filters=club_filters, season_filter=season_filter
        )
    ]
    if narrowed:
        return narrowed, None
    if strict_disamb:
        return [], {
            "status": "DISAMBIGUATION_MISMATCH",
            "matched": False,
            "matches": [],
            "candidates": list(matches),
            "clarification_needed": True,
            "resolution_meta": {
                "mode": "DISAMBIGUATION_MISMATCH",
                "queried_name": query,
                "requested_club": club_hint or None,
                "requested_clubs": list(club_filters) if club_filters else ([] if not club_hint else [club_hint]),
                "requested_season": season_filter or None,
                "resolved_person_uid": None,
                "resolved_name": None,
                "candidates": list(matches),
            },
        }
    return matches, None


_SEASON_4_4_RE = re.compile(r"^(\d{4})[-/](\d{4})$")
_SEASON_4_2_RE = re.compile(r"^(\d{4})[-/](\d{2})$")
_SEASON_2_2_RE = re.compile(r"^(\d{2})[-/](\d{2})$")
_MIN_CBA_SEASON_YEAR = 1995
_MAX_CBA_SEASON_YEAR = 2098


def normalize_season_param(raw: Any) -> Any:
    """Normalize shorthand CBA season strings (e.g. '2026-27', '2026/27', '26-27') to 'YYYY-YYYY'.

    Non-consecutive spans or out-of-range years (outside 1995..2098) are NOT normalized and returned verbatim.
    """
    if not isinstance(raw, str):
        return raw
    s = raw.strip()
    if not s:
        return raw
    m44 = _SEASON_4_4_RE.match(s)
    if m44:
        y1, y2 = int(m44.group(1)), int(m44.group(2))
        if _MIN_CBA_SEASON_YEAR <= y1 <= _MAX_CBA_SEASON_YEAR and y2 == y1 + 1:
            return f"{y1}-{y2}"
        return s
    m42 = _SEASON_4_2_RE.match(s)
    if m42:
        y1, y2_short = int(m42.group(1)), int(m42.group(2))
        if _MIN_CBA_SEASON_YEAR <= y1 <= _MAX_CBA_SEASON_YEAR and (y1 + 1) % 100 == y2_short:
            return f"{y1}-{y1 + 1}"
        return s
    m22 = _SEASON_2_2_RE.match(s)
    if m22:
        a, b = int(m22.group(1)), int(m22.group(2))
        if (a + 1) % 100 == b:
            y1 = (1900 + a) if a >= 90 else (2000 + a)
            if _MIN_CBA_SEASON_YEAR <= y1 <= _MAX_CBA_SEASON_YEAR:
                return f"{y1}-{y1 + 1}"
        return s
    return s


_YEAR_4_RE = re.compile(r"^\d{4}$")


def _is_fiba_or_single_year_scope(args: Mapping[str, Any]) -> bool:
    scope = str(args.get("competition_scope") or args.get("competition") or args.get("subsystem") or "").strip().upper()
    if scope in ("FIBA", "FIBA_NATIONAL", "NATIONAL_TEAM", "ALL", "MULTI", "CROSS_COMPETITION", "CBANET") or scope.startswith("FIBA"):
        return True
    mode = str(args.get("mode") or "").strip().lower()
    return mode in ("player_trajectory", "get_player_trajectory", "fiba_game_logs", "fiba_boxscores", "fiba_stats")


def validate_and_normalize_season(raw: Any, *, field_name: str = "season", allow_single_year: bool = False) -> Any:
    """Normalize shorthand seasons and fail-closed on ANY invalid type, format, span, or year range."""
    if not isinstance(raw, str):
        raise ValueError(f"INVALID_SEASON_SPAN: {field_name} must be a string, got {type(raw).__name__}")
    s = raw.strip()
    if not s:
        return raw
    if allow_single_year and _YEAR_4_RE.match(s):
        yr = int(s)
        if 1950 <= yr <= 2100:
            return s
        raise ValueError(f"INVALID_SEASON_SPAN: out-of-range year {field_name}={raw!r}")
    norm = normalize_season_param(s)
    m44 = _SEASON_4_4_RE.match(norm) if isinstance(norm, str) else None
    if not m44:
        raise ValueError(f"INVALID_SEASON_SPAN: invalid {field_name}={raw!r}; expected consecutive CBA season like '2026-2027'")
    y1, y2 = int(m44.group(1)), int(m44.group(2))
    if not (_MIN_CBA_SEASON_YEAR <= y1 <= _MAX_CBA_SEASON_YEAR and y2 == y1 + 1):
        raise ValueError(f"INVALID_SEASON_SPAN: out-of-range or non-consecutive {field_name}={raw!r}")
    return norm


def normalize_tool_season_arguments(args: Mapping[str, Any]) -> Dict[str, Any]:
    """Return shallow copy of MCP tool arguments with season/seasons strictly validated & normalized."""
    out = dict(args)
    allow_single = _is_fiba_or_single_year_scope(out)
    if "season" in out and out["season"] is not None:
        out["season"] = validate_and_normalize_season(out["season"], field_name="season", allow_single_year=allow_single)
    if "seasons" in out and out["seasons"] is not None:
        if not isinstance(out["seasons"], list):
            raise ValueError(f"INVALID_SEASON_SPAN: seasons must be a list of strings, got {type(out['seasons']).__name__}")
        out["seasons"] = [validate_and_normalize_season(x, field_name="seasons", allow_single_year=allow_single) for x in out["seasons"]]
    return out
