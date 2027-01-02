"""Extracted stage runners for refresh_stages/pipeline.py headroom split (REQ-299 ENG-299-E1)."""
from __future__ import annotations

import copy as _copy
import csv as _csv
import hashlib
import io as _io
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..canonical_projection import ingest_ten_year_domestic_corpus
from ..common import atomic, merge_non_empty_bio_fields
from ..content_envelope import normalize_content_envelopes
from ..identity_links import EVIDENCE_RECEIPT, evidence_row_fingerprint, jsonl_bytes
from ..mcp_domains.availability_and_injuries import _injury_op_matches
from ..mcp_tools import _parse_json_or_jsonl_bytes
from ..official_events import propagate_latest_event_revocations
from ..person_registry import CHRONICLER_ROLES as _CHRONICLER_ROLES
from ..refresh_inputs import rewrite_rows_uid, verified_evidence
from ..refresh_publish import applies, write_json
from ..social_workbench import apply_social_workbench_csv, ingest_social_feed_batch
from ..youth_tenure import YouthTenureError, validate_youth_national_tenure
from .anchoring import _normalize_role_tenures
from .audits_and_gates import _load_table_rows, _read_json_if_exists
from .projections import _promote_and_cluster_stories, _verified_notices

__all__ = [
    "_normalize_bio_profiles_doc",
    "_run_bio_and_optional_tables_stage",
    "_run_controls_stories_and_social_stage",
    "_run_temporal_active_state_stage",
    "_run_ten_year_domestic_corpus_stage",
]


