"""Unified causal time-isolation & historical cutoff resolution helpers (REQ-290).

Provides fail-closed parameter validation for ``as_of`` / ``as_of_game`` with dual-cutoff
earlier-wins precedence, and derives a causally-isolated ``KnowledgeDataset`` view
across all analytics & thick-query domains.
"""
from __future__ import annotations

import copy
from datetime import timedelta
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from ..known_time import HistoricalCutoff, known_instant, parse_as_of

_TIMESTAMP_KEYS = ("known_time", "published_at", "captured_at")
_DEFAULT_DATE_KEYS = (
    "event_date",
    "effective_date",
    "effective_from",
    "valid_from",
    "start_date",
    "as_of_date",
    "published_date",
)


def cutoff_inclusive_ymd(cutoff: HistoricalCutoff) -> str:
    """Return the inclusive YYYY-MM-DD calendar date represented by HistoricalCutoff."""
    inst = getattr(cutoff, "instant", None)
    if inst is not None:
        if (
            getattr(cutoff, "inclusive", True) is False
            and inst.hour == 0
            and inst.minute == 0
            and inst.second == 0
            and inst.microsecond == 0
        ):
            return (inst - timedelta(days=1)).date().isoformat()
        return inst.date().isoformat()
    return str(getattr(cutoff, "label", "") or "")[:10]


def resolve_call_tool_cutoffs(
    dataset: Any,
    call_args: Mapping[str, Any],
) -> Tuple[Optional[HistoricalCutoff], Optional[HistoricalCutoff], Optional[Tuple[str, str]]]:
    """Validate as_of / as_of_game strictly and return (eff_cutoff, as_of_cutoff, as_of_game_tuple)."""
    as_of_cutoff: Optional[HistoricalCutoff] = None
    if "as_of" in call_args and call_args["as_of"] is not None:
        raw_as_of = call_args["as_of"]
        if not isinstance(raw_as_of, str) or not raw_as_of.strip():
            raise ValueError(f"INVALID_AS_OF: {raw_as_of!r}")
        as_of_cutoff = parse_as_of(raw_as_of)

    as_of_game_tuple: Optional[Tuple[str, str]] = None
    game_cutoff: Optional[HistoricalCutoff] = None
    if "as_of_game" in call_args and call_args["as_of_game"] is not None:
        as_of_game_tuple = dataset._resolve_as_of_game(call_args["as_of_game"])
        if as_of_game_tuple is not None:
            game_cutoff = parse_as_of(as_of_game_tuple[0])

    eff_cutoff: Optional[HistoricalCutoff] = None
    if as_of_cutoff is not None and game_cutoff is not None:
        eff_cutoff = as_of_cutoff if as_of_cutoff.instant <= game_cutoff.instant else game_cutoff
        if as_of_game_tuple is not None and cutoff_inclusive_ymd(as_of_cutoff) < as_of_game_tuple[0]:
            as_of_game_tuple = None
    elif as_of_cutoff is not None:
        eff_cutoff = as_of_cutoff
    elif game_cutoff is not None:
        eff_cutoff = game_cutoff

    return eff_cutoff, as_of_cutoff, as_of_game_tuple


def _row_has_temporal_anchor(row: Mapping[str, Any], date_keys: Tuple[str, ...]) -> bool:
    for k in (*_TIMESTAMP_KEYS, *date_keys):
        v = row.get(k)
        if v is not None and str(v).strip():
            return True
    return False


def row_within_historical_cutoff(
    row: Mapping[str, Any],
    cutoff: HistoricalCutoff,
    cutoff_ymd: str,
    date_keys: Tuple[str, ...] = _DEFAULT_DATE_KEYS,
) -> bool:
    """Return False if any known/published timestamp or event date exceeds cutoff (fail-closed on bad ts)."""
    for ts_k in _TIMESTAMP_KEYS:
        ts_v = row.get(ts_k)
        if ts_v is not None and str(ts_v).strip():
            ts_s = str(ts_v).strip()
            if len(ts_s) == 10 and ts_s[4:5] == "-":
                ts_s = f"{ts_s}T00:00:00Z"
            if known_instant(ts_s) is None or not cutoff.includes(ts_s):
                return False
    if len(cutoff_ymd) == 10 and cutoff_ymd[4:5] == "-" and cutoff_ymd[7:8] == "-":
        for dk in date_keys:
            dv = row.get(dk)
            if dv is not None and len(str(dv).strip()) >= 10 and str(dv).strip()[:10] > cutoff_ymd:
                return False
    return True


