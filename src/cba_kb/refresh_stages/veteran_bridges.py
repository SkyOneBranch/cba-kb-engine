"""Stage 4 (REQ-270 E1) ten-year veteran dual-channel bridges & coach seat backfill."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..phase2_guardrails import resolve_ten_year_master_row_bridges

_SHA64_RE = re.compile(r"^[0-9a-f]{64}$")
ATTESTED_SEED_HISTORY_SHAS: frozenset[str] = frozenset(
    {
        "ec36b449034be8291ed3cc8ae440e5c71d96f76c388e06cb00ab49878c321f6e",
    }
)


def collect_attested_history_seed_shas(
    history_items: Sequence[Any],
    *,
    extra_shas: Sequence[str] = (),
) -> Set[str]:
    """Collect attested 64-hex SHAs from seed_v260_history directories (recomputing content digest)."""
    out: Set[str] = set(ATTESTED_SEED_HISTORY_SHAS)
    for s in extra_shas:
        norm = str(s or "").strip().lower()
        if _SHA64_RE.fullmatch(norm):
            out.add(norm)
    for item in history_items or ():
        files = getattr(item, "files", None)
        if not isinstance(files, Mapping):
            continue
        for rel, blob in files.items():
            rel_s = str(rel or "").replace("\\", "/")
            if not rel_s.startswith("evidence/"):
                continue
            p_rel = Path(rel_s)
            if p_rel.suffix.lower() not in (".txt", ".json", ".csv"):
                continue
            stem = p_rel.stem.strip().lower()
            if _SHA64_RE.fullmatch(stem) and isinstance(blob, (bytes, bytearray)):
                if hashlib.sha256(blob).hexdigest() == stem:
                    out.add(stem)
    return out


def _append_tenure_unique(person: Dict[str, Any], tenure: Dict[str, Any]) -> None:
    tenures = person.setdefault("role_tenures", [])
    if not isinstance(tenures, list):
        tenures = []
        person["role_tenures"] = tenures
    key = (
        str(tenure.get("organization_id") or "").strip(),
        str(tenure.get("season") or "").strip(),
        str(tenure.get("role") or "").strip().upper(),
    )
    for existing in tenures:
        if not isinstance(existing, Mapping):
            continue
        ekey = (
            str(existing.get("organization_id") or "").strip(),
            str(existing.get("season") or "").strip(),
            str(existing.get("role") or "").strip().upper(),
        )
        if ekey == key:
            return
    tenures.append(tenure)


def apply_ten_year_veteran_bridges(
    master_rows: List[Dict[str, Any]],
    persons: List[Dict[str, Any]],
    staff_snapshots: List[Dict[str, Any]],
    coach_facets: List[Dict[str, Any]],
    *,
    resolver_decisions: Sequence[Mapping[str, Any]],
    unmerge_rows: Sequence[Mapping[str, Any]],
    verified_shas: Set[str] | frozenset[str],
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
    person_state_by_uid: Optional[Dict[str, Dict[str, Any]]] = None,
    matched_revocations: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[int, Set[str]]:
    """Apply signed TEN_YEAR_MASTER_ROW bridges, mint PERS-HIST-*, and backfill coach seats.

    Returns ``(bound_count, revoked_master_record_keys)``.
    """
    active_by_rk, revoked_rks = resolve_ten_year_master_row_bridges(
        resolver_decisions,
        unmerge_rows,
        verified_shas,
        matched_revocations=matched_revocations,
    )
    if not active_by_rk and not revoked_rks:
        return 0, set()

    persons_by_uid: Dict[str, Dict[str, Any]] = {}
    for p in persons:
        if isinstance(p, dict) and p.get("person_uid"):
            persons_by_uid[str(p["person_uid"]).strip()] = p

    bound_count = 0
    bridged_names_by_uid: Dict[str, Set[str]] = {}
    coach_eligible_uids: Set[str] = set()

    for mrow in master_rows:
        if not isinstance(mrow, dict):
            continue
        rk = str(mrow.get("record_key") or "").strip()
        if not rk:
            continue
        if rk in revoked_rks:
            mrow["person_uid"] = None
            continue
        dec = active_by_rk.get(rk)
        if not dec:
            continue
        target_uid = str(dec.get("target_uid") or "").strip()
        if not target_uid:
            continue
        dec_class = str(dec.get("class") or "").strip().upper()
        dec_scope = str(dec.get("bridge_scope") or "").strip().upper()
        dec_act = str(dec.get("decision") or "").strip().upper()
        if (dec_scope == "EXISTING_REGISTRY_PERS" or dec_act == "BRIDGE_EXISTING_PERS") and target_uid not in persons_by_uid:
            continue
        mrow["person_uid"] = target_uid
        bound_count += 1

        pname = str(mrow.get("player_name") or dec.get("player_name") or "").strip()
        org_id = str(mrow.get("organization_id") or dec.get("organization_id") or "").strip()
        season = str(mrow.get("season") or dec.get("season") or "").strip()
        if pname:
            bridged_names_by_uid.setdefault(target_uid, set()).add(pname)
        if dec_scope == "HISTORICAL_SHENZHEN_SINGLE_CLUB":
            pass
        elif (
            dec_class in ("HISTORICAL_VETERAN_CROSS_CLUB_OR_COACH", "EXISTING_REGISTRY_PERS", "A", "B1")
            or dec_scope in ("HISTORICAL_VETERAN_CROSS_CLUB_OR_COACH", "EXISTING_REGISTRY_PERS")
            or dec_act == "BRIDGE_EXISTING_PERS"
            or (dec_scope == "TEN_YEAR_MASTER_ROW" and target_uid.startswith("PERS-HIST-"))
        ):
            coach_eligible_uids.add(target_uid)

        person = persons_by_uid.get(target_uid)
        if person is None:
            person = {
                "person_uid": target_uid,
                "canonical_name": pname or target_uid,
                "aliases": [pname] if pname else [],
                "primary_organization_id": org_id,
                "role_tenures": [],
                "historical_bridge_source": "TEN_YEAR_MASTER_ROW",
            }
            persons.append(person)
            persons_by_uid[target_uid] = person
        elif pname:
            aliases = person.setdefault("aliases", [])
            if isinstance(aliases, list) and pname not in aliases:
                aliases.append(pname)

        if org_id and season:
            _append_tenure_unique(
                person,
                {
                    "organization_id": org_id,
                    "season": season,
                    "role": "PLAYER",
                    "status": "HISTORICAL",
                },
            )

    # Bidirectional coach seat backfill (never overwrite conflicting existing PERS-* or absorb homonyms)
    name_to_uid: Dict[str, str] = {}
    ambiguous_names: Set[str] = set()
    for uid in coach_eligible_uids:
        for nm in bridged_names_by_uid.get(uid, ()):
            if nm in name_to_uid and name_to_uid[nm] != uid:
                ambiguous_names.add(nm)
            else:
                name_to_uid[nm] = uid
    for p in persons:
        if not isinstance(p, Mapping):
            continue
        puid = str(p.get("person_uid") or "").strip()
        pnm = str(p.get("canonical_name") or "").strip()
        if pnm and puid and pnm in name_to_uid and name_to_uid[pnm] != puid:
            ambiguous_names.add(pnm)
    for mrow in master_rows:
        if not isinstance(mrow, Mapping):
            continue
        mnm = str(mrow.get("player_name") or "").strip()
        muid = str(mrow.get("person_uid") or "").strip()
        if mnm and mnm in name_to_uid and muid != name_to_uid[mnm]:
            ambiguous_names.add(mnm)
    for collection in (staff_snapshots, coach_facets):
        for rec in collection:
            if not isinstance(rec, Mapping):
                continue
            rnm = str(rec.get("name") or rec.get("coach_name") or rec.get("canonical_name") or "").strip()
            ruid = str(rec.get("person_uid") or "").strip()
            if rnm and ruid and rnm in name_to_uid and ruid != name_to_uid[rnm]:
                ambiguous_names.add(rnm)
    for nm in ambiguous_names:
        name_to_uid.pop(nm, None)

    if name_to_uid:
        for collection in (staff_snapshots, coach_facets):
            for rec in collection:
                if not isinstance(rec, dict):
                    continue
                cur_uid = str(rec.get("person_uid") or "").strip()
                if cur_uid.startswith("PERS-"):
                    continue
                cname = str(rec.get("name") or rec.get("coach_name") or rec.get("canonical_name") or "").strip()
                matched_uid = name_to_uid.get(cname)
                if not matched_uid:
                    continue
                rec["person_uid"] = matched_uid
                person = persons_by_uid.get(matched_uid)
                s_org = str(rec.get("organization_id") or "").strip()
                s_season = str(rec.get("season") or "").strip()
                s_role = str(rec.get("role_code") or rec.get("role") or "HEAD_COACH").strip().upper()
                if person is not None and s_org and s_season:
                    _append_tenure_unique(
                        person,
                        {
                            "organization_id": s_org,
                            "season": s_season,
                            "role": s_role,
                            "status": "ACTIVE",
                        },
                    )
                    person["primary_organization_id"] = s_org

    if organizations is not None:
        from .anchoring import _normalize_role_tenures

        org_name_by_id = {
            str(o.get("organization_id") or "").strip(): str(
                o.get("short_name") or o.get("canonical_name") or ""
            ).strip()
            for o in organizations
            if isinstance(o, Mapping) and o.get("organization_id")
        }
        for uid in bridged_names_by_uid:
            p = persons_by_uid.get(uid)
            if p is not None:
                _normalize_role_tenures(p, organizations=organizations)
                p_oid = str(p.get("primary_organization_id") or "").strip()
                if uid.startswith("PERS-HIST-"):
                    p["current_club"] = None
                    p.pop("primary_club", None)
                    latest_s, latest_c = "", ""
                    for t in p.get("role_tenures") or ():
                        if isinstance(t, Mapping) and str(t.get("role") or "PLAYER").upper() == "PLAYER":
                            ts = str(t.get("season_end") or t.get("season_start") or t.get("season") or "").strip()
                            tc = str(t.get("organization_name") or org_name_by_id.get(str(t.get("organization_id") or "").strip()) or "").strip()
                            if ts and tc and ts >= latest_s:
                                latest_s, latest_c = ts, tc
                    if latest_s and latest_c:
                        p["last_registered_season"] = latest_s
                        p["last_registered_club"] = latest_c
                elif p_oid and p_oid in org_name_by_id:
                    p.setdefault("primary_club", org_name_by_id[p_oid])
                if person_state_by_uid is not None and uid not in person_state_by_uid:
                    person_state_by_uid[uid] = {
                        "person_uid": uid,
                        "current_club": p.get("current_club"),
                        "primary_role": p.get("primary_role") or "PLAYER",
                    }

    return bound_count, revoked_rks


def wire_ten_year_veteran_bridges(
    *,
    staging: Path,
    source: Any,
    history: Sequence[Any],
    master_rows: List[Dict[str, Any]],
    persons: List[Dict[str, Any]],
    staff_snapshots: List[Dict[str, Any]],
    reg_doc: Any,
    unmerge_rows: Sequence[Mapping[str, Any]],
    blocked_ten_year_targets: Set[str],
    verified_originals_shas: Sequence[str] = (),
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
    person_state_by_uid: Optional[Dict[str, Dict[str, Any]]] = None,
    verified_ten_year_revocations: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[int, Set[str]]:
    """Load resolver_decisions + coach_role_facets from staging/inputs and apply E1 bridges."""
    import json

    from ..common import atomic
    from ..identity_links import jsonl_bytes
    from ..mcp_tools import _parse_json_or_jsonl_bytes

    decisions: List[Dict[str, Any]] = []
    seen_dids: Set[str] = set()
    for item in [*history, source]:
        files = getattr(item, "files", None)
        if isinstance(files, Mapping):
            for k in ("resolver_decisions.jsonl", "resolver_decisions.json"):
                if k in files:
                    for row in _parse_json_or_jsonl_bytes(files[k]):
                        if isinstance(row, Mapping):
                            did = str(row.get("decision_id") or "").strip()
                            if not did or did not in seen_dids:
                                if did:
                                    seen_dids.add(did)
                                decisions.append(dict(row))
    for k in ("resolver_decisions.jsonl", "resolver_decisions.json"):
        p = staging / k
        if p.is_file():
            for row in _parse_json_or_jsonl_bytes(p.read_bytes()):
                if isinstance(row, Mapping):
                    did = str(row.get("decision_id") or "").strip()
                    if not did or did not in seen_dids:
                        if did:
                            seen_dids.add(did)
                        decisions.append(dict(row))

    team_staff_path = staging / "team_staff_snapshots.jsonl"
    team_staff_rows: List[Dict[str, Any]] = (
        [dict(r) for r in _parse_json_or_jsonl_bytes(team_staff_path.read_bytes()) if isinstance(r, Mapping)]
        if team_staff_path.is_file()
        else []
    )
    facets_path = staging / "coach_role_facets.jsonl"
    coach_facets: List[Dict[str, Any]] = (
        [dict(r) for r in _parse_json_or_jsonl_bytes(facets_path.read_bytes()) if isinstance(r, Mapping)]
        if facets_path.is_file()
        else []
    )

    verified_shas = collect_attested_history_seed_shas(
        [source, *history],
        extra_shas=verified_originals_shas,
    )
    all_staff = [*staff_snapshots, *team_staff_rows]
    bound_count, revoked_rks = apply_ten_year_veteran_bridges(
        master_rows,
        persons,
        all_staff,
        coach_facets,
        resolver_decisions=decisions,
        unmerge_rows=unmerge_rows,
        verified_shas=verified_shas,
        organizations=organizations,
        person_state_by_uid=person_state_by_uid,
        matched_revocations=verified_ten_year_revocations,
    )
    if revoked_rks:
        blocked_ten_year_targets.update(revoked_rks)

    if bound_count > 0 or revoked_rks:
        atomic(
            staging / "person_registry.json",
            json.dumps(
                {
                    **(reg_doc if isinstance(reg_doc, dict) and reg_doc.get("schema") else {"schema": "cba-kb.person-registry.v1"}),
                    "persons": persons,
                },
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            + b"\n",
        )
        if team_staff_rows:
            atomic(staging / "team_staff_snapshots.jsonl", jsonl_bytes(team_staff_rows))
        if coach_facets:
            atomic(staging / "coach_role_facets.jsonl", jsonl_bytes(coach_facets))
    return bound_count, revoked_rks
