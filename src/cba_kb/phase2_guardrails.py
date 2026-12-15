"""Phase 2 data fidelity, anti-confusion, and schema guardrails (REQ-267).

Pure-stdlib deterministic guardrails:
- Official JSON implausible/contradictory number withholding (None, never 0) + flagging.
- PERS-GRASS-* grassroots/3x3 disambiguation & signed resolver_decisions + unmerge revocation.
- Sourced person_relationships filtering (OFFICIAL_ANNOUNCEMENT / SELF_STATEMENT only).
- MULTI_SPORT policy domain & four-time validity filtering.
- 10-year UNDECIDED master_rows baseline counter.
"""
from __future__ import annotations

import copy
import math
import re
from typing import Any, Dict, List, Mapping, Sequence, Set, Tuple

from .known_time import known_instant

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_SEASON_START_RE = re.compile(r"^(\d{4})-")
_SIGNED_BY_RE = re.compile(r"^(?=.*[A-Za-z0-9])[A-Za-z0-9_.@-]{2,64}$")

_PLACEHOLDER_BIRTH_DATES = frozenset({"1900-01-01", "1970-01-01", "0000-00-00"})
_ADMITTED_RELATIONSHIP_SOURCES = frozenset({"OFFICIAL_ANNOUNCEMENT", "SELF_STATEMENT"})

FLAG_IMPLAUSIBLE = "OFFICIAL_JSON_IMPLAUSIBLE_NUMBER_WITHHELD"
FLAG_MISMATCH = "OFFICIAL_JSON_MISMATCH_WITHHELD"

_PHYSIOLOGY_BOUNDS: Dict[str, Tuple[float, float]] = {
    "height_cm": (140.0, 250.0),
    "weight_kg": (40.0, 200.0),
    "wingspan_cm": (140.0, 275.0),
    "standing_reach_cm": (180.0, 340.0),
    "body_fat_pct": (1.0, 45.0),
}

_CROSS_SOURCE_TOLERANCE: Dict[str, float] = {
    "height_cm": 2.0,
    "weight_kg": 2.0,
    "wingspan_cm": 2.0,
    "standing_reach_cm": 2.0,
    "body_fat_pct": 1.0,
}

_NON_NEGATIVE_GAME_METRICS = (
    "minutes_played",
    "seconds_played",
    "points",
    "rebounds",
    "offensive_rebounds",
    "defensive_rebounds",
    "assists",
    "steals",
    "blocks",
    "turnovers",
    "fouls",
    "field_goals_made",
    "field_goals_attempted",
    "three_point_made",
    "three_point_attempted",
    "free_throws_made",
    "free_throws_attempted",
)


def _parse_finite_number(val: Any) -> Tuple[bool, float | None]:
    """Return (is_valid_finite_number, float_value). Rejects bool, NaN, Inf, and non-numeric strings."""
    if val is None:
        return True, None
    if isinstance(val, bool):
        return False, None
    if isinstance(val, (int, float)):
        fval = float(val)
        if not math.isfinite(fval):
            return False, None
        return True, fval
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return True, None
        try:
            fval = float(s)
        except ValueError:
            return False, None
        if not math.isfinite(fval):
            return False, None
        return True, fval
    return False, None


def _append_flag(row: Dict[str, Any], flag: str) -> None:
    flags = row.get("data_quality_flags")
    if not isinstance(flags, list):
        flags = []
    if flag not in flags:
        flags.append(flag)
    row["data_quality_flags"] = flags


def is_implausible_birth_date(val: Any) -> bool:
    """Return True when a birth_date string is a known placeholder or out of range."""
    if not isinstance(val, str):
        return False
    s = val.strip()
    if not s:
        return False
    if s in _PLACEHOLDER_BIRTH_DATES:
        return True
    m = _ISO_DATE_RE.match(s)
    if not m:
        return False
    year = int(m.group(1))
    return year < 1940 or year > 2016