def _clamp_date_map(src: Any, cutoff_ymd: str, keys: Tuple[str, ...]) -> Dict[str, Any]:
    out = dict(src) if isinstance(src, Mapping) else {}
    if len(cutoff_ymd) == 10 and cutoff_ymd[4:5] == "-" and cutoff_ymd[7:8] == "-":
        for k in keys:
            v = out.get(k)
            if v is not None and len(str(v).strip()) >= 10 and str(v).strip()[:10] > cutoff_ymd:
                out[k] = cutoff_ymd
    return out


def build_causal_analytics_view(
    dataset: Any,
    cutoff: HistoricalCutoff,
    as_of_game: Optional[Tuple[str, str]],
    tier: str,
) -> Any:
    """Derive a causally-isolated KnowledgeDataset view for analytics & thick views."""
    view = copy.copy(dataset)
    view._cutoff = cutoff
    view._as_of_game_cutoff = as_of_game
    view.materialized_analytics = None
    view.published_projection_view = {}
    view._runtime_sqlite_path = None
    view._runtime_sqlite_sha256 = None

    cutoff_ymd = cutoff_inclusive_ymd(cutoff)
    cutoff_tuple: Tuple[str, str] = (
        (cutoff_ymd, as_of_game[1])
        if (as_of_game is not None and as_of_game[0] == cutoff_ymd)
        else (cutoff_ymd, "￿")
    )

    view.operational_checkpoint = _clamp_date_map(
        getattr(dataset, "operational_checkpoint", None),
        cutoff_ymd,
        ("observed_until", "data_as_of_date"),
    )
    view.coverage_ledger = _clamp_date_map(
        getattr(dataset, "coverage_ledger", None),
        cutoff_ymd,
        ("observed_until", "data_as_of_date"),
    )

    def _game_not_future(row: Mapping[str, Any]) -> bool:
        if not row_within_historical_cutoff(row, cutoff, cutoff_ymd, date_keys=()):
            return False
        gd = str(row.get("game_date") or "").strip()[:10]
        gid = str(row.get("game_id") or "").strip()
        if gd and (gd, gid) > cutoff_tuple:
            return False
        return True

    seasons_with_future_games: Set[str] = set()
    kept_matches: List[Dict[str, Any]] = []
    for mr in (getattr(dataset, "match_results", ()) or ()):
        if not isinstance(mr, Mapping):
            continue
        if _game_not_future(mr):
            kept_matches.append(mr)
        else:
            sea = str(mr.get("season") or "").strip()
            if sea:
                seasons_with_future_games.add(sea)
    view.match_results = kept_matches

    kept_logs: List[Dict[str, Any]] = []
    for gl in (getattr(dataset, "game_logs", ()) or ()):
        if not isinstance(gl, Mapping):
            continue
        if _game_not_future(gl):
            kept_logs.append(gl)
        else:
            sea = str(gl.get("season") or "").strip()
            if sea:
                seasons_with_future_games.add(sea)
    view.game_logs = kept_logs

    def _aggregate_within_cutoff(row: Mapping[str, Any]) -> bool:
        agg_keys = ("as_of_date", "observed_until")
        if not row_within_historical_cutoff(row, cutoff, cutoff_ymd, agg_keys):
            return False
        sea = str(row.get("season") or "").strip()
        if sea and sea in seasons_with_future_games and not _row_has_temporal_anchor(row, agg_keys):
            return False
        return True

    view.season_stats = [
        sr for sr in (getattr(dataset, "season_stats", ()) or ())
        if isinstance(sr, Mapping) and _aggregate_within_cutoff(sr)
    ]
    view.club_season_standings = [
        st for st in (getattr(dataset, "club_season_standings", ()) or ())
        if isinstance(st, Mapping) and _aggregate_within_cutoff(st)
    ]
    view.roster_change_events = [
        dict(ev) for ev in (getattr(dataset, "roster_change_events", ()) or ())
        if isinstance(ev, Mapping) and row_within_historical_cutoff(ev, cutoff, cutoff_ymd, ("event_date", "effective_date", "effective_from"))
    ]
    view.injury_availability_events = [
        dict(ev) for ev in (getattr(dataset, "injury_availability_events", ()) or ())
        if isinstance(ev, Mapping) and row_within_historical_cutoff(ev, cutoff, cutoff_ymd, ("event_date", "effective_from"))
    ]
    view.raw_injury_availability_events = [
        dict(ev) for ev in (getattr(dataset, "raw_injury_availability_events", ()) or ())
        if isinstance(ev, Mapping) and row_within_historical_cutoff(ev, cutoff, cutoff_ymd, ("event_date", "effective_from"))
    ]
    for opt_ev_attr in ("official_events", "news_articles", "stories", "career_stats"):
        if hasattr(dataset, opt_ev_attr) and isinstance(getattr(dataset, opt_ev_attr, None), list):
            setattr(view, opt_ev_attr, [
                r for r in (getattr(dataset, opt_ev_attr) or ())
                if isinstance(r, Mapping) and row_within_historical_cutoff(r, cutoff, cutoff_ymd)
            ])
    for attr in ("master_rows", "foreign_rows", "roster_ledger", "registration_time_slices"):
        setattr(view, attr, [
            r for r in (getattr(dataset, attr, ()) or ())
            if isinstance(r, Mapping) and row_within_historical_cutoff(r, cutoff, cutoff_ymd, ("effective_from", "effective_at", "valid_from", "as_of_date"))
        ])

    filt_persons: List[Dict[str, Any]] = []
    for p in (getattr(dataset, "persons", ()) or ()):
        if not isinstance(p, Mapping) or not row_within_historical_cutoff(p, cutoff, cutoff_ymd, date_keys=()):
            continue
        p_copy = dict(p)
        if isinstance(p.get("role_tenures"), list):
            p_copy["role_tenures"] = [
                rt for rt in p["role_tenures"]
                if isinstance(rt, Mapping) and row_within_historical_cutoff(rt, cutoff, cutoff_ymd, ("effective_from", "valid_from", "start_date"))
            ]
        filt_persons.append(p_copy)
    view.persons = filt_persons
    view._person_by_uid = {p["person_uid"]: p for p in filt_persons if p.get("person_uid")}
    view.by_person_uid = MappingProxyType(view._person_by_uid)
    view.by_org_season = view._build_org_season_index()
    return view