def _run_controls_stories_and_social_stage(
    staging: Path,
    feeds_dir: Path,
    *,
    source: Any,
    history: Sequence[Any],
    revocations: Sequence[Mapping[str, Any]],
    deletions: Sequence[Mapping[str, Any]],
    reject_synthetic_stubs: bool,
) -> Dict[str, Any]:
    """Verify notices, propagate official-event revocations, filter stories, and ingest social workbench/feeds."""
    identity_links, _raw_public_notices = _verified_notices(staging, source=source, history=history)
    _site_blocked_eids: Set[str] = set()
    if (staging / "official_events.jsonl").is_file():
        _orig_off_rows = [
            dict(r)
            for r in _parse_json_or_jsonl_bytes((staging / "official_events.jsonl").read_bytes())
            if isinstance(r, Mapping)
        ]
        _step1_rows: List[Dict[str, Any]] = []
        _added_fps: List[str] = []
        _rcpt_p = staging / EVIDENCE_RECEIPT
        _orig_fps = set(json.loads(_rcpt_p.read_bytes())) if _rcpt_p.is_file() else set()
        for _orow in _orig_off_rows:
            _mut_off = dict(_orow)
            if _orow.get("deleted") is True or any(
                _injury_op_matches(_op, _orow) for _op in (deletions or ()) if isinstance(_op, Mapping)
            ):
                _mut_off["deleted"] = True
            _or_rights = dict(_orow.get("rights") or {}) if isinstance(_orow.get("rights"), Mapping) else {}
            _orig_pub_ok = (_orow.get("public_export_allowed") is not False) and (_or_rights.get("public_export_allowed") is True)
            _r_pub_rev = bool(_orow.get("public_rights_revoked") is True or _or_rights.get("public_rights_revoked") is True)
            _r_site_rev = bool(_orow.get("public_site_revoked") is True or _or_rights.get("public_site_revoked") is True)
            _rev_chs_off = {
                str(c).strip()
                for c in (*(_orow.get("revoked_channels") or ()), *(_or_rights.get("revoked_channels") or ()))
                if str(c).strip()
            }
            if _r_site_rev:
                _rev_chs_off.add("public_site")
            if _r_pub_rev:
                _rev_chs_off.update(("public_site", "mcp_public"))
            _rev_chs_off.update(
                str(_ch).strip()
                for _op in (revocations or ())
                if isinstance(_op, Mapping) and _injury_op_matches(_op, _orow)
                for _ch in (_op.get("channels") or ("public_site", "mcp_public"))
                if str(_ch).strip()
            )
            if _rev_chs_off and ("public_site" in _rev_chs_off or "mcp_public" in _rev_chs_off):
                if _orig_pub_ok and "club_media" not in _rev_chs_off:
                    _or_rights["club_media_allowed"] = True
                _or_rights["public_export_allowed"] = False
                _mut_off["rights"] = _or_rights
                _mut_off["revoked_channels"] = sorted(_rev_chs_off)
                if "public_site" in _rev_chs_off:
                    _mut_off["public_site_revoked"] = True
                if _r_pub_rev or ("public_site" in _rev_chs_off and "mcp_public" in _rev_chs_off):
                    _mut_off["public_rights_revoked"] = True
                if _mut_off.get("visibility") == "public_safe":
                    _mut_off["visibility"] = "club_media"
            _step1_rows.append(_mut_off)
        _prop_rows = propagate_latest_event_revocations(_step1_rows)
        _clean_off_rows: List[Dict[str, Any]] = []
        for _orow, _prow in zip(_orig_off_rows, _prop_rows):
            _peid = str(_prow.get("event_id") or "").strip()
            if _prow.get("deleted") is True:
                if _peid:
                    _site_blocked_eids.add(_peid)
                continue
            if _peid and (
                _prow.get("public_site_revoked") is True
                or "public_site" in (_prow.get("revoked_channels") or ())
                or _prow.get("visibility") == "internal_full"
            ):
                _site_blocked_eids.add(_peid)
            if _prow != _orow and evidence_row_fingerprint(_orow) in _orig_fps:
                _added_fps.append(evidence_row_fingerprint(_prow))
            _clean_off_rows.append(_prow)
        if _added_fps and _rcpt_p.is_file():
            atomic(_rcpt_p, json.dumps(sorted(_orig_fps | set(_added_fps))).encode("utf-8"))
        if _clean_off_rows != _orig_off_rows:
            atomic(staging / "official_events.jsonl", jsonl_bytes(_clean_off_rows))

    notices = [
        _n
        for _n in _raw_public_notices
        if str(_n.get("event_id") or "").strip() not in _site_blocked_eids
        and not any(_injury_op_matches(_op, _n) for _op in (deletions or ()) if isinstance(_op, Mapping))
        and not any(
            ("public_site" in (_op.get("channels") or ("public_site",))) and _injury_op_matches(_op, _n)
            for _op in (revocations or ())
            if isinstance(_op, Mapping)
        )
    ]
    shared_notices = [
        _n
        for _n in notices
        if not any(
            ("mcp_public" in (_op.get("channels") or ("mcp_public",))) and _injury_op_matches(_op, _n)
            for _op in (revocations or ())
            if isinstance(_op, Mapping)
        )
    ]

    clustered, merges = _promote_and_cluster_stories(staging)
    clustered = [
        row
        for row in clustered
        if not any(applies(op, "story", row.get("story_id"), row.get("organization_ids") or ()) for op in deletions)
    ]
    stories = [
        row
        for row in clustered
        if not any(
            "public_site" in op["channels"]
            and applies(op, "story", row.get("story_id"), row.get("organization_ids") or ())
            for op in revocations
        )
    ]
    shard_stories = [
        {**row, "visibility_policy": {**(row.get("visibility_policy") or {}), "public_export_allowed": False}}
        if any(
            "mcp_public" in op["channels"]
            and applies(op, "story", row.get("story_id"), row.get("organization_ids") or ())
            for op in revocations
        )
        else row
        for row in clustered
    ]
    if (staging / "story_records.jsonl").exists():
        atomic(staging / "story_records.jsonl", jsonl_bytes(shard_stories))
    story_count = sum(
        (row.get("visibility_policy") or {}).get("public_export_allowed") is True for row in shard_stories
    )

    wb_csv = staging / "social_accounts_workbench.csv"
    profiles_out = staging / "social_profiles.json"
    if wb_csv.is_file():
        apply_social_workbench_csv(wb_csv, output_path=profiles_out, reject_synthetic_stubs=reject_synthetic_stubs)
    if feeds_dir.is_dir():
        ingest_social_feed_batch(
            feeds_dir,
            output_posts_path=staging / "social_posts.jsonl",
            profiles_path=profiles_out if profiles_out.is_file() else None,
            reject_synthetic_stubs=reject_synthetic_stubs,
        )
        shutil.rmtree(feeds_dir)

    return {
        "identity_links": identity_links,
        "notices": notices,
        "shared_notices": shared_notices,
        "merges": merges,
        "stories": stories,
        "shard_stories": shard_stories,
        "story_count": story_count,
    }