def is_implausible_body_metric(field: str, val: Any) -> bool:
    """Return True when a physical/bio numeric field violates type, finiteness, or physiological bounds."""
    bounds = _PHYSIOLOGY_BOUNDS.get(field)
    if bounds is None or val is None:
        return False
    ok, fval = _parse_finite_number(val)
    if not ok:
        return True
    if fval is None:
        return False
    lo, hi = bounds
    return fval <= 0.0 or fval < lo or fval > hi


def _withhold_bio_or_combine_row(
    row: Mapping[str, Any],
    *,
    domain: str,
    anomalies: List[Dict[str, Any]],
) -> Dict[str, Any]:
    out = copy.deepcopy(dict(row))
    uid = str(out.get("person_uid") or "").strip()
    rid = str(out.get("record_id") or uid or "").strip()

    for fld in _PHYSIOLOGY_BOUNDS:
        if fld in out and out[fld] is not None and is_implausible_body_metric(fld, out[fld]):
            bad_val = out[fld]
            out[fld] = None
            _append_flag(out, FLAG_IMPLAUSIBLE)
            anomalies.append({
                "person_uid": uid,
                "domain": domain,
                "record_id": rid,
                "field": fld,
                "withheld_value": str(bad_val) if isinstance(bad_val, float) and not math.isfinite(bad_val) else bad_val,
                "flag": FLAG_IMPLAUSIBLE,
                "reason": f"{fld}={bad_val!r} invalid or out of physiological bounds",
            })

    if "birth_date" in out and out["birth_date"] is not None and is_implausible_birth_date(out["birth_date"]):
        bad_bd = out["birth_date"]
        out["birth_date"] = None
        _append_flag(out, FLAG_IMPLAUSIBLE)
        anomalies.append({
            "person_uid": uid,
            "domain": domain,
            "record_id": rid,
            "field": "birth_date",
            "withheld_value": bad_bd,
            "flag": FLAG_IMPLAUSIBLE,
            "reason": f"birth_date={bad_bd!r} placeholder or out of range",
        })

    return out