_KNOWN_MAT_EQUIV_DOMAINS = frozenset({
    "game_logs",
    "match_results",
    "season_stats",
    "club_season_standings",
    "injury_availability_events",
    "roster_change_events",
})

_MAT_SANITIZE_EXACT_KEYS = frozenset({
    "internal_verbatim_or_note",
    "internal_clue",
    "needs_source_note",
    "attribute_provenance",
    "provenance",
    "source_file",
    "raw_full_text",
    "_linking_excerpt",
    "quote_anchors",
    "quote_span",
})


def _value_has_public_sanitize_sensitivity(
    val: Any,
    *,
    file_ext_re: Any,
    marker_substrings: Tuple[str, ...],
    public_excerpt_max: int,
) -> bool:
    """Fast check for any key/value/status that `_sanitize_value_for_tier(..., 'public')` could alter."""
    if isinstance(val, Mapping):
        st = str(val.get("status") or val.get("verification_status") or "").strip().upper()
        if st in ("NEEDS_SOURCE", "INTERNAL_CLUE"):
            return True
        for k, v in val.items():
            kl = k.lower() if type(k) is str else str(k).lower()
            if kl in _MAT_SANITIZE_EXACT_KEYS or "internal" in kl or "needs_source" in kl:
                return True
            if kl == "short_excerpt" and isinstance(v, str) and len(v) > public_excerpt_max:
                return True
            if v is not None and type(v) is not int and type(v) is not float and type(v) is not bool:
                if _value_has_public_sanitize_sensitivity(
                    v,
                    file_ext_re=file_ext_re,
                    marker_substrings=marker_substrings,
                    public_excerpt_max=public_excerpt_max,
                ):
                    return True
        return False
    if isinstance(val, list):
        for el in val:
            if el is None:
                return True
            if type(el) is not int and type(el) is not float and type(el) is not bool:
                if _value_has_public_sanitize_sensitivity(
                    el,
                    file_ext_re=file_ext_re,
                    marker_substrings=marker_substrings,
                    public_excerpt_max=public_excerpt_max,
                ):
                    return True
        return False
    if isinstance(val, str):
        if file_ext_re.search(val):
            return True
        for m in marker_substrings:
            if m in val:
                return True
    return False