def _run_ten_year_domestic_corpus_stage(
    staging: Path,
    out: Path,
    *,
    source: Any,
    history: Sequence[Any],
    persons: List[Dict[str, Any]],
    organizations: List[Dict[str, Any]],
    reg_doc: Any,
    org_doc: Any,
    unmerge_rows: Sequence[Mapping[str, Any]],
    revocations: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]], Set[str]]:
    """Ingest 10-year domestic CSV corpus and compute blocked pre-2025 unmerge/revocation targets."""
    ten_year_lineage_inputs: List[Dict[str, Any]] = []
    undecided_by_org: Dict[str, List[Dict[str, Any]]] = {}
    verified_ten_year_rows: List[Dict[str, Any]] = []
    all_csv_rows: List[Dict[str, Any]] = []
    blocked_ten_year_targets: Set[str] = set()

    raw_domestic_csv_paths = sorted(
        {*staging.glob("*注册权威总表*.csv"), *staging.glob("*domestic*registration*.csv")}
    )
    if not raw_domestic_csv_paths:
        return verified_ten_year_rows, undecided_by_org, ten_year_lineage_inputs, blocked_ten_year_targets

    id_reg_doc = (
        _read_json_if_exists(staging / "player_identity" / "identity_registry.json", None)
        or _read_json_if_exists(staging / "identity_registry.json", None)
    )
    if id_reg_doc is None:
        for item in [*history, source]:
            item_files = item.expanded_files() if hasattr(item, "expanded_files") else item.files
            for k_reg in ("player_identity/identity_registry.json", "identity_registry.json"):
                if k_reg in item_files:
                    id_reg_doc = json.loads(item_files[k_reg].decode("utf-8"))
                    break
            if id_reg_doc is not None:
                break
    csv_sha = ""
    verified_unmerge_rows = [
        u
        for u in unmerge_rows
        if isinstance(u, Mapping)
        and any(
            verified_evidence(item, str(u.get(pk) or "").strip().lower())
            for pk in ("authority_proof_sha256", "raw_sha256", "evidence_sha256")
            if str(u.get(pk) or "").strip()
            for item in (source, *history)
            if getattr(item, "manifest_sha", None) is not None
        )
    ]
    for csv_p in raw_domestic_csv_paths:
        raw_bytes = csv_p.read_bytes()
        csv_sha = hashlib.sha256(raw_bytes).hexdigest()
        for parsed_row in _csv.DictReader(_io.StringIO(raw_bytes.decode("utf-8-sig"))):
            parsed_row["_source_sha256"] = csv_sha
            all_csv_rows.append(parsed_row)
    if all_csv_rows:
        verified_ten_year_rows, undecided_by_org, ten_year_lineage_inputs = ingest_ten_year_domestic_corpus(
            all_csv_rows,
            id_reg_doc,
            persons,
            organizations,
            source_sha256=csv_sha,
            unmerge_rows=unmerge_rows,
            revocations=revocations,
        )

        def _pre2025_bound_rks(rows: Sequence[Mapping[str, Any]]) -> Set[str]:
            rks: Set[str] = set()
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                rk = str(row.get("record_key") or "").strip()
                uid = str(row.get("person_uid") or "").strip()
                ms = str(row.get("season") or "").strip()
                if rk and uid.startswith("PERS-") and len(ms) >= 4 and ms[:4].isdigit() and 2017 <= int(ms[:4]) <= 2024:
                    rks.add(rk)
            return rks

        if verified_unmerge_rows or revocations:
            _baseline_rows, _, _ = ingest_ten_year_domestic_corpus(
                all_csv_rows,
                id_reg_doc,
                _copy.deepcopy(persons),
                _copy.deepcopy(organizations),
                source_sha256=csv_sha,
                unmerge_rows=(),
                revocations=(),
            )
            _verified_ctrl_rows, _, _ = ingest_ten_year_domestic_corpus(
                all_csv_rows,
                id_reg_doc,
                _copy.deepcopy(persons),
                _copy.deepcopy(organizations),
                source_sha256=csv_sha,
                unmerge_rows=verified_unmerge_rows,
                revocations=revocations,
            )
            blocked_ten_year_targets = _pre2025_bound_rks(_baseline_rows) - _pre2025_bound_rks(_verified_ctrl_rows)
        for p in persons:
            if isinstance(p, dict):
                _normalize_role_tenures(p, organizations=organizations)
        org_payload = {
            **(org_doc if isinstance(org_doc, dict) and org_doc.get("schema") else {"schema": "cba-kb.organization-profiles.v1"}),
            "organizations": organizations,
        }
        write_json(staging / "organization_profiles.json", org_payload)
        write_json(out / "organization_profiles.json", org_payload)
        write_json(
            staging / "person_registry.json",
            {
                **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
                "persons": persons,
            },
        )
    return verified_ten_year_rows, undecided_by_org, ten_year_lineage_inputs, blocked_ten_year_targets


