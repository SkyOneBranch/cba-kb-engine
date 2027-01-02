"""Site/PPV projection & shared_core capacity telemetry helpers (ENG-298-E1)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tarfile
import time as _time_sl
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..canonical_projection import PublishedProjectionView
from ..canonical_projection import display_role_zh
from .dirty_cache import compute_public_person_availability_and_injuries, resolve_public_birth_date
from ..identity_links import jsonl_rows
from ..refresh_publish import write_json
from .projections import _read_json_if_exists

__all__ = [
    "SHARED_CORE_HARD_CAP_BYTES",
    "SHARED_CORE_WARN_RATIO",
    "evaluate_shared_core_capacity_telemetry",
    "measure_shared_core_extracted_bytes",
    "build_ppv_and_checkpoint_tail",
]

SHARED_CORE_HARD_CAP_BYTES = 256 * 1024 * 1024
SHARED_CORE_WARN_RATIO = 0.80


def evaluate_shared_core_capacity_telemetry(
    extracted_bytes: int,
    *,
    cap_bytes: int = SHARED_CORE_HARD_CAP_BYTES,
    warn_ratio: float = SHARED_CORE_WARN_RATIO,
) -> Dict[str, Any]:
    """Compute shared_core extracted-bytes telemetry and emit boolean capacity_warning at >= 80%."""
    eb = max(0, int(extracted_bytes))
    cap = max(1, int(cap_bytes))
    ratio = round(eb / cap, 4)
    warn_flag = bool(eb >= int(cap * warn_ratio) or ratio >= warn_ratio)
    warning_msg: Optional[str] = None
    if warn_flag:
        warning_msg = (
            f"shared_core extracted size ({eb} bytes, {ratio * 100:.1f}% of {cap} bytes cap) "
            f"exceeded {warn_ratio * 100:.0f}% threshold"
        )
    return {
        "shared_core_extracted_bytes": eb,
        "shared_core_cap_bytes": cap,
        "shared_core_cap_ratio": ratio,
        "shared_core_hard_cap_exceeded": bool(eb >= cap),
        "capacity_warning": warn_flag,
        "capacity_warning_message": warning_msg,
    }


def measure_shared_core_extracted_bytes(shards_dir: Path | str) -> int:
    """Measure uncompressed regular-file byte total inside shards/shared_core.tar.gz."""
    tgz = Path(shards_dir) / "shared_core.tar.gz"
    if not tgz.is_file() or tgz.is_symlink():
        return 0
    total = 0
    try:
        with tarfile.open(tgz, "r:gz") as tf:
            for member in tf.getmembers():
                if member.isfile():
                    total += int(member.size)
    except (OSError, tarfile.TarError):
        return 0
    return total


def build_ppv_and_checkpoint_tail(ns: Mapping[str, Any]) -> Dict[str, Any]:
    """Build PublishedProjectionView & operational_checkpoint.json tail for site_and_lineage."""
    staging = ns["staging"]
    out = ns["out"]
    bio_profiles = ns["bio_profiles"]
    social_profiles_doc = ns["social_profiles_doc"]
    _prebuckets = ns["_prebuckets"]
    observed_until = ns["observed_until"]
    _player_uids_evidence = ns["_player_uids_evidence"]
    winning_contracts_by_uid = ns["winning_contracts_by_uid"]
    public_games_by_uid = ns["public_games_by_uid"]
    _avail_cache_by_uid = ns["_avail_cache_by_uid"]
    public_match_results = ns["public_match_results"]
    organizations = ns["organizations"]
    _effective_roster_ledger = ns["_effective_roster_ledger"]
    checkpoint = ns["checkpoint"]
    _sl_org_lookup = ns["_sl_org_lookup"]
    _sl_match_index = ns["_sl_match_index"]
    persons = ns["persons"]
    generation_id = ns["generation_id"]
    projected_clubs = ns["projected_clubs"]
    public_temporal_facts = ns["public_temporal_facts"]
    _freshness_summary = ns["_freshness_summary"]
    master_rows = ns["master_rows"]
    club_entries = ns["club_entries"]
    history = ns["history"]
    source = ns["source"]
    _has_v33_inj_ext = ns["_has_v33_inj_ext"]
    files = ns["files"]
    ctx = ns["ctx"]

    from ..mcp_domains.comparisons_and_slots import filter_public_relationships as _ppv_filter_rels
    from ..social_workbench import project_social_for_person as _ppv_project_social

    _ppv_grass_rows = (
        jsonl_rows((staging / "grassroots_registrations_2025.jsonl").read_bytes())
        if (staging / "grassroots_registrations_2025.jsonl").is_file()
        else []
    )
    _ppv_grass_uids = {
        str(g.get("person_uid") or "").strip()
        for g in _ppv_grass_rows
        if isinstance(g, Mapping) and str(g.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-")
    }
    _ppv_grass_names = {
        str(g.get("canonical_name") or "").strip()
        for g in _ppv_grass_rows
        if isinstance(g, Mapping) and str(g.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-") and g.get("canonical_name")
    }
    _ppv_relationships_rows = (
        jsonl_rows((staging / "person_relationships.jsonl").read_bytes())
        if (staging / "person_relationships.jsonl").is_file()
        else []
    )

    _ppv_bio_by_uid: Dict[str, Mapping[str, Any]] = {}
    if isinstance(bio_profiles, Mapping):
        if isinstance(bio_profiles.get("profiles"), list):
            for _bp in bio_profiles["profiles"]:
                if isinstance(_bp, Mapping) and _bp.get("person_uid"):
                    _ppv_bio_by_uid[str(_bp["person_uid"]).strip()] = _bp
        for _bk, _bv in bio_profiles.items():
            if _bk != "profiles" and isinstance(_bv, Mapping):
                _ppv_bio_by_uid.setdefault(str(_bv.get("person_uid") or _bk).strip(), _bv)
    elif isinstance(bio_profiles, list):
        for _bp in bio_profiles:
            if isinstance(_bp, Mapping) and _bp.get("person_uid"):
                _ppv_bio_by_uid[str(_bp["person_uid"]).strip()] = _bp

    def _project_ppv_person(p: Mapping[str, Any]) -> Dict[str, Any]:
        uid = str(p.get("person_uid") or "").strip()
        is_grass = uid.upper().startswith("PERS-GRASS-") or uid in _ppv_grass_uids
        if is_grass:
            social_profiles_pub: List[Dict[str, Any]] = []
            rels_pub: List[Dict[str, Any]] = []
        else:
            _sp_list = (
                list(social_profiles_doc.get("profiles") or ())
                if isinstance(social_profiles_doc, Mapping)
                else list(social_profiles_doc or ())
            )
            social_proj = _ppv_project_social(
                uid,
                profiles=_sp_list,
                posts=_prebuckets["social_by_uid"].get(uid, ()),
                visibility="public_safe",
            )
            social_profiles_pub = list(social_proj.get("accounts") or ()) if isinstance(social_proj, Mapping) else []
            rels_pub = _ppv_filter_rels(
                _ppv_relationships_rows,
                person_uid=uid,
                minor_uids=_ppv_grass_uids,
                minor_names=_ppv_grass_names,
            )
        from ..kc_visibility import project_public_bio as _ppv_project_bio
        from ..mcp_domains.roster_and_origins import format_person_origins
        _raw_ppv_bio = _ppv_bio_by_uid.get(uid, {})
        _pub_ppv_bio = _ppv_project_bio(_raw_ppv_bio) if _raw_ppv_bio else {}
        _ppv_origins = format_person_origins(p, _pub_ppv_bio, tier="public")
        return {
            "person_uid": uid,
            "display_name": str(p.get("canonical_name") or ""),
            "birth_date": None if is_grass else resolve_public_birth_date(uid, p, _raw_ppv_bio, _prebuckets, observed_until=observed_until),
            "current_club": p.get("current_club"),
            **_ppv_origins,
            "display_role": display_role_zh(
                p.get("primary_role")
                or ((p.get("roles") or [None])[0])
                or p.get("entity_role")
                or ("PLAYER" if uid in _player_uids_evidence else None)
            ),
            "roles": list(p.get("roles") or ()),
            "winning_contract": winning_contracts_by_uid.get(uid),
            "recent_games": sorted(
                public_games_by_uid.get(uid, ()),
                key=lambda g: str(g.get("game_date") or ""),
                reverse=True,
            )[:5],
            "social_profiles": social_profiles_pub,
            "relationships": rels_pub,
            "combine_metrics": [],
            "external_entity_ids": {} if is_grass else dict(_prebuckets["ext_ids_by_uid"].get(uid) or {}),
            "roster_change_events": [] if is_grass else list(_prebuckets["rce_by_uid"].get(uid) or ()),
            **(
                {"availability_status": None, "injury_events": []}
                if is_grass
                else dict(
                    zip(
                        ("availability_status", "injury_events"),
                        (
                            _avail_cache_by_uid[uid]
                            if uid in _avail_cache_by_uid
                            else compute_public_person_availability_and_injuries(
                                uid, person_record=p, prebuckets=_prebuckets, public_match_results=public_match_results,
                                organizations=organizations, roster_ledger=_effective_roster_ledger,
                                checkpoint_target_season=checkpoint.get("target_season"), observed_until=observed_until,
                                _lookup=_sl_org_lookup, _match_index=_sl_match_index,
                            )
                        ),
                    )
                )
            ),
        }

    projected_persons = tuple(
        _project_ppv_person(p)
        for p in persons
        if isinstance(p, Mapping) and p.get("person_uid")
    )
    projection_view = PublishedProjectionView(
        schema="cba-kb.published-projection-view.v1",
        generation_id=generation_id,
        as_of=observed_until,
        visibility="public",
        clubs=projected_clubs,
        persons=projected_persons,
        temporal_facts=public_temporal_facts,
    ).to_dict()
    projection_view["winning_contracts_by_uid"] = winning_contracts_by_uid
    projection_view["freshness"] = _freshness_summary
    projection_view["match_results"] = public_match_results
    projection_view["format_anomalies"] = [
        {
            "record_key": m_row.get("record_key"),
            "organization_id": m_row.get("organization_id"),
            "season": m_row.get("season"),
            "player": m_row.get("player") or m_row.get("player_name"),
            "format_anomaly": m_row.get("format_anomaly"),
            "format_anomaly_detail": m_row.get("format_anomaly_detail"),
        }
        for m_row in master_rows
        if isinstance(m_row, Mapping) and m_row.get("format_anomaly")
    ]
    projection_view["club_cards_by_org"] = {
        str((ce.get("club_card") or {}).get("organization_id") or ""): {
            "organization_id": (ce.get("club_card") or {}).get("organization_id"),
            "club": (ce.get("club_card") or {}).get("club"),
            "markdown": ce.get("shared_markdown", (ce.get("club_card") or {}).get("markdown")),
            "active_person_uids": ce.get("active_person_uids") or [],
        }
        for ce in club_entries
        if isinstance(ce, Mapping) and (ce.get("club_card") or {}).get("organization_id")
    }
    write_json(out / "published_projection_view.json", projection_view)
    write_json(staging / "published_projection_view.json", projection_view)
    # Persist backfilled operational_checkpoint.json (release_id, code_commit, observed_until, freshness) for MCP shards
    _cp_path = staging / "operational_checkpoint.json"
    _cp_doc: Dict[str, Any] = {}
    for _cp_src in [*history, source]:
        _raw_cp_b = _cp_src.files.get("operational_checkpoint.json")
        if _raw_cp_b:
            try:
                _parsed_cp = json.loads(_raw_cp_b.decode("utf-8"))
                if isinstance(_parsed_cp, dict):
                    _cp_doc.update(_parsed_cp)
            except (ValueError, UnicodeDecodeError):
                pass
    _existing_cp = _read_json_if_exists(_cp_path, {})
    if isinstance(_existing_cp, dict):
        _cp_doc.update(_existing_cp)
    from .. import __version__ as _pkg_ver_cp
    _raw_cp_rel = str(_cp_doc.get("release_id") or "").strip()
    _cp_doc["release_id"] = _raw_cp_rel if (_raw_cp_rel and _raw_cp_rel.lower() != "unknown") else f"v{_pkg_ver_cp}"
    if _has_v33_inj_ext:
        _cp_doc["has_v33_injury_extension"] = True
    _resolved_commit = str(_cp_doc.get("code_commit") or os.environ.get("CBA_KB_CODE_COMMIT") or "").strip()
    if not _resolved_commit or _resolved_commit == "unknown":
        try:
            import subprocess as _sp
            _repo_root = Path(__file__).resolve().parents[2]
            if (_repo_root / ".git").exists():
                _git_out = _sp.check_output(
                    ["git", "-C", str(_repo_root), "rev-parse", "HEAD"],
                    stderr=_sp.DEVNULL,
                    timeout=3,
                ).decode("utf-8").strip()
                if re.fullmatch(r"[0-9a-f]{40}", _git_out):
                    _resolved_commit = _git_out
        except Exception:
            _resolved_commit = ""
    _cp_doc["code_commit"] = _resolved_commit or "unknown"
    _cp_doc["observed_until"] = str(_freshness_summary.get("as_of") or _cp_doc.get("observed_until") or observed_until)
    _cp_doc["freshness"] = _freshness_summary
    _cp_doc.pop("verified_evidence_shas", None)
    _cp_verified_shas = sorted({
        Path(_fk).stem.lower()
        for _fk, _fblob in files.items()
        if isinstance(_fk, str) and _fk.startswith("evidence/") and isinstance(_fblob, (bytes, bytearray))
        and len(Path(_fk).stem) == 64 and hashlib.sha256(_fblob).hexdigest() == Path(_fk).stem.lower()
    })
    if _cp_verified_shas:
        _cp_doc["verified_evidence_shas"] = _cp_verified_shas
    import time as _time_sl

    _id_res_metrics = ctx.get("_identity_resolution_metrics") or {}
    if _id_res_metrics:
        _cp_doc["identity_resolution_metrics"] = dict(_id_res_metrics)
    _stage_timings_ms = dict(ctx.get("_stage_timings_ms") or {})
    _t_sl_prev = float(ctx.get("_t_stage_mark") or _time_sl.monotonic())
    _t_sl_start = float(ctx.get("_t_refresh_start") or _t_sl_prev)
    _now_sl = _time_sl.monotonic()
    _stage_timings_ms["cards_site_and_ppv_ms"] = max(0, int(round((_now_sl - _t_sl_prev) * 1000)))
    _stage_timings_ms["total_ms"] = max(0, int(round((_now_sl - _t_sl_start) * 1000)))
    _t_stage_mark = _now_sl
    _cp_doc.pop("stage_timings_ms", None)
    write_json(_cp_path, _cp_doc)
    return {
        "projected_persons": projected_persons,
        "projection_view": projection_view,
        "_cp_doc": _cp_doc,
        "_id_res_metrics": _id_res_metrics,
        "_stage_timings_ms": _stage_timings_ms,
        "_t_stage_mark": _t_stage_mark,
    }