def can_reuse_public_materialized_for_tier(
    dataset: Any,
    tier: str,
    domains: Tuple[str, ...] = ("game_logs", "match_results", "season_stats"),
) -> bool:
    """Return True when `materialized_analytics` is epoch-fresh and output-equivalent for `tier`.

    Checks (1) dataset `_mutation_epoch()` freshness against `_materialized_analytics_epoch`
    for ALL tiers (including `public`), (2) epoch-keyed equivalence cache, and (3) both row
    visibility AND final `_sanitize_value_for_tier` / injury projection equality across all
    consumed domains (conservatively returning False on any divergence or unknown domain).
    """
    if not domains or any(d not in _KNOWN_MAT_EQUIV_DOMAINS for d in domains):
        return False

    mat_doc = getattr(dataset, "materialized_analytics", None)
    if not isinstance(mat_doc, Mapping):
        return False
    from ..refresh_stages.materialized_views import MATERIALIZED_VIEWS_IMPL_VERSION, MATERIALIZED_VIEWS_SCHEMA

    if (
        str(mat_doc.get("schema") or "").strip() != MATERIALIZED_VIEWS_SCHEMA
        or str(mat_doc.get("impl_version") or "").strip() != MATERIALIZED_VIEWS_IMPL_VERSION
    ):
        return False

    epoch_fn = getattr(dataset, "_mutation_epoch", None)
    cur_epoch = epoch_fn() if callable(epoch_fn) else None
    mat_epoch = getattr(dataset, "_materialized_analytics_epoch", None)
    if cur_epoch is not None and mat_epoch is not None and cur_epoch != mat_epoch:
        return False

    t = str(tier or "public").strip().lower()
    if t == "public":
        return True
    if t not in ("club_media", "club_scout", "owner"):
        return False

    cache = getattr(dataset, "_mat_public_equiv_cache", None)
    if not isinstance(cache, dict):
        cache = {}
        try:
            setattr(dataset, "_mat_public_equiv_cache", cache)
        except Exception:
            pass
    cache_key = (cur_epoch, t, tuple(domains))
    if cache_key in cache:
        return bool(cache[cache_key])

    from .tier_guardrails import (
        PUBLIC_EXCERPT_MAX_CHARS,
        _INTERNAL_FILE_EXT_RE,
        _INTERNAL_MARKER_SUBSTRINGS,
        _sanitize_value_for_tier,
        standings_visible_to_tier,
        stat_visible_to_tier,
    )

    def _row_proj_differs(row: Mapping[str, Any], *, ignore_top_provenance: bool = False) -> bool:
        target: Mapping[str, Any] = row
        if ignore_top_provenance and "provenance" in row:
            target = {k: v for k, v in row.items() if k != "provenance"}
        if not _value_has_public_sanitize_sensitivity(
            target,
            file_ext_re=_INTERNAL_FILE_EXT_RE,
            marker_substrings=_INTERNAL_MARKER_SUBSTRINGS,
            public_excerpt_max=PUBLIC_EXCERPT_MAX_CHARS,
        ):
            return False
        raw_d = dict(target)
        return _sanitize_value_for_tier(raw_d, t) != _sanitize_value_for_tier(raw_d, "public")

    equiv = True
    for dom in domains:
        rows = getattr(dataset, dom, ()) or ()
        if dom in ("game_logs", "match_results", "season_stats"):
            for r in rows:
                if not isinstance(r, Mapping):
                    continue
                v_t = stat_visible_to_tier(r, t)
                v_p = stat_visible_to_tier(r, "public")
                if v_t != v_p or (v_t and _row_proj_differs(r, ignore_top_provenance=True)):
                    equiv = False
                    break
        elif dom == "club_season_standings":
            from ..evidence_search import extract_standing_fields

            for r in rows:
                if not isinstance(r, Mapping):
                    continue
                v_t = standings_visible_to_tier(r, t)
                v_p = standings_visible_to_tier(r, "public")
                if v_t != v_p or (
                    v_t
                    and (
                        _row_proj_differs(r, ignore_top_provenance=True)
                        or any(x is None for x in extract_standing_fields(r))
                    )
                ):
                    equiv = False
                    break
        elif dom == "injury_availability_events":
            from .availability_and_injuries import injury_event_visible_to_tier, project_injury_event_for_tier
            for r in rows:
                if not isinstance(r, Mapping):
                    continue
                v_t = injury_event_visible_to_tier(r, t)
                v_p = injury_event_visible_to_tier(r, "public")
                if v_t != v_p:
                    equiv = False
                    break
                if v_t:
                    proj_t = project_injury_event_for_tier(r, t)
                    proj_p = project_injury_event_for_tier(r, "public")
                    if proj_t != proj_p or _row_proj_differs(proj_t):
                        equiv = False
                        break
        elif dom == "roster_change_events":
            for r in rows:
                if isinstance(r, Mapping) and _row_proj_differs(r):
                    equiv = False
                    break
        else:
            equiv = False
        if not equiv:
            break
    cache[cache_key] = equiv
    return equiv