def _normalize_bio_profiles_doc(raw_doc: Any, uid_remap: Mapping[str, str]) -> Any:
    if not isinstance(raw_doc, Mapping):
        return raw_doc
    if isinstance(raw_doc.get("profiles"), Mapping):
        merged_map: Dict[str, Dict[str, Any]] = {}
        for k, v in raw_doc["profiles"].items():
            if not isinstance(v, Mapping):
                continue
            n_uid = str(uid_remap.get(k, k) if uid_remap else (v.get("person_uid") or k)).strip()
            row_v = dict(v)
            if n_uid:
                row_v["person_uid"] = n_uid
            prev_v = merged_map.get(n_uid)
            merged_map[n_uid] = merge_non_empty_bio_fields(prev_v, row_v) if prev_v else merge_non_empty_bio_fields({}, row_v)
        return {**raw_doc, "profiles": merged_map}
    if isinstance(raw_doc.get("profiles"), list):
        raw_rows = rewrite_rows_uid(raw_doc["profiles"], uid_remap) if uid_remap else raw_doc["profiles"]
        merged_by_uid: Dict[str, Dict[str, Any]] = {}
        passthrough_bio: List[Any] = []
        for row in raw_rows:
            if not isinstance(row, Mapping):
                passthrough_bio.append(row)
                continue
            b_uid = str(row.get("person_uid") or "").strip()
            if not b_uid:
                passthrough_bio.append(merge_non_empty_bio_fields({}, row))
                continue
            prev_v = merged_by_uid.get(b_uid)
            merged_by_uid[b_uid] = merge_non_empty_bio_fields(prev_v, row) if prev_v else merge_non_empty_bio_fields({}, row)
        return {**raw_doc, "profiles": [*merged_by_uid.values(), *passthrough_bio]}
    remapped_flat: Dict[str, Any] = {}
    for k, v in raw_doc.items():
        nk = uid_remap.get(k, k) if uid_remap else k
        if isinstance(v, Mapping):
            prev_v = remapped_flat.get(nk)
            remapped_flat[nk] = merge_non_empty_bio_fields(prev_v, v) if isinstance(prev_v, Mapping) else merge_non_empty_bio_fields({}, v)
        else:
            remapped_flat[nk] = v
    return remapped_flat


