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
MATERIALIZED_VIEWS_IMPL_VERSION = "v2.9.4"

_MATERIALIZED_PUBLIC_URS = frozenset({"PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED"})
_MATERIALIZED_BLOCKED_EPISTEMIC = frozenset({
    "INTERNAL_RECORD",
    "INTERNAL_CLUE",
    "REVOKED",
    "DISPUTED_CONFLICT",
    "RETRACTED",
})


def _is_public_materialized_envelope(row: Any) -> bool:
    """Strict INV-17 public-core filter for envelopes embedded in materialized_analytics_v1.json."""
    if not isinstance(row, Mapping):
        return False
    vis = str(row.get("visibility") or "").strip().lower()
    if vis and vis != "public_safe":
        return False
    ep = str(row.get("epistemic_status") or "").strip().upper()
    if ep in _MATERIALIZED_BLOCKED_EPISTEMIC:
        return False
    if row.get("public_export_allowed") is False:
        return False
    rts = row.get("rights")
    if isinstance(rts, Mapping) and rts.get("public_export_allowed") is False:
        return False
    sd = str(row.get("sensitivity_domain") or "").strip().lower()
    if sd and sd != "public":
        return False
    urs = str(row.get("usage_rights_stage") or "").strip().upper()
    if urs and urs not in _MATERIALIZED_PUBLIC_URS:
        return False
    if str(row.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-"):
        return False
    puids = row.get("person_uids")
    if isinstance(puids, list) and any(str(u or "").strip().upper().startswith("PERS-GRASS-") for u in puids):
        return False
    return True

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
    "changes_ledger.json",
    "source_health.json",
    "quarantined_games.jsonl",
    "quarantined_games.json",
    "fan_pulse.jsonl",
    "career_calibration_ledger.jsonl",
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


def compute_materialized_views_fingerprint(
    staging_dir: Path,
    *,
    history_manifest_sha256: Optional[str] = None,
    cbanet_manifest_sha256: Optional[str] = None,
    fiba_manifest_sha256: Optional[str] = None,
    calibration_ledger_sha256: Optional[str] = None,
) -> str:
    """Compute deterministic SHA-256 fingerprint over all allowed dataset dependency files in staging_dir."""
    from .. import __version__ as _mv_pkg_ver
    from ..file_handoff import pin_snapshot, read_member, snapshot_paths, verified_snapshot

    root = Path(staging_dir)
    h = hashlib.sha256()
    h.update(f"materialized_analytics_v1:{MATERIALIZED_VIEWS_IMPL_VERSION}:eng={_mv_pkg_ver}:hist={history_manifest_sha256 or 'unmounted'}:cbanet={cbanet_manifest_sha256 or 'unmounted'}:fiba={fiba_manifest_sha256 or 'unmounted'}:cal={calibration_ledger_sha256 or 'unmounted'}\n".encode("utf-8"))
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
            elif fname_low == "changes_ledger.json":
                try:
                    cl_obj = json.loads(raw.decode("utf-8"))
                    if isinstance(cl_obj, Mapping):
                        raw = canonical_json_bytes({
                            "stat_corrections_by_game_id": cl_obj.get("stat_corrections_by_game_id") or {},
                        })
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
    for req_key in ("team_profile", "player_form", "team_leaders", "daily_slate", "game_dossier"):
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
    history_snapshot_dir: Optional[Path | str] = None,
    cbanet_snapshot_dir: Optional[Path | str] = None,
    fiba_snapshot_dir: Optional[Path | str] = None,
    instance_dir: Optional[Path | str] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Build or reuse `materialized_analytics_v1.json` in `staging_dir`.

    Returns `(summary_dict, reused_bool)`.
    """
    from .. import __version__ as _mv_pkg_ver
    from .cbanet_multi_mount import build_cbanet_mv_state, cbanet_mv_fingerprint_token, extract_cbanet_summary_fields, probe_approved_cbanet_mount
    from .historical_mount_bridge import (
        HISTORICAL_PROJECTION_VERSION,
        build_historical_archive_projection,
        probe_approved_history_mount,
    )

    hist_probe = probe_approved_history_mount(
        instance_dir=instance_dir or staging_dir,
        history_snapshot_dir=history_snapshot_dir,
    )
    cbanet_probe = probe_approved_cbanet_mount(instance_dir=instance_dir or staging_dir, cbanet_snapshot_dir=cbanet_snapshot_dir)
    from .fiba_national_mount import build_fiba_mv_state, extract_fiba_summary_fields, probe_approved_fiba_mount
    fiba_probe = probe_approved_fiba_mount(instance_dir=instance_dir or staging_dir, fiba_snapshot_dir=fiba_snapshot_dir)
    from .milestone_calibration_bridge import probe_career_calibration_ledger
    cal_probe = probe_career_calibration_ledger(staging_dir, history_snapshot_dir=history_snapshot_dir)
    if not cal_probe["present"] and instance_dir is not None and Path(instance_dir) != staging_dir:
        cal_probe = probe_career_calibration_ledger(instance_dir, history_snapshot_dir=history_snapshot_dir)
    fp = compute_materialized_views_fingerprint(
        staging_dir,
        history_manifest_sha256=hist_probe.get("history_manifest_sha256"),
        cbanet_manifest_sha256=cbanet_mv_fingerprint_token(cbanet_probe),
        fiba_manifest_sha256=fiba_probe.get("fiba_manifest_sha256"),
        calibration_ledger_sha256=cal_probe.get("sha256"),
    )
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
            _prev_ha = parsed_prev.get("historical_archive") if isinstance(parsed_prev.get("historical_archive"), Mapping) else {}
            _ha_mounted = bool(_prev_ha.get("mounted")) if _prev_ha else bool(hist_probe.get("historical_archive_mounted"))
            _ha_sha = _prev_ha.get("history_manifest_sha256") if _prev_ha else hist_probe.get("history_manifest_sha256")
            _ha_cut = _prev_ha.get("cutoff_season") if _prev_ha else hist_probe.get("cutoff_season")
            _ha_qc = dict(_prev_ha.get("quality_counts") or {}) if _prev_ha else dict(hist_probe.get("quality_counts") or {})
            return {
                "schema": MATERIALIZED_VIEWS_SCHEMA,
                "input_fingerprint": fp,
                "content_sha256": previous_content_sha256,
                "reused": True,
                "reused_clubs": len({k.split("|", 1)[0] for k in parsed_prev["team_profile"]}),
                "team_profile_count": len(parsed_prev["team_profile"]),
                "player_form_count": len(parsed_prev["player_form"]),
                "team_leaders_count": len(parsed_prev["team_leaders"]),
                "daily_slate_count": len(parsed_prev["daily_slate"]),
                "historical_archive_mounted": _ha_mounted,
                "history_manifest_sha256": _ha_sha,
                "historical_archive_cutoff_season": _ha_cut,
                "historical_archive_quality_counts": _ha_qc,
                **extract_cbanet_summary_fields(parsed_prev, cbanet_probe),
                **extract_fiba_summary_fields(parsed_prev, fiba_probe),
                "career_calibration_ledger_sha256": (parsed_prev.get("career_calibration_index") or {}).get("ledger_sha256") if isinstance(parsed_prev.get("career_calibration_index"), Mapping) else None,
                "career_calibration_entry_count": int((parsed_prev.get("career_calibration_index") or {}).get("entry_count") or 0) if isinstance(parsed_prev.get("career_calibration_index"), Mapping) else 0,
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
    # Ensure live compute (never self-read stale cache) & strip non-public-core envelopes (INV-17)
    ds.materialized_analytics = None
    ds._skip_tactical_enrichment = True
    for _env_attr in ("content_envelopes", "social_posts", "news_articles"):
        _raw_env_rows = getattr(ds, _env_attr, None)
        if isinstance(_raw_env_rows, list):
            setattr(ds, _env_attr, [r for r in _raw_env_rows if _is_public_materialized_envelope(r)])
        elif isinstance(_raw_env_rows, tuple):
            setattr(ds, _env_attr, tuple(r for r in _raw_env_rows if _is_public_materialized_envelope(r)))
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

    # Load previous materialized payload for per-club reuse on localized updates (ENG-291-E1)
    prev_mat_doc: Optional[Mapping[str, Any]] = None
    if previous_mat_path is not None and previous_mat_path.is_file() and not previous_mat_path.is_symlink():
        try:
            _raw_pm = previous_mat_path.read_bytes()
            if (
                not previous_content_sha256
                or hashlib.sha256(_raw_pm).hexdigest() == previous_content_sha256
            ):
                _parsed_pm = json.loads(_raw_pm.decode("utf-8"))
                if (
                    isinstance(_parsed_pm, Mapping)
                    and _parsed_pm.get("schema") == MATERIALIZED_VIEWS_SCHEMA
                    and _parsed_pm.get("impl_version") == MATERIALIZED_VIEWS_IMPL_VERSION
                    and isinstance(_parsed_pm.get("club_fingerprints"), Mapping)
                ):
                    prev_mat_doc = _parsed_pm
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            prev_mat_doc = None

    hist_proj_san: Optional[Dict[str, Any]] = None
    if isinstance(prev_mat_doc, Mapping):
        _prev_ha = prev_mat_doc.get("historical_archive")
        if (
            isinstance(_prev_ha, Mapping)
            and prev_mat_doc.get("engine_version") == _mv_pkg_ver
            and _prev_ha.get("projection_version") == HISTORICAL_PROJECTION_VERSION
            and bool(_prev_ha.get("mounted")) == bool(hist_probe.get("historical_archive_mounted"))
            and _prev_ha.get("history_manifest_sha256") == hist_probe.get("history_manifest_sha256")
            and _prev_ha.get("mount_status") == hist_probe.get("mount_status")
        ):
            hist_proj_san = dict(_prev_ha)
    if hist_proj_san is None:
        hist_proj = build_historical_archive_projection(
            instance_dir=instance_dir or staging_dir,
            history_snapshot_dir=history_snapshot_dir,
            precomputed_probe=hist_probe,
        )
        hist_proj_san = _sanitize_value_for_tier(hist_proj, "public")
    ds._live_historical_archive_cache = hist_proj_san
    cbanet_proj_san, fan_pulse_idx = build_cbanet_mv_state(staging_dir, instance_dir or staging_dir, cbanet_snapshot_dir, cbanet_probe, prev_mat_doc, _mv_pkg_ver, _sanitize_value_for_tier)
    ds._live_cbanet_archive_cache, ds._live_fan_pulse_index_cache = cbanet_proj_san, fan_pulse_idx
    fiba_proj_san = build_fiba_mv_state(staging_dir, instance_dir or staging_dir, fiba_snapshot_dir, fiba_probe, prev_mat_doc, _mv_pkg_ver, _sanitize_value_for_tier)
    ds._live_fiba_national_cache = fiba_proj_san
    from .milestone_calibration_bridge import build_calibration_mv_state
    cal_idx_san, cal_summary = build_calibration_mv_state(staging_dir, instance_dir or staging_dir, history_snapshot_dir, _sanitize_value_for_tier)
    ds._live_career_calibration_cache = cal_idx_san

    _b_matches: Dict[str, List[Mapping[str, Any]]] = {}
    for _m in ds.match_results or ():
        if type(_m) is dict or isinstance(_m, Mapping):
            _ho = str(_m.get("home_org_id") or "").strip().upper()
            _ao = str(_m.get("away_org_id") or "").strip().upper()
            if _ho:
                _b_matches.setdefault(_ho, []).append(_m)
            if _ao and _ao != _ho:
                _b_matches.setdefault(_ao, []).append(_m)
    _b_logs: Dict[str, List[Mapping[str, Any]]] = {}
    for _g in ds.game_logs or ():
        if type(_g) is dict or isinstance(_g, Mapping):
            _go = str(_g.get("organization_id") or _g.get("team_id") or "").strip().upper()
            if _go:
                _b_logs.setdefault(_go, []).append(_g)
    _b_stats: Dict[str, List[Mapping[str, Any]]] = {}
    for _s in ds.season_stats or ():
        if type(_s) is dict or isinstance(_s, Mapping):
            _so = str(_s.get("organization_id") or _s.get("team_id") or "").strip().upper()
            if _so:
                _b_stats.setdefault(_so, []).append(_s)
    _b_roster: Dict[str, List[Mapping[str, Any]]] = {}
    for _r in ds.roster_ledger or ():
        if type(_r) is dict or isinstance(_r, Mapping):
            _ro = str(_r.get("organization_id") or "").strip().upper()
            if _ro:
                _b_roster.setdefault(_ro, []).append(_r)
    _b_inj: Dict[str, List[Mapping[str, Any]]] = {}
    for _e in getattr(ds, "injury_availability_events", ()) or ():
        if type(_e) is dict or isinstance(_e, Mapping):
            _eo = str(_e.get("organization_id") or "").strip().upper()
            if _eo:
                _b_inj.setdefault(_eo, []).append(_e)
    _b_rce: Dict[str, List[Mapping[str, Any]]] = {}
    for _e in getattr(ds, "roster_change_events", ()) or ():
        if type(_e) is dict or isinstance(_e, Mapping):
            _eo = str(_e.get("organization_id") or "").strip().upper()
            if _eo:
                _b_rce.setdefault(_eo, []).append(_e)
    from ..game_stats import build_team_org_resolver as _mv_build_res, resolve_team_org_id as _mv_res_oid
    from ..mcp_domains.rulesets_and_slo import build_active_rulesets_summary as _mv_active_rs

    _mv_res = _mv_build_res(getattr(ds, "organizations", ()) or ())
    _b_st: Dict[str, List[Mapping[str, Any]]] = {}
    for _sr in getattr(ds, "club_season_standings", ()) or ():
        if type(_sr) is dict or isinstance(_sr, Mapping):
            _so_k = str(_sr.get("organization_id") or "").strip().upper()
            if not _so_k:
                _so_k = str(_mv_res_oid(_sr.get("organization_id"), _sr.get("club"), _sr.get("team_name"), resolver=_mv_res) or "").strip().upper()
            if _so_k:
                _b_st.setdefault(_so_k, []).append(_sr)
    _b_master: Dict[str, List[Mapping[str, Any]]] = {}
    for _mr_r in getattr(ds, "master_rows", ()) or ():
        if type(_mr_r) is dict or isinstance(_mr_r, Mapping):
            _mo_k = str(_mr_r.get("organization_id") or "").strip().upper()
            if not _mo_k:
                _mo_k = str(_mv_res_oid(_mr_r.get("organization_id"), _mr_r.get("club") or _mr_r.get("club_official"), _mr_r.get("team_name"), resolver=_mv_res) or "").strip().upper()
            if _mo_k:
                _b_master.setdefault(_mo_k, []).append(_mr_r)
    _b_foreign: Dict[str, List[Mapping[str, Any]]] = {}
    for _fr_r in getattr(ds, "foreign_rows", ()) or ():
        if type(_fr_r) is dict or isinstance(_fr_r, Mapping):
            _fo_k = str(_fr_r.get("organization_id") or "").strip().upper()
            if not _fo_k:
                _fo_k = str(_mv_res_oid(_fr_r.get("organization_id"), _fr_r.get("club") or _fr_r.get("club_official"), _fr_r.get("team_name"), resolver=_mv_res) or "").strip().upper()
            if _fo_k:
                _b_foreign.setdefault(_fo_k, []).append(_fr_r)
    _b_reg_slices: Dict[str, List[Mapping[str, Any]]] = {}
    for _rs_r in getattr(ds, "registration_time_slices", ()) or ():
        if type(_rs_r) is dict or isinstance(_rs_r, Mapping):
            _rso_k = str(_rs_r.get("organization_id") or "").strip().upper()
            if not _rso_k:
                _rso_k = str(_mv_res_oid(_rs_r.get("organization_id"), _rs_r.get("club") or _rs_r.get("club_official"), _rs_r.get("team_name"), resolver=_mv_res) or "").strip().upper()
            if _rso_k:
                _b_reg_slices.setdefault(_rso_k, []).append(_rs_r)

    def _compute_club_fp_pair(oid_c: str) -> Tuple[str, str]:
        static_payload = {
            "impl": MATERIALIZED_VIEWS_IMPL_VERSION,
            "oid": oid_c,
            "target_season": target_season,
            "org": ds.by_org_id.get(oid_c) if isinstance(ds.by_org_id, Mapping) else None,
            "matches": _b_matches.get(oid_c, ()),
            "logs": _b_logs.get(oid_c, ()),
            "stats": _b_stats.get(oid_c, ()),
            "roster": _b_roster.get(oid_c, ()),
            "master": _b_master.get(oid_c, ()),
            "foreign": _b_foreign.get(oid_c, ()),
            "reg_slices": _b_reg_slices.get(oid_c, ()),
            "inj": _b_inj.get(oid_c, ()),
            "rce": _b_rce.get(oid_c, ()),
            "standings": _b_st.get(oid_c, ()),
        }
        static_fp = hashlib.sha256(canonical_json_bytes(static_payload)).hexdigest()
        full_fp = hashlib.sha256(f"{static_fp}|obs:{observed_until}".encode("utf-8")).hexdigest()
        return full_fp, static_fp

    club_fingerprints: Dict[str, str] = {}
    club_fingerprints_static: Dict[str, str] = {}
    daily_slate_fingerprints: Dict[str, str] = {}
    game_dossier_fingerprints: Dict[str, str] = {}
    reused_clubs = 0
    prev_club_fps = prev_mat_doc.get("club_fingerprints", {}) if isinstance(prev_mat_doc, Mapping) else {}
    prev_club_fps_static = prev_mat_doc.get("club_fingerprints_static", {}) if isinstance(prev_mat_doc, Mapping) else {}
    prev_tp_map = prev_mat_doc.get("team_profile", {}) if isinstance(prev_mat_doc, Mapping) else {}
    prev_pf_map = prev_mat_doc.get("player_form", {}) if isinstance(prev_mat_doc, Mapping) else {}
    prev_tl_map = prev_mat_doc.get("team_leaders", {}) if isinstance(prev_mat_doc, Mapping) else {}
    prev_slate_map = prev_mat_doc.get("daily_slate", {}) if isinstance(prev_mat_doc, Mapping) else {}
    prev_slate_fps = prev_mat_doc.get("daily_slate_fingerprints", {}) if isinstance(prev_mat_doc, Mapping) else {}
    prev_gd_map = prev_mat_doc.get("game_dossier", {}) if isinstance(prev_mat_doc, Mapping) else {}
    prev_gd_fps = prev_mat_doc.get("game_dossier_fingerprints", {}) if isinstance(prev_mat_doc, Mapping) else {}
    prev_obs_d = str(prev_mat_doc.get("observed_until") or "").strip()[:10] if isinstance(prev_mat_doc, Mapping) else ""

    _cl_doc = getattr(ds, "changes_ledger", None)
    _stat_corrections_by_gid = (
        _cl_doc.get("stat_corrections_by_game_id")
        if isinstance(_cl_doc, Mapping) and isinstance(_cl_doc.get("stat_corrections_by_game_id"), Mapping)
        else {}
    )
    _env_digest = hashlib.sha256(
        canonical_json_bytes({
            "ce": getattr(ds, "content_envelopes", ()) or (),
            "sp": getattr(ds, "social_posts", ()) or (),
            "na": getattr(ds, "news_articles", ()) or (),
        })
    ).hexdigest()

    team_profiles: Dict[str, Any] = {}
    player_forms: Dict[str, Any] = {}
    team_leaders: Dict[str, Any] = {}

    season_variants: List[Optional[str]] = [target_season, None] if target_season else [None]
    daily_slates: Dict[str, Any] = {}
    dossier_gids: List[str] = []
    game_dossiers: Dict[str, Any] = {}
    seen_dgids: set[str] = set()

    # Precompute daily_slate for observed_until +/- 3 calendar days (all 7 days incl. empty days)
    # plus up to max_slate_dates latest distinct game dates (deterministic fallback if observed_until invalid).
    _matches_by_date: Dict[str, List[Mapping[str, Any]]] = {}
    _matches_by_gid: Dict[str, Mapping[str, Any]] = {}
    for _m_idx in ds.match_results or ():
        if type(_m_idx) is dict or isinstance(_m_idx, Mapping):
            _d_m = _parse_iso_ymd_opt(_m_idx.get("game_date"))
            if _d_m is not None:
                _matches_by_date.setdefault(_d_m.isoformat(), []).append(_m_idx)
            _g_m = str(_m_idx.get("game_id") or "").strip()
            if _g_m:
                _matches_by_gid[_g_m] = _m_idx
    all_dates = sorted(_matches_by_date.keys())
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

    _wl_by_season: Dict[str, Dict[str, List[int]]] = {}
    _distinct_seasons: set[str] = set()
    for _mr_g in ds.match_results or ():
        if type(_mr_g) is not dict and not isinstance(_mr_g, Mapping):
            continue
        _ms_g = str(_mr_g.get("season") or "").strip()
        if _ms_g:
            _distinct_seasons.add(_ms_g)
        if str(_mr_g.get("status") or "").strip().upper() != "FINAL":
            continue
        _hs_g, _as_g = _mr_g.get("home_score"), _mr_g.get("away_score")
        if not isinstance(_hs_g, (int, float)) or not isinstance(_as_g, (int, float)):
            continue
        _hi, _ai = int(_hs_g), int(_as_g)
        if _hi != _ai:
            _h_o = _mv_res_oid(_mr_g.get("home_org_id"), _mr_g.get("home_team"), _mr_g.get("home_team_name"), resolver=_mv_res)
            _a_o = _mv_res_oid(_mr_g.get("away_org_id"), _mr_g.get("away_team"), _mr_g.get("away_team_name"), resolver=_mv_res)
            _swl = _wl_by_season.setdefault(_ms_g, {})
            if _h_o:
                _swl.setdefault(_h_o, [0, 0])[0 if _hi > _ai else 1] += 1
            if _a_o:
                _swl.setdefault(_a_o, [0, 0])[0 if _ai > _hi else 1] += 1
    _above_500_by_season = {
        _s_k: sorted(_o_k for _o_k, (_w, _l) in _swl.items() if (_w + _l) > 0 and _w / (_w + _l) >= 0.5)
        for _s_k, _swl in sorted(_wl_by_season.items())
    }
    _persons_meta_fp = hashlib.sha256(canonical_json_bytes(list(ds.persons or ()))).hexdigest()
    _active_rulesets_by_season = {
        _s_k: _mv_active_rs(getattr(ds, "rulesets", ()) or (), _s_k, fallback_observed_until=observed_until)
        for _s_k in sorted(_distinct_seasons)
    }
    _quarantined_fp = hashlib.sha256(canonical_json_bytes(getattr(ds, "quarantined_games", ()) or ())).hexdigest()
    _global_sched_fp = hashlib.sha256(
        canonical_json_bytes({
            "a500": _above_500_by_season,
            "pm": _persons_meta_fp,
            "rs": _active_rulesets_by_season,
            "qg": _quarantined_fp,
        })
    ).hexdigest()

    ds._mat_form_cache = {}
    try:
        for oid in club_oids:
            cfp, cfp_static = _compute_club_fp_pair(oid)
            club_fingerprints[oid] = cfp
            club_fingerprints_static[oid] = cfp_static
            can_reuse_club = (
                isinstance(prev_club_fps, Mapping)
                and prev_club_fps.get(oid) == cfp
                and all(f"{oid}|{s_val or ''}" in prev_tp_map and f"{oid}|{s_val or ''}" in prev_pf_map for s_val in season_variants)
                and (not target_season or f"{oid}|{target_season}" in prev_tl_map)
            )
            if can_reuse_club:
                for s_val in season_variants:
                    k = f"{oid}|{s_val or ''}"
                    team_profiles[k] = prev_tp_map[k]
                    player_forms[k] = prev_pf_map[k]
                if target_season:
                    team_leaders[f"{oid}|{target_season}"] = prev_tl_map[f"{oid}|{target_season}"]
                reused_clubs += 1
                continue
            for s_val in season_variants:
                k = f"{oid}|{s_val or ''}"
                tp = ds.tool_get_team_profile({"club": oid, **({"season": s_val} if s_val else {})}, pub_auth)
                team_profiles[k] = _sanitize_value_for_tier(tp, "public")
                pf = ds.tool_get_player_form({"club": oid, **({"season": s_val} if s_val else {})}, pub_auth)
                player_forms[k] = _sanitize_value_for_tier(pf, "public")
            if target_season:
                if (
                    isinstance(prev_club_fps_static, Mapping)
                    and prev_club_fps_static.get(oid) == cfp_static
                    and f"{oid}|{target_season}" in prev_tl_map
                ):
                    team_leaders[f"{oid}|{target_season}"] = prev_tl_map[f"{oid}|{target_season}"]
                else:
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

        for d in slate_dates:
            d_matches = _matches_by_date.get(d, ())
            d_all_final = bool(d_matches) and all(str(m.get("status") or "").strip().upper() == "FINAL" for m in d_matches)
            d_clubs = sorted({
                o
                for m in d_matches
                for o in (str(m.get("home_org_id") or "").strip().upper(), str(m.get("away_org_id") or "").strip().upper())
                if o
            })
            d_corr = {
                str(m.get("game_id") or "").strip(): _stat_corrections_by_gid.get(str(m.get("game_id") or "").strip())
                for m in d_matches
                if str(m.get("game_id") or "").strip()
            }
            d_all_scheduled = bool(d_matches) and all(str(m.get("status") or "").strip().upper() != "FINAL" for m in d_matches)
            d_fp = hashlib.sha256(
                canonical_json_bytes({
                    "impl": MATERIALIZED_VIEWS_IMPL_VERSION,
                    "d": d,
                    "matches": d_matches,
                    "club_fps": {o: club_fingerprints_static.get(o) for o in d_clubs},
                    "corr": d_corr,
                    "env": _env_digest,
                    "gs": _global_sched_fp,
                    "cal_sha": cal_summary.get("career_calibration_ledger_sha256"),
                    "wl_all": _wl_by_season if any(not _b_st.get(o) for o in d_clubs) else None,
                })
            ).hexdigest()
            daily_slate_fingerprints[d] = d_fp
            d_can_reuse = bool(
                prev_obs_d
                and observed_until
                and (
                    (d < min(observed_until, prev_obs_d) and d_all_final)
                    or (d > max(observed_until, prev_obs_d) and d_all_scheduled)
                )
            )
            if (
                d_can_reuse
                and isinstance(prev_slate_fps, Mapping)
                and prev_slate_fps.get(d) == d_fp
                and isinstance(prev_slate_map.get(d), Mapping)
            ):
                sl = prev_slate_map[d]
            else:
                sl = _sanitize_value_for_tier(
                    compute_daily_slate(
                        ds,
                        active_on_date=d,
                        club=None,
                        season=None,
                        tier="public",
                        standings_by_org_season=standings_by_org_season,
                        bypass_materialized=True,
                    ),
                    "public",
                )
            daily_slates[d] = sl
            for g_item in (sl.get("games") or ()):
                if isinstance(g_item, Mapping):
                    gid_s = str(g_item.get("game_id") or "").strip()
                    if gid_s and gid_s not in seen_dgids:
                        seen_dgids.add(gid_s)
                        dossier_gids.append(gid_s)

        for gid_s in dossier_gids:
            m_row = _matches_by_gid.get(gid_s)
            g_all_final = isinstance(m_row, Mapping) and str(m_row.get("status") or "").strip().upper() == "FINAL"
            g_clubs = sorted({
                o
                for o in (
                    str((m_row or {}).get("home_org_id") or "").strip().upper(),
                    str((m_row or {}).get("away_org_id") or "").strip().upper(),
                )
                if o
            })
            g_date_s = str((m_row or {}).get("game_date") or "").strip()[:10]
            g_is_future_sched = bool(
                isinstance(m_row, Mapping)
                and not g_all_final
                and prev_obs_d
                and observed_until
                and g_date_s > max(observed_until, prev_obs_d)
            )
            g_fp = hashlib.sha256(
                canonical_json_bytes({
                    "impl": MATERIALIZED_VIEWS_IMPL_VERSION,
                    "eng_ver": _mv_pkg_ver,
                    "hist_sha": hist_proj_san.get("history_manifest_sha256"),
                    "cal_sha": cal_summary.get("career_calibration_ledger_sha256"),
                    "gid": gid_s,
                    "match": m_row,
                    "club_fps": {o: club_fingerprints_static.get(o) for o in g_clubs},
                    "corr": _stat_corrections_by_gid.get(gid_s),
                    "env": _env_digest,
                    "fp": (fan_pulse_idx.get("by_game_id") or {}).get(gid_s),
                    "gs": _global_sched_fp,
                    "wl_all": _wl_by_season if any(not _b_st.get(o) for o in g_clubs) else None,
                })
            ).hexdigest()
            game_dossier_fingerprints[gid_s] = g_fp
            if (
                (g_all_final or g_is_future_sched)
                and isinstance(prev_gd_fps, Mapping)
                and prev_gd_fps.get(gid_s) == g_fp
                and isinstance(prev_gd_map.get(gid_s), Mapping)
            ):
                gd_san = dict(prev_gd_map[gid_s])
            else:
                gd_res = ds.tool_get_game_dossier({"game_id": gid_s, "bypass_materialized": True}, pub_auth)
                gd_san = _sanitize_value_for_tier(gd_res, "public")
            if isinstance(gd_san, dict) and isinstance(gd_san.get("linked_content"), list):
                gd_san["linked_content"] = [
                    it for it in gd_san["linked_content"] if _is_public_materialized_envelope(it)
                ]
            game_dossiers[gid_s] = gd_san
    finally:
        ds._mat_form_cache = None

    payload: Dict[str, Any] = {
        "schema": MATERIALIZED_VIEWS_SCHEMA,
        "visibility": "public_safe",
        "engine_version": _mv_pkg_ver,
        "impl_version": MATERIALIZED_VIEWS_IMPL_VERSION,
        "fingerprint": fp,
        "input_fingerprint": fp,
        "historical_archive": hist_proj_san,
        "cbanet_archive": cbanet_proj_san,
        "fiba_national_archive": fiba_proj_san,
        "fan_pulse_index": fan_pulse_idx,
        "career_calibration_index": cal_idx_san,
        "club_fingerprints": club_fingerprints,
        "club_fingerprints_static": club_fingerprints_static,
        "daily_slate_fingerprints": daily_slate_fingerprints,
        "game_dossier_fingerprints": game_dossier_fingerprints,
        "target_season": target_season,
        "observed_until": observed_until,
        "team_profile": team_profiles,
        "player_form": player_forms,
        "team_leaders": team_leaders,
        "daily_slate": daily_slates,
        "game_dossier": game_dossiers,
    }
    payload_bytes = canonical_json_bytes(payload)
    content_sha256 = hashlib.sha256(payload_bytes).hexdigest()
    atomic(out_path, payload_bytes)
    return {
        "schema": MATERIALIZED_VIEWS_SCHEMA,
        "input_fingerprint": fp,
        "content_sha256": content_sha256,
        "reused": False,
        "reused_clubs": reused_clubs,
        "team_profile_count": len(team_profiles),
        "player_form_count": len(player_forms),
        "team_leaders_count": len(team_leaders),
        "daily_slate_count": len(daily_slates),
        "historical_archive_mounted": bool(hist_proj_san.get("mounted")),
        "history_manifest_sha256": hist_proj_san.get("history_manifest_sha256"),
        "historical_archive_cutoff_season": hist_proj_san.get("cutoff_season"),
        "historical_archive_quality_counts": dict(hist_proj_san.get("quality_counts") or {}),
        **extract_cbanet_summary_fields({"cbanet_archive": cbanet_proj_san, "fan_pulse_index": fan_pulse_idx}, cbanet_probe),
        **extract_fiba_summary_fields({"fiba_national_archive": fiba_proj_san}, fiba_probe),
        **cal_summary,
    }, False


INCREMENTAL_REFRESH_SLO_CEILING_SECONDS = 240
INCREMENTAL_REFRESH_TARGET_SECONDS = 180
_CLASSIFY_MV_CACHE: Dict[Tuple[str, int, int], bool] = {}


def classify_refresh_kind(
    prev_dir: Optional[Path],
    *,
    current_engine_version: str,
    total_ms: int,
    slo_ceiling_seconds: int = INCREMENTAL_REFRESH_SLO_CEILING_SECONDS,
) -> Dict[str, Any]:
    """Classify refresh as 'incremental_same_version' vs 'cold_or_cross_version' with strict fail-closed evidence."""
    cur_eng = current_engine_version if isinstance(current_engine_version, str) else str(current_engine_version)
    is_same_ver = False
    if prev_dir is not None and prev_dir.is_dir():
        prev_eng_ver: Optional[str] = None
        rec_mv_ok = False
        prev_rec_p = prev_dir / "refresh_receipt.json"
        if prev_rec_p.is_file() and not prev_rec_p.is_symlink():
            try:
                pr_doc = json.loads(prev_rec_p.read_text(encoding="utf-8"))
                if isinstance(pr_doc, Mapping):
                    raw_ev = pr_doc.get("engine_version")
                    if isinstance(raw_ev, str) and raw_ev != "":
                        prev_eng_ver = raw_ev
                    raw_mv = pr_doc.get("materialized_views_impl_version")
                    rec_mv_ok = isinstance(raw_mv, str) and raw_mv == MATERIALIZED_VIEWS_IMPL_VERSION
            except (OSError, ValueError):
                prev_eng_ver = None
                rec_mv_ok = False
        if rec_mv_ok and prev_eng_ver is not None and prev_eng_ver == cur_eng:
            prev_mat_p = prev_dir / "staging" / MATERIALIZED_VIEWS_FILENAME
            if prev_mat_p.is_file() and not prev_mat_p.is_symlink():
                try:
                    st = prev_mat_p.stat()
                    ckey = (str(prev_mat_p.resolve()), st.st_mtime_ns, st.st_size)
                    mv_ok = _CLASSIFY_MV_CACHE.get(ckey)
                    if mv_ok is None:
                        pm_doc = json.loads(prev_mat_p.read_text(encoding="utf-8"))
                        mv_ok = (
                            isinstance(pm_doc, Mapping)
                            and isinstance(pm_doc.get("schema"), str)
                            and pm_doc.get("schema") == MATERIALIZED_VIEWS_SCHEMA
                            and isinstance(pm_doc.get("impl_version"), str)
                            and pm_doc.get("impl_version") == MATERIALIZED_VIEWS_IMPL_VERSION
                        )
                        if len(_CLASSIFY_MV_CACHE) > 64:
                            _CLASSIFY_MV_CACHE.clear()
                        _CLASSIFY_MV_CACHE[ckey] = mv_ok
                except (OSError, ValueError):
                    mv_ok = False
                if mv_ok:
                    is_same_ver = True
    kind = "incremental_same_version" if is_same_ver else "cold_or_cross_version"
    slo_met = bool(int(total_ms) <= int(slo_ceiling_seconds) * 1000) if is_same_ver else None
    return {
        "engine_version": cur_eng,
        "materialized_views_impl_version": MATERIALIZED_VIEWS_IMPL_VERSION,
        "refresh_kind": kind,
        "incremental_slo_ceiling_seconds": int(slo_ceiling_seconds),
        "incremental_slo_met": slo_met,
        "incremental_slo_target_seconds": INCREMENTAL_REFRESH_TARGET_SECONDS,
        "incremental_target_met": (bool(int(total_ms) <= INCREMENTAL_REFRESH_TARGET_SECONDS * 1000) if is_same_ver else None),
    }