def _withhold_game_log_row(
    row: Mapping[str, Any],
    anomalies: List[Dict[str, Any]],
) -> Dict[str, Any]:
    out = copy.deepcopy(dict(row))
    uid = str(out.get("person_uid") or out.get("player_uid") or "").strip()
    rid = str(out.get("record_id") or out.get("game_id") or "").strip()
    metrics = out.get("metrics")
    if not isinstance(metrics, dict):
        metrics = dict(metrics) if isinstance(metrics, Mapping) else {}
        out["metrics"] = metrics

    def _withhold_metric(fld: str, reason: str, flag: str = FLAG_IMPLAUSIBLE) -> None:
        bad_val = metrics.get(fld) if fld in metrics else out.get(fld)
        if fld in metrics:
            metrics[fld] = None
        if fld in out:
            out[fld] = None
        _append_flag(out, flag)
        anomalies.append({
            "person_uid": uid,
            "domain": "game_logs",
            "record_id": rid,
            "field": fld,
            "withheld_value": str(bad_val) if isinstance(bad_val, float) and not math.isfinite(bad_val) else bad_val,
            "flag": flag,
            "reason": reason,
        })

    for fld in (*_NON_NEGATIVE_GAME_METRICS, "plus_minus"):
        val = metrics.get(fld) if fld in metrics else out.get(fld)
        if val is None:
            continue
        ok, fval = _parse_finite_number(val)
        if not ok or (fld != "plus_minus" and fval is not None and fval < 0.0):
            _withhold_metric(fld, f"{fld}={val!r} invalid, non-finite, or negative statistic")

    is_dnp = out.get("did_not_play") is True or bool(str(out.get("dnp_reason") or "").strip())
    if is_dnp:
        for fld in _NON_NEGATIVE_GAME_METRICS:
            val = metrics.get(fld) if fld in metrics else out.get(fld)
            ok, fval = _parse_finite_number(val)
            if ok and fval is not None and fval > 0.0:
                _withhold_metric(fld, f"{fld}={val!r} positive statistic on DNP game")

    def _mget(fld: str) -> float | None:
        val = metrics.get(fld) if fld in metrics else out.get(fld)
        ok, fval = _parse_finite_number(val)
        return fval if ok else None

    fgm, fga = _mget("field_goals_made"), _mget("field_goals_attempted")
    if fgm is not None and fga is not None and fgm > fga:
        _withhold_metric("field_goals_made", f"field_goals_made({fgm}) > field_goals_attempted({fga})")
        _withhold_metric("field_goals_attempted", f"field_goals_made({fgm}) > field_goals_attempted({fga})")

    tpm, tpa = _mget("three_point_made"), _mget("three_point_attempted")
    if tpm is not None and tpa is not None and tpm > tpa:
        _withhold_metric("three_point_made", f"three_point_made({tpm}) > three_point_attempted({tpa})")
        _withhold_metric("three_point_attempted", f"three_point_made({tpm}) > three_point_attempted({tpa})")

    fgm_cur = _mget("field_goals_made")
    tpm_cur = _mget("three_point_made")
    if tpm_cur is not None and fgm_cur is not None and tpm_cur > fgm_cur:
        _withhold_metric("three_point_made", f"three_point_made({tpm_cur}) > field_goals_made({fgm_cur})")

    ftm, fta = _mget("free_throws_made"), _mget("free_throws_attempted")
    if ftm is not None and fta is not None and ftm > fta:
        _withhold_metric("free_throws_made", f"free_throws_made({ftm}) > free_throws_attempted({fta})")
        _withhold_metric("free_throws_attempted", f"free_throws_made({ftm}) > free_throws_attempted({fta})")

    # Shot-to-points mathematical identity: when made components are complete, enforce exact
    # points == 2*fgm + tpm + ftm; otherwise fall back to attempt upper bound.
    pts = _mget("points")
    fga_id, tpa_id, fta_id = _mget("field_goals_attempted"), _mget("three_point_attempted"), _mget("free_throws_attempted")
    fgm_id, tpm_id, ftm_id = _mget("field_goals_made"), _mget("three_point_made"), _mget("free_throws_made")
    if pts is not None and fgm_id is not None and tpm_id is not None and ftm_id is not None:
        expected_pts = 2.0 * fgm_id + tpm_id + ftm_id
        if abs(pts - expected_pts) > 1e-6:
            _withhold_metric(
                "points",
                f"points({pts}) != 2*fgm({fgm_id})+tpm({tpm_id})+ftm({ftm_id})={expected_pts}",
                flag=FLAG_MISMATCH,
            )
            pts = None
    elif pts is not None and fga_id is not None and tpa_id is not None and fta_id is not None:
        max_pts = 2.0 * fga_id + tpa_id + fta_id
        if pts > max_pts + 1e-6:
            _withhold_metric(
                "points",
                f"points({pts}) > max_possible_points({max_pts})",
                flag=FLAG_MISMATCH,
            )
            pts = None

    derived_pts = out.get("derived_points")
    ok_dp, dp_val = _parse_finite_number(derived_pts)
    if derived_pts is not None and (not ok_dp or (pts is not None and dp_val is not None and dp_val != pts)):
        out["derived_points"] = None
        _append_flag(out, FLAG_MISMATCH)
        anomalies.append({
            "person_uid": uid,
            "domain": "game_logs",
            "record_id": rid,
            "field": "derived_points",
            "withheld_value": derived_pts,
            "flag": FLAG_MISMATCH,
            "reason": f"derived_points({derived_pts}) != official points({pts})",
        })

    return out