def _run_bio_and_optional_tables_stage(
    staging: Path,
    *,
    uid_remap: Mapping[str, str],
    revocations: Sequence[Mapping[str, Any]],
    deletions: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Normalize bio profiles, overseas/youth tenures, social posts, envelopes, and news articles."""
    bio_profiles = _read_json_if_exists(staging / "person_bio_profiles.json", None) or _read_json_if_exists(staging / "bio_profiles.json", None)
    if bio_profiles is None and (staging / "person_bio_profiles.jsonl").is_file():
        bio_rows = rewrite_rows_uid(_parse_json_or_jsonl_bytes((staging / "person_bio_profiles.jsonl").read_bytes()), uid_remap)
        by_uid_bio: Dict[str, Dict[str, Any]] = {}
        for row in bio_rows:
            if isinstance(row, Mapping) and row.get("person_uid"):
                b_uid = str(row["person_uid"]).strip()
                prev_v = by_uid_bio.get(b_uid)
                by_uid_bio[b_uid] = merge_non_empty_bio_fields(prev_v, row) if prev_v else merge_non_empty_bio_fields({}, row)
        if by_uid_bio:
            bio_profiles = {"profiles": list(by_uid_bio.values())}
            write_json(staging / "person_bio_profiles.json", bio_profiles)
    elif isinstance(bio_profiles, Mapping):
        bio_profiles = _normalize_bio_profiles_doc(bio_profiles, uid_remap)
        write_json(staging / "person_bio_profiles.json", bio_profiles)

    raw_person_overseas = _load_table_rows(staging, ("person_overseas_tenures.json", "person_overseas_tenures.jsonl"), ())
    raw_overseas = _load_table_rows(staging, ("overseas_tenures.json", "overseas_tenures.jsonl"), ())
    overseas_tenures: List[Dict[str, Any]] = [
        r for r in raw_person_overseas if isinstance(r, dict) and str(r.get("tenure_type") or "").strip()
    ]
    for _ot in overseas_tenures:
        _ot_org = str(_ot.get("organization_name") or "").lower()
        if "national team" in _ot_org or "国家队" in _ot_org:
            _ot["tenure_type"] = "NATIONAL_TEAM"
    if overseas_tenures:
        for _ot_fname in ("person_overseas_tenures.jsonl", "overseas_tenures.jsonl"):
            if (staging / _ot_fname).is_file():
                atomic(staging / _ot_fname, jsonl_bytes(overseas_tenures))
    overseas_profile_links_absorbed: List[Dict[str, Any]] = []
    for r in raw_overseas:
        if not isinstance(r, dict):
            continue
        if str(r.get("tenure_type") or "").strip():
            if not raw_person_overseas:
                overseas_tenures.append(r)
        else:
            overseas_profile_links_absorbed.append(r)

    raw_youth = _load_table_rows(staging, ("youth_national_tenures.json", "youth_national_tenures.jsonl"), ())
    youth_tenures: List[Dict[str, Any]] = []
    youth_placeholders_isolated: List[Dict[str, Any]] = []
    for r in raw_youth:
        if not isinstance(r, dict):
            continue
        try:
            validate_youth_national_tenure(r)
            youth_tenures.append(r)
        except YouthTenureError:
            youth_placeholders_isolated.append(r)

    staff_snapshots = _load_table_rows(staging, ("staff_snapshots.json", "staff_snapshots.jsonl"), ())
    social_profiles_doc = _read_json_if_exists(staging / "social_profiles.json", {})
    social_posts = _load_table_rows(staging, ("social_posts.jsonl", "social_posts.json"), ())
    minor_blocked_posts: List[Dict[str, Any]] = []
    filtered_posts: List[Dict[str, Any]] = [
        row
        for row in social_posts
        if not any(
            applies(op, "social_post", row.get("post_id"), (row.get("organization_id"), row.get("person_uid")))
            for op in [*revocations, *deletions]
        )
    ]
    if filtered_posts != social_posts or uid_remap:
        (staging / "social_posts.json").unlink(missing_ok=True)
        remapped_posts = rewrite_rows_uid(filtered_posts, uid_remap)
        if remapped_posts or (staging / "social_posts.jsonl").is_file():
            atomic(staging / "social_posts.jsonl", jsonl_bytes(remapped_posts))
        social_posts = remapped_posts
    else:
        social_posts = filtered_posts
        if social_posts and not (staging / "social_posts.jsonl").is_file():
            atomic(staging / "social_posts.jsonl", jsonl_bytes(social_posts))

    raw_envelopes = _load_table_rows(staging, ("content_envelopes.jsonl", "content_envelopes.json"), ())
    content_envelopes_list = normalize_content_envelopes(raw_envelopes)
    if content_envelopes_list or (staging / "content_envelopes.jsonl").is_file():
        atomic(staging / "content_envelopes.jsonl", jsonl_bytes(content_envelopes_list))
    raw_news_articles = _load_table_rows(staging, ("news_articles.jsonl", "news_articles.json"), ())
    if raw_news_articles or (staging / "news_articles.jsonl").is_file():
        atomic(staging / "news_articles.jsonl", jsonl_bytes(raw_news_articles))

    return {
        "bio_profiles": bio_profiles,
        "overseas_tenures": overseas_tenures,
        "overseas_profile_links_absorbed": overseas_profile_links_absorbed,
        "youth_tenures": youth_tenures,
        "youth_placeholders_isolated": youth_placeholders_isolated,
        "staff_snapshots": staff_snapshots,
        "social_profiles_doc": social_profiles_doc,
        "social_posts": social_posts,
        "minor_blocked_posts": minor_blocked_posts,
    }


def _run_temporal_active_state_stage(
    staging: Path,
    *,
    target_season: str,
    clubs: Sequence[Mapping[str, Any]],
    persons: List[Dict[str, Any]],
    reg_doc: Any,
    bio_profiles: Any,
    roster_ledger: Sequence[Mapping[str, Any]],
    master_rows: Sequence[Mapping[str, Any]],
    foreign_rows: Sequence[Mapping[str, Any]],
    norm_season: Sequence[Mapping[str, Any]],
    staff_snapshots: Sequence[Mapping[str, Any]],
    managed_registrations: Mapping[str, Any],
) -> Tuple[Dict[str, Dict[str, Any]], Set[str]]:
    """Compute single temporal active state machine for persons and persist person_registry.json."""
    _active_target_by_uid: Dict[str, str] = {}
    _last_reg_by_uid: Dict[str, Tuple[str, str]] = {}
    _player_uids_evidence: Set[str] = set()
    _org_name_map = {
        str(c.get("organization_id") or "").strip(): str(c.get("canonical_name") or c.get("short_name") or "").strip()
        for c in clubs
        if isinstance(c, Mapping) and c.get("organization_id")
    }

    def _record_reg(uid_v: Any, season_v: Any, club_v: Any, oid_v: Any, active_v: bool) -> None:
        suid = str(uid_v or "").strip()
        sseason = str(season_v or "").strip()
        raw_oid_s = str(oid_v or "").strip()
        raw_club_s = str(club_v or "").strip()
        sclub = (
            _org_name_map.get(raw_club_s)
            or (raw_club_s if raw_club_s and not raw_club_s.startswith("ORG-") else "")
            or _org_name_map.get(raw_oid_s)
            or raw_club_s
        )
        if not suid or not sclub:
            return
        if active_v and sseason == target_season:
            _active_target_by_uid[suid] = sclub
        if sseason:
            prev_lr = _last_reg_by_uid.get(suid)
            if prev_lr is None or sseason >= prev_lr[0]:
                _last_reg_by_uid[suid] = (sseason, sclub)

    for _r in roster_ledger:
        if not isinstance(_r, Mapping):
            continue
        _ruid = str(_r.get("person_uid") or "").strip()
        _rstatus = str(_r.get("status") or "ACTIVE").strip().upper()
        _is_act = _rstatus not in ("CANCELLED", "DEPARTED", "REVOKED")
        _record_reg(_ruid, _r.get("season"), _r.get("club") or _r.get("organization_name"), _r.get("organization_id"), _is_act)
        if _ruid and str(_r.get("role") or "PLAYER").strip().upper() == "PLAYER":
            _player_uids_evidence.add(_ruid)
    for _r in master_rows:
        if isinstance(_r, Mapping) and _r.get("identity_track") != "UNDECIDED":
            _ruid = str(_r.get("person_uid") or _r.get("player_uid") or "").strip()
            _record_reg(_ruid, _r.get("season"), _r.get("club_official") or _r.get("organization_name"), _r.get("organization_id"), True)
            if _ruid:
                _player_uids_evidence.add(_ruid)
    for _r in foreign_rows:
        if isinstance(_r, Mapping) and _r.get("identity_track") != "UNDECIDED":
            _ruid = str(_r.get("person_uid") or _r.get("player_uid") or "").strip()
            _record_reg(_ruid, _r.get("season"), _r.get("club") or _r.get("organization_name"), _r.get("organization_id"), True)
            if _ruid:
                _player_uids_evidence.add(_ruid)
    for _r in norm_season:
        if isinstance(_r, Mapping) and _r.get("person_uid"):
            _player_uids_evidence.add(str(_r["person_uid"]).strip())
    for _r in staff_snapshots:
        if isinstance(_r, Mapping) and _r.get("identity_track") != "UNDECIDED":
            _record_reg(_r.get("person_uid"), _r.get("season"), _r.get("club") or _r.get("organization_name"), _r.get("organization_id"), True)

    _bio_by_uid: Dict[str, Mapping[str, Any]] = {}
    if isinstance(bio_profiles, Mapping):
        _raw_bios = bio_profiles.get("profiles")
        if isinstance(_raw_bios, list):
            for _b in _raw_bios:
                if isinstance(_b, Mapping) and _b.get("person_uid"):
                    _bio_by_uid[str(_b["person_uid"]).strip()] = _b
        elif isinstance(_raw_bios, Mapping):
            for _b in _raw_bios.values():
                if isinstance(_b, Mapping) and _b.get("person_uid"):
                    _bio_by_uid[str(_b["person_uid"]).strip()] = _b
        else:
            for _b in bio_profiles.values():
                if isinstance(_b, Mapping) and _b.get("person_uid"):
                    _bio_by_uid[str(_b["person_uid"]).strip()] = _b

    _person_state_by_uid: Dict[str, Dict[str, Any]] = {}
    for _p in persons:
        if not isinstance(_p, dict) or not _p.get("person_uid"):
            continue
        _puid = str(_p["person_uid"]).strip()
        _bio_row = _bio_by_uid.get(_puid) or {}
        _p_roles_set = {
            str(r).strip().upper()
            for r in (
                _p.get("primary_role"),
                _p.get("entity_role"),
                *(_p.get("roles") or ()),
                _bio_row.get("primary_role"),
                _bio_row.get("current_role"),
            )
            if r
        }
        _is_chronicler = bool(_p_roles_set & _CHRONICLER_ROLES)

        if _is_chronicler:
            _eff_club = _p.get("current_club") or _bio_row.get("current_club")
            if _eff_club:
                _p["current_club"] = _eff_club
        elif _puid in managed_registrations:
            _eff_club = _p.get("current_club")
        else:
            _eff_club = _active_target_by_uid.get(_puid)
            if not _eff_club and _bio_row.get("current_club") and _bio_row.get("current_club_season") == target_season:
                _eff_club = _bio_row.get("current_club")
            _p["current_club"] = _eff_club

        if not _eff_club and not _is_chronicler:
            _orig_club = str(_p.get("current_club") or "").strip()
            _p["current_club"] = None
            _lr = _last_reg_by_uid.get(_puid)
            if _lr is None:
                for _t in _p.get("role_tenures") or ():
                    if isinstance(_t, Mapping):
                        _ts = str(_t.get("season_end") or _t.get("season_start") or "").strip()
                        _tc = str(
                            _t.get("organization_name")
                            or _org_name_map.get(str(_t.get("organization_id") or "").strip())
                            or ""
                        ).strip()
                        if _ts and _tc and (_lr is None or _ts >= _lr[0]):
                            _lr = (_ts, _tc)
            _bio_lr_club = str(_bio_row.get("last_registered_club") or "").strip()
            _bio_lr_season = str(_bio_row.get("registered_season") or "").strip()
            if _bio_lr_club and _bio_lr_season and (_lr is None or _bio_lr_season > _lr[0]):
                _lr = (_bio_lr_season, _bio_lr_club)
            if _lr is not None:
                _p["last_registered_season"] = _lr[0]
                _p["last_registered_club"] = _lr[1]
            elif _orig_club and not _p.get("last_registered_club"):
                _p["last_registered_club"] = _orig_club
            if _bio_row.get("last_registered_organization_id") and not _p.get("last_registered_organization_id"):
                _p["last_registered_organization_id"] = _bio_row["last_registered_organization_id"]
        _eff_role = _p.get("primary_role") or ((_p.get("roles") or [None])[0]) or _p.get("entity_role")
        if not _eff_role and _puid in _player_uids_evidence:
            _eff_role = "PLAYER"
        if _eff_role and not _p.get("primary_role"):
            _p["primary_role"] = _eff_role
        if _eff_role and not _p.get("roles"):
            _p["roles"] = [_eff_role]
        _person_state_by_uid[_puid] = _p

    write_json(
        staging / "person_registry.json",
        {
            **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
            "persons": persons,
        },
    )
    return _person_state_by_uid, _player_uids_evidence
