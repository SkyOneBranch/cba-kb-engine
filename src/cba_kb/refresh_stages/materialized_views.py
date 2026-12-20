"""Generational materialized analytics precomputation (REQ-290 E2).

Precomputes strictly public-safe hot views during `refresh-instance-shards`:
- `team_profile`
- `player_form` (club-level)
- `team_leaders`
- `daily_slate`

100% Python stdlib, deterministic, INV-17 public-safe sanitized, fingerprinted for dirty_cache reuse.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import date as _date, timedelta as _timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..common import atomic, canonical_json_bytes
from ..mcp_auth import AuthContext
from ..mcp_domains.dataset import KnowledgeDataset
from ..mcp_domains.thick_query_views import compute_daily_slate, compute_team_leaders
from ..mcp_domains.tier_guardrails import _sanitize_value_for_tier, standings_visible_to_tier

MATERIALIZED_VIEWS_FILENAME = "materialized_analytics_v1.json"
MATERIALIZED_VIEWS_SCHEMA = "cba-kb.materialized-analytics.v1"
MATERIALIZED_VIEWS_IMPL_VERSION = "v2.9.0-r8"

_FINGERPRINT_SKIP_DIRS = frozenset({"__pycache__"})
_FINGERPRINT_EXACT_NAMES = frozenset({
    "person_registry.json",
    "person_bio_profiles.json",
    "organization_profiles.json",
    "master_rows.jsonl",
    "master_rows.json",
    "foreign_rows.jsonl",
    "foreign_rows.json",
    "master.csv",
    "match_results.jsonl",
    "match_results.json",
    "game_logs.jsonl",
    "game_logs.json",
    "career_stats.jsonl",
    "career_stats.json",
    "club_season_standings.jsonl",
    "club_season_standings.json",
    "club_season_roster_ledger.jsonl",
    "club_season_roster_ledger.json",
    "roster_ledger.jsonl",
    "roster_ledger.json",
    "registration_time_slices.jsonl",
    "registration_time_slices.json",
    "roster_change_events.jsonl",
    "roster_change_events.json",
    "injury_availability_events.jsonl",
    "injury_availability_events.json",
    "official_events.jsonl",
    "official_events.json",
    "role_tenures.jsonl",
    "role_tenures.json",
    "coach_role_facets.json",
    "shenzhen_pilot_context.json",
    "club_context.json",
    "club_pack.json",
    "club_contexts.jsonl",
    "pinyin_lookup.json",
    "active_status_reconcile_signals.json",
    "public_rights_revocations.jsonl",
    "revocations.jsonl",
    "source_deletions.jsonl",
    "deletions.jsonl",
    "identity_links.jsonl",
    "identity_unmerge_ledger.jsonl",
    "canonical_facts.json",
    "operational_checkpoint.json",
    "coverage_ledger.json",
})
_CHECKPOINT_SEMANTIC_KEYS = (
    "target_season",
    "observed_until",
    "data_as_of_date",
    "official_events_enabled",
    "has_v33_injury_extension",
)
_COVERAGE_LEDGER_SEMANTIC_KEYS = ("observed_until",)


def _is_materialized_dependency(rel_parts: Tuple[str, ...]) -> bool:
    """Mirror dataset_optional_domains.py loaders (both root and nested subdirectories)."""
    if not rel_parts:
        return False
    fname_low = rel_parts[-1].lower()
    if fname_low == MATERIALIZED_VIEWS_FILENAME:
        return False
    parent_names = {part.lower() for part in rel_parts[:-1]}
    if parent_names & _FINGERPRINT_SKIP_DIRS:
        return False
    if fname_low in _FINGERPRINT_EXACT_NAMES:
        return True
    if "game_logs" in parent_names and (fname_low.endswith(".json") or fname_low.endswith(".jsonl")):
        return True
    if "game_logs_by_season" in parent_names and fname_low.endswith(".jsonl"):
        return True
    if fname_low.startswith("season_stats") and (fname_low.endswith(".json") or fname_low.endswith(".jsonl")):
        return True
    if fname_low.endswith(".csv") and ("domestic" in fname_low or "foreign" in fname_low):
        return True
    return False


def _parse_iso_ymd_opt(raw: Any) -> Optional[_date]:
    s = str(raw or "").strip()[:10]
    if len(s) != 10:
        return None
    try:
        return _date.fromisoformat(s)
    except ValueError:
        return None


def _is_allowed_staging_member(rel_posix: str) -> bool:
    from ..club_sharding import _is_excluded_bundle_source_rel, _is_forbidden_shard_member
    from ..mcp_domains.dataset import _is_forbidden_bundle_path

    return (
        rel_posix not in ("manifest.json", ".identity-links.lock")
        and not _is_excluded_bundle_source_rel(rel_posix)
        and not _is_forbidden_bundle_path(rel_posix)
        and not _is_forbidden_shard_member(rel_posix)
    )


def compute_materialized_views_fingerprint(staging_dir: Path) -> str:
    """Compute deterministic SHA-256 fingerprint over all allowed dataset dependency files in staging_dir."""
    from ..file_handoff import pin_snapshot, read_member, snapshot_paths, verified_snapshot

    root = Path(staging_dir)
    h = hashlib.sha256()
    h.update(f"materialized_analytics_v1:{MATERIALIZED_VIEWS_IMPL_VERSION}\n".encode("utf-8"))
    if root.is_dir() or root.is_symlink():
        pinned = pin_snapshot(root)
        paths = sorted(snapshot_paths(pinned))
        if (pinned / "manifest.json").is_file():
            verified_snapshot(pinned, paths)
            h.update(b"manifest.json:")
            h.update(hashlib.sha256(read_member(pinned, "manifest.json")).hexdigest().encode("ascii"))
            h.update(b"\n")
        for rel_posix in paths:
            if not _is_allowed_staging_member(rel_posix):
                continue
            parts = PurePosixPath(rel_posix).parts
            if not _is_materialized_dependency(parts):
                continue
            h.update(rel_posix.encode("utf-8"))
            h.update(b":")
            raw = read_member(pinned, rel_posix)
            fname_low = parts[-1].lower() if parts else ""
            if fname_low == "operational_checkpoint.json":
                try:
                    cp_obj = json.loads(raw.decode("utf-8"))
                    if isinstance(cp_obj, Mapping):
                        raw = canonical_json_bytes({k: cp_obj.get(k) for k in _CHECKPOINT_SEMANTIC_KEYS})
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    pass
            elif fname_low == "coverage_ledger.json":
                try:
                    cov_obj = json.loads(raw.decode("utf-8"))
                    if isinstance(cov_obj, Mapping):
                        raw = canonical_json_bytes({k: cov_obj.get(k) for k in _COVERAGE_LEDGER_SEMANTIC_KEYS})
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    pass
            h.update(hashlib.sha256(raw).hexdigest().encode("ascii"))
            h.update(b"\n")
    return h.hexdigest()


def _is_valid_reusable_materialized_payload(parsed_prev: Any, expected_fp: str) -> bool:
    """Strictly validate cached materialized payload (outer + inner view schemas; fail-closed -> rebuild)."""
    if not isinstance(parsed_prev, Mapping):
        return False
    if parsed_prev.get("schema") != MATERIALIZED_VIEWS_SCHEMA:
        return False
    if parsed_prev.get("visibility") != "public_safe":
        return False
    if parsed_prev.get("impl_version") != MATERIALIZED_VIEWS_IMPL_VERSION:
        return False
    if parsed_prev.get("input_fingerprint") != expected_fp or parsed_prev.get("fingerprint") != expected_fp:
        return False
    for req_key in ("team_profile", "player_form", "team_leaders", "daily_slate"):
        if not isinstance(parsed_prev.get(req_key), Mapping):
            return False
    for k, v in parsed_prev["team_profile"].items():
        if not (isinstance(k, str) and "|" in k and isinstance(v, Mapping) and isinstance(v.get("organization_id"), str)):
            return False
    for k, v in parsed_prev["player_form"].items():
        if not (isinstance(k, str) and "|" in k and isinstance(v, Mapping) and isinstance(v.get("players"), list)):
            return False
    for k, v in parsed_prev["team_leaders"].items():
        if not (isinstance(k, str) and "|" in k and isinstance(v, Mapping) and v.get("mode") == "team_leaders" and isinstance(v.get("leaders"), list)):
            return False
    for k, v in parsed_prev["daily_slate"].items():
        if not (_parse_iso_ymd_opt(k) is not None and isinstance(v, Mapping) and v.get("mode") == "daily_slate" and isinstance(v.get("games"), list)):
            return False
    raw_obs = parsed_prev.get("observed_until")
    obs_s = str(raw_obs).strip() if raw_obs is not None else ""
    if obs_s and obs_s.lower() != "unknown":
        obs_d = _parse_iso_ymd_opt(obs_s)
        if obs_d is None:
            return False
        slates = parsed_prev["daily_slate"]
        for delta in range(-3, 4):
            if (obs_d + _timedelta(days=delta)).isoformat() not in slates:
                return False
    return True


def build_materialized_analytics(
    staging_dir: Path,
    *,
    previous_mat_path: Optional[Path] = None,
    previous_fingerprint: Optional[str] = None,
    previous_content_sha256: Optional[str] = None,
    max_slate_dates: int = 30,
) -> Tuple[Dict[str, Any], bool]:
    """Build or reuse `materialized_analytics_v1.json` in `staging_dir`.

    Returns `(summary_dict, reused_bool)`.
    """
    fp = compute_materialized_views_fingerprint(staging_dir)
    out_path = staging_dir / MATERIALIZED_VIEWS_FILENAME

    # Fast reuse only when fingerprint, trusted content_sha256, and strict inner schema all pass
    if (
        previous_fingerprint
        and previous_fingerprint == fp
        and isinstance(previous_content_sha256, str)
        and len(previous_content_sha256) == 64
        and previous_mat_path is not None
        and previous_mat_path.is_file()
        and not previous_mat_path.is_symlink()
    ):
        raw_prev: Optional[bytes] = None
        parsed_prev = None
        try:
            raw_prev = previous_mat_path.read_bytes()
            if hashlib.sha256(raw_prev).hexdigest() == previous_content_sha256:
                parsed_prev = json.loads(raw_prev.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            parsed_prev = None
        if raw_prev is not None and _is_valid_reusable_materialized_payload(parsed_prev, fp):
            atomic(out_path, raw_prev)
            return {
                "schema": MATERIALIZED_VIEWS_SCHEMA,
                "input_fingerprint": fp,
                "content_sha256": previous_content_sha256,
                "reused": True,
                "team_profile_count": len(parsed_prev["team_profile"]),
                "player_form_count": len(parsed_prev["player_form"]),
                "team_leaders_count": len(parsed_prev["team_leaders"]),
                "daily_slate_count": len(parsed_prev["daily_slate"]),
            }, True

    from ..file_handoff import (
        legacy_collector_digest,
        pin_snapshot,
        read_member,
        snapshot_paths,
        validate_originals,
        verified_snapshot,
    )
    from ..mcp_domains.dataset import _is_forbidden_bundle_path

    _root = pin_snapshot(staging_dir)
    _paths = sorted(snapshot_paths(_root))
    if (_root / "manifest.json").is_file():
        _source_manifest, _verified = verified_snapshot(_root, _paths)
        _all_files: Dict[str, bytes] = {
            rel: _verified[rel] if _source_manifest else read_member(_root, rel)
            for rel in _paths
            if rel not in ("manifest.json", ".identity-links.lock") and not _is_forbidden_bundle_path(rel)
        }
        legacy_collector_digest(_all_files.get("collector_shard_manifest.json"))
        validate_originals(_all_files, allow_legacy_txt_gap=_source_manifest is None)
        _files = {rel: blob for rel, blob in _all_files.items() if _is_allowed_staging_member(rel)}
        ds = KnowledgeDataset._from_file_map(
            _files,
            chunks_manifest_attested=bool(_source_manifest and "evidence_chunks.jsonl" in _verified),
            from_engine_shard=False,
        )
    else:
        _files = {
            rel: read_member(_root, rel)
            for rel in _paths
            if _is_allowed_staging_member(rel)
        }
        ds = KnowledgeDataset._from_file_map(
            _files,
            audited_shards=True,
            from_engine_shard=True,
        )
    # Ensure live compute (never self-read stale cache)
    ds.materialized_analytics = None
    pub_auth = AuthContext(
        effective_tier="public",
        client_kind="engine-materializer",
        principal_masked="system:materializer",
        authenticated=True,
    )

    cp = ds.operational_checkpoint if isinstance(ds.operational_checkpoint, Mapping) else {}
    target_season = str(cp.get("target_season") or "").strip()
    if not target_season:
        seasons = sorted({
            str(m.get("season") or "").strip()
            for m in (ds.match_results or ())
            if isinstance(m, Mapping) and str(m.get("season") or "").strip()
        })
        target_season = seasons[-1] if seasons else ""
    observed_until = str(cp.get("observed_until") or cp.get("data_as_of_date") or "").strip()[:10]

    # Collect club org IDs (exclude league org)
    club_oids: List[str] = []
    for org in ds.organizations or ():
        if not isinstance(org, Mapping):
            continue
        oid = str(org.get("organization_id") or "").strip().upper()
        otype = str(org.get("org_type") or "").strip().upper()
        if not oid or oid == "ORG-CBA-LEAGUE" or otype == "LEAGUE":
            continue
        club_oids.append(oid)
    club_oids = sorted(set(club_oids))

    standings_by_org_season: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    for sr in getattr(ds, "club_season_standings", ()) or ():
        if isinstance(sr, Mapping) and standings_visible_to_tier(sr, "public"):
            o_s = str(sr.get("organization_id") or "").strip().upper()
            s_s = str(sr.get("season") or "").strip()
            if o_s and s_s:
                standings_by_org_season[(o_s, s_s)] = sr

    team_profiles: Dict[str, Any] = {}
    player_forms: Dict[str, Any] = {}
    team_leaders: Dict[str, Any] = {}

    season_variants: List[Optional[str]] = [target_season, None] if target_season else [None]
    for oid in club_oids:
        for s_val in season_variants:
            k = f"{oid}|{s_val or ''}"
            tp = ds.tool_get_team_profile({"club": oid, **({"season": s_val} if s_val else {})}, pub_auth)
            team_profiles[k] = _sanitize_value_for_tier(tp, "public")
            pf = ds.tool_get_player_form({"club": oid, **({"season": s_val} if s_val else {})}, pub_auth)
            player_forms[k] = _sanitize_value_for_tier(pf, "public")
        if target_season:
            tl = compute_team_leaders(
                ds,
                club=oid,
                season=target_season,
                sort_by="minutes",
                min_games=None,
                active_roster_only=True,
                limit=None,
                as_of=None,
                as_of_game=None,
                tier="public",
                bypass_materialized=True,
                _unbounded_materialization=True,
            )
            team_leaders[f"{oid}|{target_season}"] = _sanitize_value_for_tier(tl, "public")

    # Precompute daily_slate for observed_until +/- 3 calendar days (all 7 days incl. empty days)
    # plus up to max_slate_dates latest distinct game dates (deterministic fallback if observed_until invalid).
    all_dates = sorted({
        _d.isoformat()
        for m in (ds.match_results or ())
        if isinstance(m, Mapping) and (_d := _parse_iso_ymd_opt(m.get("game_date"))) is not None
    })
    obs_d = _parse_iso_ymd_opt(observed_until)
    if obs_d is None and all_dates:
        obs_d = _parse_iso_ymd_opt(all_dates[-1])
        observed_until = all_dates[-1]
    elif obs_d is not None:
        observed_until = obs_d.isoformat()
    else:
        observed_until = ""
    slate_dates = list(all_dates[-max_slate_dates:]) if len(all_dates) > max_slate_dates else list(all_dates)
    if obs_d is not None:
        for delta in range(-3, 4):
            slate_dates.append((obs_d + _timedelta(days=delta)).isoformat())
    slate_dates = sorted(set(slate_dates))

    daily_slates: Dict[str, Any] = {}
    for d in slate_dates:
        sl = compute_daily_slate(
            ds,
            active_on_date=d,
            club=None,
            season=None,
            tier="public",
            standings_by_org_season=standings_by_org_season,
            bypass_materialized=True,
        )
        daily_slates[d] = _sanitize_value_for_tier(sl, "public")

    payload: Dict[str, Any] = {
        "schema": MATERIALIZED_VIEWS_SCHEMA,
        "visibility": "public_safe",
        "impl_version": MATERIALIZED_VIEWS_IMPL_VERSION,
        "fingerprint": fp,
        "input_fingerprint": fp,
        "target_season": target_season,
        "observed_until": observed_until,
        "team_profile": team_profiles,
        "player_form": player_forms,
        "team_leaders": team_leaders,
        "daily_slate": daily_slates,
    }
    payload_bytes = canonical_json_bytes(payload)
    content_sha256 = hashlib.sha256(payload_bytes).hexdigest()
    atomic(out_path, payload_bytes)
    return {
        "schema": MATERIALIZED_VIEWS_SCHEMA,
        "input_fingerprint": fp,
        "content_sha256": content_sha256,
        "reused": False,
        "team_profile_count": len(team_profiles),
        "player_form_count": len(player_forms),
        "team_leaders_count": len(team_leaders),
        "daily_slate_count": len(daily_slates),
    }, False