def withhold_and_flag_implausible_official_numbers(
    bio_profiles: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]],
    combine_rows: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
) -> Tuple[Any, List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Withhold implausible/contradictory official JSON numbers to None and emit anomaly flags."""
    anomalies: List[Dict[str, Any]] = []

    if isinstance(bio_profiles, Mapping):
        clean_bios: Any = {
            k: _withhold_bio_or_combine_row(v, domain="person_bio_profiles", anomalies=anomalies)
            if isinstance(v, Mapping) else v
            for k, v in bio_profiles.items()
        }
    else:
        clean_bios = [
            _withhold_bio_or_combine_row(v, domain="person_bio_profiles", anomalies=anomalies)
            for v in (bio_profiles or ())
            if isinstance(v, Mapping)
        ]

    clean_combines = [
        _withhold_bio_or_combine_row(r, domain="physical_combine_metrics", anomalies=anomalies)
        for r in (combine_rows or ())
        if isinstance(r, Mapping)
    ]

    # Cross-source conflict detection for combine metrics grouped by (person_uid, season)
    by_person_season: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for row in clean_combines:
        uid = str(row.get("person_uid") or "").strip()
        ss = str(row.get("season") or "").strip()
        if uid:
            by_person_season.setdefault((uid, ss), []).append(row)
    for (uid, ss), group in by_person_season.items():
        if len(group) < 2:
            continue
        for fld, tol in _CROSS_SOURCE_TOLERANCE.items():
            vals: List[float] = []
            for r in group:
                ok, fval = _parse_finite_number(r.get(fld))
                if ok and fval is not None:
                    vals.append(fval)
            if len(vals) >= 2 and (max(vals) - min(vals)) > tol:
                for r in group:
                    if r.get(fld) is not None:
                        bad_v = r[fld]
                        r[fld] = None
                        _append_flag(r, FLAG_MISMATCH)
                        anomalies.append({
                            "person_uid": uid,
                            "domain": "physical_combine_metrics",
                            "record_id": str(r.get("record_id") or f"{uid}:{ss}"),
                            "field": fld,
                            "withheld_value": bad_v,
                            "flag": FLAG_MISMATCH,
                            "reason": f"cross-source conflict on {fld}: {vals}",
                        })

    clean_games = [
        _withhold_game_log_row(r, anomalies)
        for r in (game_logs or ())
        if isinstance(r, Mapping)
    ]

    return clean_bios, clean_combines, clean_games, anomalies


def resolve_grassroots_bridges(
    resolver_decisions: Sequence[Mapping[str, Any]],
    unmerge_rows: Sequence[Mapping[str, Any]],
    verified_shas: Set[str] | frozenset[str] = frozenset(),
) -> Dict[str, List[Dict[str, Any]]]:
    """Return active signed PERS-GRASS-* -> PERS-* bridges not revoked in unmerge ledger (fail-closed)."""
    if not verified_shas:
        return {}
    normalized_verified = {str(s).strip().lower() for s in verified_shas if isinstance(s, str)}

    revoked_ids: Set[str] = set()
    revoked_pairs: Set[Tuple[str, str]] = set()
    for u in unmerge_rows or ():
        if not isinstance(u, Mapping):
            continue
        st = str(u.get("status") or "").strip().upper()
        if st in ("REVOKED", "UNMERGED") or "operated_at" in u:
            did = str(u.get("decision_id") or "").strip()
            if did:
                revoked_ids.add(did)
            src = str(u.get("source_uid") or "").strip()
            dst = str(u.get("target_uid") or "").strip()
            if src and dst:
                revoked_pairs.add((src, dst))

    bridges: Dict[str, List[Dict[str, Any]]] = {}
    for row in resolver_decisions or ():
        if not isinstance(row, Mapping):
            continue
        if str(row.get("decision") or "").strip().upper() != "CONFIRMED_SAME_PERSON":
            continue
        did = str(row.get("decision_id") or "").strip()
        src = str(row.get("source_uid") or "").strip()
        dst = str(row.get("target_uid") or "").strip()
        ev_sha = str(row.get("evidence_sha256") or "").strip().lower()
        signed_by = str(row.get("signed_by") or "").strip()
        signed_at = str(row.get("signed_at") or "").strip()
        if not (did and src.startswith("PERS-GRASS-") and dst.startswith("PERS-") and not dst.startswith("PERS-GRASS-")):
            continue
        if not (_SIGNED_BY_RE.fullmatch(signed_by) and known_instant(signed_at) is not None):
            continue
        if not _SHA256_RE.fullmatch(ev_sha) or ev_sha not in normalized_verified:
            continue
        if did in revoked_ids or (src, dst) in revoked_pairs:
            continue
        bridges.setdefault(dst, []).append(dict(row))
    return bridges


def resolve_ten_year_master_row_bridges(
    resolver_decisions: Sequence[Mapping[str, Any]],
    unmerge_rows: Sequence[Mapping[str, Any]],
    verified_shas: Set[str] | frozenset[str] = frozenset(),
    *,
    matched_revocations: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Set[str]]:
    """Return (active_decisions_by_record_key, verified_revoked_record_keys) for TEN_YEAR_MASTER_ROW."""
    if not verified_shas:
        return {}, set()
    normalized_verified = {str(s).strip().lower() for s in verified_shas if isinstance(s, str)}

    revoked_entries: List[Dict[str, Any]] = []
    for u in unmerge_rows or ():
        if not isinstance(u, Mapping):
            continue
        st = str(u.get("status") or "").strip().upper()
        if st not in ("REVOKED", "UNMERGED") and "operated_at" not in u:
            continue
        op_by = u.get("operated_by")
        op_at = u.get("operated_at")
        if not (isinstance(op_by, str) and _SIGNED_BY_RE.fullmatch(op_by.strip()) and isinstance(op_at, str) and known_instant(op_at) is not None):
            continue
        did = str(u.get("decision_id") or "").strip() if isinstance(u.get("decision_id"), str) else ""
        rk = str(u.get("record_key") or "").strip() if isinstance(u.get("record_key"), str) else ""
        dst = str(u.get("target_uid") or "").strip() if isinstance(u.get("target_uid"), str) else ""
        src = str(u.get("source_uid") or "").strip() if isinstance(u.get("source_uid"), str) else ""
        if did or rk or (src and dst):
            revoked_entries.append({"did": did, "rk": rk, "dst": dst, "src": src, "raw": dict(u)})

    _ALLOWED_SCOPES = frozenset({
        "TEN_YEAR_MASTER_ROW",
        "EXISTING_REGISTRY_PERS",
        "HISTORICAL_VETERAN_CROSS_CLUB_OR_COACH",
        "HISTORICAL_SHENZHEN_SINGLE_CLUB",
    })
    _ALLOWED_DECISIONS = frozenset({
        "CONFIRMED_SAME_PERSON",
        "MINT_HISTORICAL_SEED_AND_BRIDGE",
        "BRIDGE_EXISTING_PERS",
        "BRIDGE_TO_EXISTING_PERSON",
    })

    expanded_rows: List[Dict[str, Any]] = []
    seen_raw_dids: Dict[str, Tuple[str, Tuple[str, ...]]] = {}
    for raw_r in resolver_decisions or ():
        if not isinstance(raw_r, Mapping):
            continue
        r_copy = dict(raw_r)
        if not r_copy.get("record_key") and r_copy.get("source_row_key"):
            r_copy["record_key"] = r_copy["source_row_key"]
        if not r_copy.get("decision_id") and r_copy.get("candidate_id"):
            r_copy["decision_id"] = r_copy["candidate_id"]
        if not r_copy.get("target_uid") and r_copy.get("target_person_uid"):
            r_copy["target_uid"] = r_copy["target_person_uid"]
        _chk_did = str(r_copy.get("decision_id") or "").strip()
        if _chk_did:
            _chk_dst = str(r_copy.get("target_uid") or "").strip()
            _chk_mrks = r_copy.get("member_record_keys")
            _chk_rks = (
                tuple(sorted(str(x).strip() for x in _chk_mrks if isinstance(x, str) and str(x).strip()))
                if (not r_copy.get("record_key") and isinstance(_chk_mrks, (list, tuple)))
                else ((str(r_copy.get("record_key") or "").strip(),) if str(r_copy.get("record_key") or "").strip() else ())
            )
            if _chk_rks:
                _chk_sig = (_chk_dst, _chk_rks)
                if _chk_did in seen_raw_dids and seen_raw_dids[_chk_did] != _chk_sig:
                    raise ValueError(f"CONFLICTING_RESOLVER_DECISION_ID:{_chk_did}")
                seen_raw_dids[_chk_did] = _chk_sig
        if not r_copy.get("record_key") and isinstance(r_copy.get("member_record_keys"), (list, tuple)):
            base_did = str(r_copy.get("decision_id") or "").strip()
            for idx_m, mrk in enumerate(r_copy["member_record_keys"]):
                if isinstance(mrk, str) and mrk.strip():
                    mrk_s = mrk.strip()
                    sub = dict(r_copy)
                    sub["record_key"] = mrk_s
                    if base_did:
                        sub["decision_id"] = base_did
                        sub["parent_decision_id"] = base_did
                        sub["member_decision_id"] = f"{base_did}#{mrk_s}"
                        sub["_legacy_member_decision_id"] = f"{base_did}:{idx_m}"
                    expanded_rows.append(sub)
        else:
            expanded_rows.append(r_copy)

    active: Dict[str, Dict[str, Any]] = {}
    verified_revoked_rks: Set[str] = set()
    for row in expanded_rows:
        scope_raw = row.get("bridge_scope")
        dec_raw = row.get("decision")
        if not isinstance(scope_raw, str) or scope_raw.strip().upper() not in _ALLOWED_SCOPES:
            continue
        if not isinstance(dec_raw, str) or dec_raw.strip().upper() not in _ALLOWED_DECISIONS:
            continue
        scope_u = scope_raw.strip().upper()
        dec_u = "BRIDGE_EXISTING_PERS" if dec_raw.strip().upper() == "BRIDGE_TO_EXISTING_PERSON" else dec_raw.strip().upper()
        row["decision"] = dec_u
        did_raw = row.get("decision_id")
        rk_raw = row.get("record_key")
        dst_raw = row.get("target_uid")
        ev_sha_raw = row.get("evidence_sha256") if row.get("evidence_sha256") is not None else row.get("evidence_raw_sha256")
        signed_by_raw = row.get("signed_by")
        signed_at_raw = row.get("signed_at")
        if not all(isinstance(v, str) for v in (did_raw, rk_raw, dst_raw, ev_sha_raw, signed_by_raw, signed_at_raw)):
            continue
        did = did_raw.strip()
        rk = rk_raw.strip()
        dst = dst_raw.strip()
        ev_sha = ev_sha_raw.strip().lower()
        signed_by = signed_by_raw.strip()
        signed_at = signed_at_raw.strip()
        if not (did and rk and dst.startswith("PERS-")) or dst.startswith("PERS-GRASS-"):
            continue
        if scope_u == "EXISTING_REGISTRY_PERS":
            if dec_u not in ("BRIDGE_EXISTING_PERS", "CONFIRMED_SAME_PERSON") or dst.startswith("PERS-HIST-"):
                continue
        elif scope_u in ("HISTORICAL_VETERAN_CROSS_CLUB_OR_COACH", "HISTORICAL_SHENZHEN_SINGLE_CLUB"):
            if dec_u not in ("MINT_HISTORICAL_SEED_AND_BRIDGE", "CONFIRMED_SAME_PERSON") or not dst.startswith("PERS-HIST-"):
                continue
        if dec_u == "MINT_HISTORICAL_SEED_AND_BRIDGE" and not dst.startswith("PERS-HIST-"):
            continue
        if dec_u == "BRIDGE_EXISTING_PERS" and dst.startswith("PERS-HIST-"):
            continue
        if not (_SIGNED_BY_RE.fullmatch(signed_by) and known_instant(signed_at) is not None):
            continue
        if not _SHA256_RE.fullmatch(ev_sha) or ev_sha not in normalized_verified:
            continue
        parent_did = str(row.get("parent_decision_id") or did).strip()
        member_did = str(row.get("member_decision_id") or "").strip()
        legacy_idx_did = str(row.get("_legacy_member_decision_id") or "").strip()
        row_did_tokens = {tok for tok in (did, parent_did, member_did, legacy_idx_did) if tok}
        matched_rev: Optional[Dict[str, Any]] = None
        for rev in revoked_entries:
            if rev["dst"] and rev["dst"] != dst:
                continue
            if rev["rk"]:
                if rev["rk"] == rk and (not rev["did"] or rev["did"] in row_did_tokens):
                    matched_rev = rev["raw"]
                    break
            elif rev["did"] and rev["did"] in row_did_tokens:
                matched_rev = rev["raw"]
                break
        if matched_rev is not None:
            verified_revoked_rks.add(rk)
            if matched_revocations is not None:
                enriched = dict(matched_rev)
                enriched.setdefault("decision_id", did)
                enriched.setdefault("record_key", rk)
                enriched.setdefault("target_uid", dst)
                if isinstance(row.get("organization_id"), str) and row["organization_id"].strip():
                    enriched.setdefault("organization_id", row["organization_id"].strip())
                matched_revocations.append(enriched)
            continue
        clean_row = {k: v for k, v in row.items() if k != "_legacy_member_decision_id"}
        active[rk] = clean_row
    return active, verified_revoked_rks


def filter_sourced_relationships(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Admit only OFFICIAL_ANNOUNCEMENT / SELF_STATEMENT relationships with raw_sha256 + quote_span."""
    admitted: List[Dict[str, Any]] = []
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        src_type = str(row.get("source_type") or "").strip().upper()
        if src_type not in _ADMITTED_RELATIONSHIP_SOURCES:
            continue
        sha = str(row.get("raw_sha256") or "").strip()
        quote = str(row.get("quote_span") or "").strip()
        if not (_SHA256_RE.fullmatch(sha) and quote):
            continue
        admitted.append(dict(row))
    return admitted


def filter_policies_by_domain_and_date(
    policies: Sequence[Mapping[str, Any]],
    *,
    applicable_domain: str | None = None,
    active_on_date: str | None = None,
) -> List[Dict[str, Any]]:
    """Filter ruleset/policy rows by applicable_domain and four-time [effective_from, effective_to]."""
    dom = str(applicable_domain or "").strip().upper()
    dt = str(active_on_date or "").strip()
    out: List[Dict[str, Any]] = []
    for row in policies or ():
        if not isinstance(row, Mapping):
            continue
        if dom:
            domains = [str(d).strip().upper() for d in (row.get("applicable_domains") or ()) if str(d).strip()]
            if domains and dom not in domains:
                continue
        if dt:
            eff_from = str(row.get("effective_from") or "").strip()
            eff_to = str(row.get("effective_to") or "").strip()
            if eff_from and dt < eff_from:
                continue
            if eff_to and dt > eff_to:
                continue
        out.append(dict(row))
    return out


def count_ten_year_undecided_rows(master_rows: Sequence[Mapping[str, Any]]) -> Tuple[int, int]:
    """Return (shenzhen_ten_year_undecided_rows, league_ten_year_undecided_rows) for 2017-2024."""
    sz_count = 0
    league_count = 0
    for row in master_rows or ():
        if not isinstance(row, Mapping):
            continue
        puid = str(row.get("person_uid") or "").strip()
        if puid.startswith("PERS-"):
            continue
        season = str(row.get("season") or "").strip()
        m = _SEASON_START_RE.match(season)
        if not m:
            continue
        yr = int(m.group(1))
        if not (2017 <= yr <= 2024):
            continue
        league_count += 1
        org = str(row.get("organization_id") or row.get("org_id") or row.get("team_id") or "").strip()
        club = str(row.get("organization_name") or row.get("club_official") or row.get("club") or "").strip()
        if org == "ORG-CBA-SHENZHEN" or "深圳" in club or "新世纪" in club:
            sz_count += 1
    return sz_count, league_count
