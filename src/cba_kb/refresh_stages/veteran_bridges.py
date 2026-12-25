"""Stage 4 (REQ-270 E1) ten-year veteran dual-channel bridges & coach seat backfill."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..phase2_guardrails import resolve_grassroots_bridges, resolve_ten_year_master_row_bridges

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


def _run_unambiguous_coach_seat_backfill(
    *,
    master_rows: Sequence[Mapping[str, Any]],
    persons: List[Dict[str, Any]],
    staff_snapshots: List[Dict[str, Any]],
    coach_facets: List[Dict[str, Any]],
    coach_eligible_uids: Set[str],
    bridged_names_by_uid: Mapping[str, Set[str]],
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
) -> int:
    """Backfill coach seat person_uid in-place when name maps unambiguously to a single PERS-* UID."""
    if not coach_eligible_uids:
        return 0
    persons_by_uid: Dict[str, Dict[str, Any]] = {
        str(p["person_uid"]).strip(): p
        for p in persons
        if isinstance(p, dict) and p.get("person_uid")
    }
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
            rnm = str(
                rec.get("person_name") or rec.get("name") or rec.get("coach_name") or rec.get("canonical_name") or ""
            ).strip()
            ruid = str(rec.get("person_uid") or "").strip()
            if rnm and ruid and rnm in name_to_uid and ruid != name_to_uid[rnm]:
                ambiguous_names.add(rnm)
    for nm in ambiguous_names:
        name_to_uid.pop(nm, None)

    # Detect cross-team same-season unbound seat collisions for the same name.
    unbound_orgs_by_name_season: Dict[tuple[str, str], Set[str]] = {}
    for collection in (staff_snapshots, coach_facets):
        for rec in collection:
            if not isinstance(rec, Mapping):
                continue
            cur_uid = str(rec.get("person_uid") or "").strip()
            if cur_uid.startswith("PERS-"):
                continue
            cname = str(
                rec.get("person_name") or rec.get("name") or rec.get("coach_name") or rec.get("canonical_name") or ""
            ).strip()
            s_org = str(rec.get("organization_id") or "").strip()
            s_season = str(rec.get("season") or "").strip()
            if cname and s_org and s_season:
                unbound_orgs_by_name_season.setdefault((cname, s_season), set()).add(s_org)

    _COACH_ROLE_CODES = frozenset({
        "COACH", "HEAD_COACH", "ASSISTANT_COACH", "ASSOCIATE_HEAD_COACH",
        "ACTING_HEAD_COACH", "INTERIM_HEAD_COACH", "YOUTH_COACH",
        "YOUTH_HEAD_COACH", "SKILLS_COACH", "STRENGTH_COACH",
        "CONDITIONING_COACH", "VIDEO_COACH", "PLAYER_DEVELOPMENT_COACH",
        "STAFF", "TEAM_STAFF", "TECHNICAL_ADVISOR",
    })
    _ZH_COACH_ROLES = frozenset({
        "主教练", "教练", "助理教练", "助教", "主帅", "执行主教练",
        "代理主教练", "青年队主教练", "青年队教练", "体能教练", "技术顾问",
    })

    def _is_valid_coach_role(raw_role: Any) -> bool:
        r = str(raw_role or "").strip().upper()
        if not r or "PLAYER" in r:
            return False
        return r in _COACH_ROLE_CODES or r in _ZH_COACH_ROLES

    # Collect explicit coach-tenure evidence (org, season) per UID for disambiguating collisions.
    coach_evidence_orgs: Dict[tuple[str, str], Set[str]] = {}
    for uid in coach_eligible_uids:
        person = persons_by_uid.get(uid)
        if not isinstance(person, Mapping):
            continue
        for t in person.get("role_tenures") or ():
            if not isinstance(t, Mapping):
                continue
            t_org = str(t.get("organization_id") or "").strip()
            t_season = str(t.get("season") or "").strip()
            if t_org and t_season and _is_valid_coach_role(t.get("role")):
                coach_evidence_orgs.setdefault((uid, t_season), set()).add(t_org)

    updated = 0
    if name_to_uid:
        for collection in (staff_snapshots, coach_facets):
            for rec in collection:
                if not isinstance(rec, dict):
                    continue
                cur_uid = str(rec.get("person_uid") or "").strip()
                if cur_uid.startswith("PERS-"):
                    continue
                cname = str(
                    rec.get("person_name") or rec.get("name") or rec.get("coach_name") or rec.get("canonical_name") or ""
                ).strip()
                matched_uid = name_to_uid.get(cname)
                if not matched_uid:
                    continue
                s_org = str(rec.get("organization_id") or "").strip()
                s_season = str(rec.get("season") or "").strip()
                s_role = str(rec.get("role_code") or rec.get("role") or "").strip().upper()
                if not s_org or not s_season or not s_role:
                    continue
                if not _is_valid_coach_role(s_role):
                    continue
                ev_orgs_all = coach_evidence_orgs.get((matched_uid, s_season), set())
                if ev_orgs_all and s_org not in ev_orgs_all:
                    continue
                colliding_orgs = unbound_orgs_by_name_season.get((cname, s_season), set())
                if len(colliding_orgs) > 1:
                    ev_orgs = ev_orgs_all & colliding_orgs
                    if len(ev_orgs) != 1 or s_org not in ev_orgs:
                        continue
                rec["person_uid"] = matched_uid
                updated += 1
                person = persons_by_uid.get(matched_uid)
                if person is not None:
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
    if updated > 0 and organizations is not None:
        from .anchoring import _normalize_role_tenures

        for uid in coach_eligible_uids:
            p = persons_by_uid.get(uid)
            if p is not None:
                _normalize_role_tenures(p, organizations=organizations)
    return updated


_VALID_ACTIVE_MASTER_STATUSES = frozenset({"ACTIVE", "RETAINED", "JOINED", "REGISTERED", ""})
_INACTIVE_COACH_STATUSES = frozenset({"HISTORICAL", "INACTIVE", "DEPARTED", "REVOKED", "CANCELED", "CANCELLED"})
_COACH_TENURE_ROLES = frozenset({
    "COACH", "HEAD_COACH", "ASSISTANT_COACH", "ASSOCIATE_HEAD_COACH",
    "ACTING_HEAD_COACH", "INTERIM_HEAD_COACH", "YOUTH_COACH",
    "YOUTH_HEAD_COACH", "SKILLS_COACH", "STRENGTH_COACH",
    "CONDITIONING_COACH", "VIDEO_COACH", "PLAYER_DEVELOPMENT_COACH",
    "STAFF", "TEAM_STAFF", "TECHNICAL_ADVISOR",
    "主教练", "教练", "助理教练", "助教", "主帅", "执行主教练",
    "代理主教练", "青年队主教练", "青年队教练", "体能教练", "技术顾问",
})


def _sync_active_coach_current_club(
    persons: Sequence[Dict[str, Any]],
    *,
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
    target_season: str = "2026-2027",
    person_state_by_uid: Optional[Dict[str, Dict[str, Any]]] = None,
) -> bool:
    """REQ-273-1: Sync current_club/current_organization_id for active target_season coaches."""
    if not organizations:
        return False
    org_name_by_id = {
        str(o.get("organization_id") or "").strip(): str(
            o.get("short_name") or o.get("canonical_name") or ""
        ).strip()
        for o in organizations
        if isinstance(o, Mapping) and o.get("organization_id")
    }
    changed = False
    for p in persons or ():
        if not isinstance(p, dict):
            continue
        if str(p.get("current_club") or "").strip():
            continue
        uid = str(p.get("person_uid") or "").strip()
        for t in p.get("role_tenures") or ():
            if not isinstance(t, Mapping):
                continue
            t_role = str(t.get("role") or "").strip().upper()
            if not t_role or "PLAYER" in t_role or t_role not in _COACH_TENURE_ROLES:
                continue
            t_season = str(t.get("season") or "").strip()
            t_end = str(t.get("season_end") or "").strip()
            if t_season != target_season and t_end != target_season:
                continue
            t_status = str(t.get("status") or "ACTIVE").strip().upper()
            if t_status in _INACTIVE_COACH_STATUSES:
                continue
            s_org = str(t.get("organization_id") or "").strip()
            cname = org_name_by_id.get(s_org, "")
            if not s_org or not cname:
                continue
            p["current_organization_id"] = s_org
            p["primary_organization_id"] = s_org
            p["current_club"] = cname
            if person_state_by_uid is not None and uid in person_state_by_uid:
                person_state_by_uid[uid]["current_club"] = cname
            changed = True
            break
    return changed


def collect_master_active_uids(
    master_rows: Sequence[Mapping[str, Any]],
    *,
    oid: str,
    target_season: str,
    persons_by_uid: Mapping[str, Mapping[str, Any]],
    departed_uids: Set[str] | Sequence[str] = (),
) -> Set[str]:
    """REQ-273-1: Collect active UIDs from master_rows only when current snapshot & registry agree."""
    departed_set = set(departed_uids)
    out: Set[str] = set()
    for mr in master_rows or ():
        if not isinstance(mr, Mapping):
            continue
        if str(mr.get("organization_id") or "").strip() != oid:
            continue
        if str(mr.get("season") or "").strip() != target_season:
            continue
        if mr.get("is_current_active") is False or mr.get("current_snapshot_evidence") is False:
            continue
        uid = str(mr.get("person_uid") or "").strip()
        if not uid or uid in departed_set:
            continue
        mr_st = str(mr.get("status") or mr.get("status_code") or mr.get("registration_status") or "ACTIVE").strip().upper()
        if mr_st not in _VALID_ACTIVE_MASTER_STATUSES:
            continue
        reg_p = persons_by_uid.get(uid)
        if isinstance(reg_p, Mapping) and not str(reg_p.get("current_club") or "").strip():
            continue
        out.add(uid)
    return out


def backfill_coach_seats_after_anchoring(
    *,
    staging: Path,
    master_rows: Sequence[Mapping[str, Any]],
    persons: List[Dict[str, Any]],
    staff_snapshots: List[Dict[str, Any]],
    reg_doc: Any,
    coach_backfill_state: Optional[Mapping[str, Any]] = None,
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
    target_season: str = "2026-2027",
    person_state_by_uid: Optional[Dict[str, Dict[str, Any]]] = None,
) -> int:
    """REQ-272 E2: Run unambiguous coach seat backfill after Tier 2 _anchor_ten_year_registrations."""
    import json

    from ..common import atomic
    from ..identity_links import jsonl_bytes
    from ..mcp_tools import _parse_json_or_jsonl_bytes

    state = coach_backfill_state or {}
    coach_eligible_uids: Set[str] = set(state.get("coach_eligible_uids") or ())
    bridged_names_by_uid: Dict[str, Set[str]] = {
        str(k): set(v) for k, v in (state.get("bridged_names_by_uid") or {}).items()
    }
    # Always run secondary staff dedup & active-player coach guard even when no deferred coach backfill is pending

    team_staff_path = staging / "team_staff_snapshots.jsonl"
    team_staff_rows: List[Dict[str, Any]] = (
        [dict(r) for r in _parse_json_or_jsonl_bytes(team_staff_path.read_bytes()) if isinstance(r, Mapping)]
        if team_staff_path.is_file()
        else []
    )
    facets_jsonl_path = staging / "coach_role_facets.jsonl"
    facets_jsonl_rows: List[Dict[str, Any]] = (
        [dict(r) for r in _parse_json_or_jsonl_bytes(facets_jsonl_path.read_bytes()) if isinstance(r, Mapping)]
        if facets_jsonl_path.is_file()
        else []
    )
    facets_json_path = staging / "coach_role_facets.json"
    facets_json_doc: Any = None
    facets_json_rows: List[Dict[str, Any]] = []
    if facets_json_path.is_file():
        try:
            facets_json_doc = json.loads(facets_json_path.read_text(encoding="utf-8"))
            facets_json_rows = _collect_coach_facet_refs(facets_json_doc)
        except (OSError, ValueError):
            facets_json_doc = None
            facets_json_rows = []

    before_team_uids = [r.get("person_uid") for r in team_staff_rows]
    before_jsonl_uids = [r.get("person_uid") for r in facets_jsonl_rows]
    before_json_uids = [r.get("person_uid") for r in facets_json_rows]

    all_staff = [*staff_snapshots, *team_staff_rows]
    coach_facets: List[Dict[str, Any]] = [*facets_jsonl_rows, *facets_json_rows]
    updated = (
        _run_unambiguous_coach_seat_backfill(
            master_rows=master_rows,
            persons=persons,
            staff_snapshots=all_staff,
            coach_facets=coach_facets,
            coach_eligible_uids=coach_eligible_uids,
            bridged_names_by_uid=bridged_names_by_uid,
            organizations=organizations,
        )
        if coach_eligible_uids
        else 0
    )
    from .projections import deduplicate_coach_role_facets_and_guard_players

    facets_deduped = (
        deduplicate_coach_role_facets_and_guard_players(facets_json_doc, master_rows=master_rows)
        if isinstance(facets_json_doc, dict)
        else False
    )
    coach_club_synced = _sync_active_coach_current_club(
        persons,
        organizations=organizations,
        target_season=target_season,
        person_state_by_uid=person_state_by_uid,
    )
    if updated > 0 or coach_club_synced:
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
    if updated > 0:
        if team_staff_rows and [r.get("person_uid") for r in team_staff_rows] != before_team_uids:
            atomic(staging / "team_staff_snapshots.jsonl", jsonl_bytes(team_staff_rows))
        if facets_jsonl_rows and [r.get("person_uid") for r in facets_jsonl_rows] != before_jsonl_uids:
            atomic(facets_jsonl_path, jsonl_bytes(facets_jsonl_rows))
        if facets_json_doc is not None and (facets_deduped or [r.get("person_uid") for r in facets_json_rows] != before_json_uids):
            atomic(
                facets_json_path,
                json.dumps(facets_json_doc, ensure_ascii=False, indent=2).encode("utf-8") + b"\n",
            )
    elif facets_deduped and facets_json_doc is not None:
        atomic(
            facets_json_path,
            json.dumps(facets_json_doc, ensure_ascii=False, indent=2).encode("utf-8") + b"\n",
        )
    return updated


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
    defer_coach_backfill: bool = False,
    coach_backfill_state: Optional[Dict[str, Any]] = None,
    resolution_metrics_out: Optional[Dict[str, Any]] = None,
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
    grass_bridges = resolve_grassroots_bridges(resolver_decisions, unmerge_rows, verified_shas)
    grass_decisions = [d for rows_g in grass_bridges.values() for d in rows_g]
    if not active_by_rk and not revoked_rks:
        if resolution_metrics_out is not None:
            resolution_metrics_out.update(
                _summarize_identity_resolution_metrics(
                    minted_hist_uids=set(),
                    bridged_existing_count=0,
                    grassroots_decisions=grass_decisions,
                    active_ten_year_decisions=[],
                )
            )
        return 0, set()

    persons_by_uid: Dict[str, Dict[str, Any]] = {}
    for p in persons:
        if isinstance(p, dict) and p.get("person_uid"):
            persons_by_uid[str(p["person_uid"]).strip()] = p

    bound_count = 0
    minted_hist_uids: Set[str] = set()
    bridged_existing_count = 0
    active_applied_decisions: List[Mapping[str, Any]] = []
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
            mrow["player_uid"] = None
            mrow["identity_track"] = "UNDECIDED"
            mrow.pop("anchoring_tier", None)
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
        mrow["player_uid"] = target_uid
        mrow["identity_track"] = "VERIFIED_PERS"
        mrow["anchoring_tier"] = "SIGNED_RESOLVER_DECISION"
        bound_count += 1

        pname = str(mrow.get("player_name") or mrow.get("player") or dec.get("player_name") or dec.get("source_player_name") or "").strip()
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

        active_applied_decisions.append(dec)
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
            if target_uid.startswith("PERS-HIST-"):
                minted_hist_uids.add(target_uid)
        else:
            if not target_uid.startswith("PERS-HIST-"):
                bridged_existing_count += 1
            if pname:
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

    if coach_backfill_state is not None:
        coach_backfill_state["coach_eligible_uids"] = set(coach_eligible_uids)
        coach_backfill_state["bridged_names_by_uid"] = {
            k: set(v) for k, v in bridged_names_by_uid.items()
        }
    if not defer_coach_backfill:
        _run_unambiguous_coach_seat_backfill(
            master_rows=master_rows,
            persons=persons,
            staff_snapshots=staff_snapshots,
            coach_facets=coach_facets,
            coach_eligible_uids=coach_eligible_uids,
            bridged_names_by_uid=bridged_names_by_uid,
            organizations=organizations,
        )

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
                    if not str(p.get("current_club") or "").strip():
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
                if person_state_by_uid is not None:
                    if uid not in person_state_by_uid:
                        person_state_by_uid[uid] = {
                            "person_uid": uid,
                            "current_club": p.get("current_club"),
                            "primary_role": p.get("primary_role") or "PLAYER",
                        }
                    elif uid.startswith("PERS-HIST-") and str(p.get("current_club") or "").strip():
                        person_state_by_uid[uid]["current_club"] = p["current_club"]

    if resolution_metrics_out is not None:
        resolution_metrics_out.update(
            _summarize_identity_resolution_metrics(
                minted_hist_uids=minted_hist_uids,
                bridged_existing_count=bridged_existing_count,
                grassroots_decisions=grass_decisions,
                active_ten_year_decisions=active_applied_decisions,
            )
        )
    return bound_count, revoked_rks


def _summarize_identity_resolution_metrics(
    *,
    minted_hist_uids: Set[str],
    bridged_existing_count: int,
    grassroots_decisions: Sequence[Mapping[str, Any]],
    active_ten_year_decisions: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    all_decs: List[Mapping[str, Any]] = [*active_ten_year_decisions, *grassroots_decisions]
    by_signer_sec: Dict[Tuple[str, str], int] = {}
    signers: Set[str] = set()
    signed_ts_set: Set[str] = set()
    for d in all_decs:
        sb = str(d.get("signed_by") or "").strip()
        sa = str(d.get("signed_at") or "").strip()
        if sb:
            signers.add(sb)
        if sa:
            sec_key = sa[:19]
            signed_ts_set.add(sec_key)
            by_signer_sec[(sb, sec_key)] = by_signer_sec.get((sb, sec_key), 0) + 1
    same_second_batch_groups = sum(1 for c in by_signer_sec.values() if c > 1)
    same_second_batch_count = sum(c for c in by_signer_sec.values() if c > 1)
    per_row_signed_count = sum(c for c in by_signer_sec.values() if c == 1)
    return {
        "minted_historical_seed_count": len(minted_hist_uids),
        "bridged_existing_pers_count": int(bridged_existing_count),
        "grassroots_bridged_count": len(grassroots_decisions),
        "signing_audit_summary": {
            "total_active_decisions": len(all_decs),
            "same_second_batch_groups": same_second_batch_groups,
            "same_second_batch_count": same_second_batch_count,
            "per_row_signed_count": per_row_signed_count,
            "distinct_signers": sorted(signers),
            "distinct_signed_at_count": len(signed_ts_set),
        },
    }


def apply_output_dir_permissions(
    out: Path, staging: Path, shards_dir: Path, cards_dir: Path, public_site_root: Path
) -> None:
    """Apply B8 Caddy/private permissions on published output directory."""
    import os

    os.chmod(out, 0o751)
    for priv_dir in (staging, shards_dir, cards_dir):
        if priv_dir.is_dir():
            os.chmod(priv_dir, 0o700)
    if public_site_root.is_dir():
        os.chmod(public_site_root, 0o755)
        for p in public_site_root.rglob("*"):
            if p.is_dir():
                os.chmod(p, 0o755)
            elif p.is_file():
                os.chmod(p, 0o644)


def refresh_historical_person_last_registered(
    persons: Sequence[Dict[str, Any]],
    *,
    master_rows: Sequence[Mapping[str, Any]] = (),
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
) -> bool:
    """Recompute last_registered_season and last_registered_club for PERS-HIST-* from full tenures and master_rows."""
    org_name_by_id: Dict[str, str] = {
        str(o.get("organization_id") or "").strip(): str(
            o.get("short_name") or o.get("canonical_name") or ""
        ).strip()
        for o in (organizations or ())
        if isinstance(o, Mapping) and o.get("organization_id")
    }
    rows_by_uid: Dict[str, List[Mapping[str, Any]]] = {}
    for mr in master_rows or ():
        if not isinstance(mr, Mapping) or mr.get("identity_track") == "UNDECIDED":
            continue
        uid = str(mr.get("person_uid") or mr.get("player_uid") or "").strip()
        if uid.startswith("PERS-HIST-"):
            rows_by_uid.setdefault(uid, []).append(mr)

    changed = False
    for p in persons or ():
        if not isinstance(p, dict):
            continue
        uid = str(p.get("person_uid") or "").strip()
        if not uid.startswith("PERS-HIST-"):
            continue
        latest_s, latest_c = "", ""
        for t in p.get("role_tenures") or ():
            if isinstance(t, Mapping) and str(t.get("role") or "PLAYER").strip().upper() == "PLAYER":
                ts = str(t.get("season_end") or t.get("season_start") or t.get("season") or "").strip()
                oid = str(t.get("organization_id") or "").strip()
                tc = str(org_name_by_id.get(oid) or t.get("organization_name") or t.get("club") or "").strip()
                if ts and tc and ts >= latest_s:
                    latest_s, latest_c = ts, tc
        for mr in rows_by_uid.get(uid, ()):
            ts = str(mr.get("season") or "").strip()
            oid = str(mr.get("organization_id") or "").strip()
            tc = str(org_name_by_id.get(oid) or mr.get("club_official") or mr.get("organization_name") or "").strip()
            if ts and tc and ts >= latest_s:
                latest_s, latest_c = ts, tc
        if latest_s and latest_c:
            if p.get("last_registered_season") != latest_s or p.get("last_registered_club") != latest_c:
                p["last_registered_season"] = latest_s
                p["last_registered_club"] = latest_c
                changed = True
    return changed


def _collect_coach_facet_refs(doc: Any) -> List[Dict[str, Any]]:
    """Collect mutable facet dict references from supported coach_role_facets.json structures."""
    refs: List[Dict[str, Any]] = []
    if isinstance(doc, list):
        for item in doc:
            if isinstance(item, dict):
                refs.append(item)
        return refs
    if isinstance(doc, dict):
        for key in ("facets", "coach_role_facets", "rows", "records", "items"):
            val = doc.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, dict):
                        refs.append(item)
        clubs = doc.get("clubs")
        if isinstance(clubs, dict):
            for club_val in clubs.values():
                if isinstance(club_val, dict) and isinstance(club_val.get("staff"), list):
                    for item in club_val["staff"]:
                        if isinstance(item, dict):
                            refs.append(item)
    return refs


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
    defer_coach_backfill: bool = False,
    coach_backfill_state: Optional[Dict[str, Any]] = None,
    resolution_metrics_out: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Set[str]]:
    """Load resolver_decisions + coach_role_facets from staging/inputs and apply E1 bridges."""
    import json

    from ..common import atomic
    from ..identity_links import jsonl_bytes
    from ..mcp_tools import _parse_json_or_jsonl_bytes

    def _decision_identity_sig(row: Mapping[str, Any]) -> Tuple[str, str, Tuple[str, ...]]:
        dst_s = str(row.get("target_uid") or row.get("target_person_uid") or "").strip()
        src_s = str(row.get("source_uid") or "").strip()
        mrks = row.get("member_record_keys")
        if isinstance(mrks, (list, tuple)) and not row.get("record_key"):
            rks = tuple(sorted(str(x).strip() for x in mrks if isinstance(x, str) and str(x).strip()))
        else:
            rk_one = str(row.get("record_key") or row.get("source_row_key") or "").strip()
            rks = (rk_one,) if rk_one else ()
        return (dst_s, src_s, rks)

    def _ingest_decision_row(row: Mapping[str, Any], acc: List[Dict[str, Any]], seen: Dict[str, Tuple[str, str, Tuple[str, ...]]]) -> None:
        did = str(row.get("decision_id") or row.get("candidate_id") or "").strip()
        if not did:
            acc.append(dict(row))
            return
        sig = _decision_identity_sig(row)
        if did not in seen:
            seen[did] = sig
            acc.append(dict(row))
        elif seen[did] != sig:
            raise ValueError(f"CONFLICTING_RESOLVER_DECISION_ID:{did}")

    decisions: List[Dict[str, Any]] = []
    seen_dids: Dict[str, Tuple[str, str, Tuple[str, ...]]] = {}
    for item in [*history, source]:
        files = getattr(item, "files", None)
        if isinstance(files, Mapping):
            for k in ("resolver_decisions.jsonl", "resolver_decisions.json"):
                if k in files:
                    for row in _parse_json_or_jsonl_bytes(files[k]):
                        if isinstance(row, Mapping):
                            _ingest_decision_row(row, decisions, seen_dids)
    for k in ("resolver_decisions.jsonl", "resolver_decisions.json"):
        p = staging / k
        if p.is_file():
            for row in _parse_json_or_jsonl_bytes(p.read_bytes()):
                if isinstance(row, Mapping):
                    _ingest_decision_row(row, decisions, seen_dids)

    team_staff_path = staging / "team_staff_snapshots.jsonl"
    team_staff_rows: List[Dict[str, Any]] = (
        [dict(r) for r in _parse_json_or_jsonl_bytes(team_staff_path.read_bytes()) if isinstance(r, Mapping)]
        if team_staff_path.is_file()
        else []
    )
    facets_jsonl_path = staging / "coach_role_facets.jsonl"
    facets_jsonl_rows: List[Dict[str, Any]] = (
        [dict(r) for r in _parse_json_or_jsonl_bytes(facets_jsonl_path.read_bytes()) if isinstance(r, Mapping)]
        if facets_jsonl_path.is_file()
        else []
    )
    facets_json_path = staging / "coach_role_facets.json"
    facets_json_doc: Any = None
    facets_json_rows: List[Dict[str, Any]] = []
    if facets_json_path.is_file():
        try:
            facets_json_doc = json.loads(facets_json_path.read_text(encoding="utf-8"))
            facets_json_rows = _collect_coach_facet_refs(facets_json_doc)
        except (OSError, ValueError):
            facets_json_doc = None
            facets_json_rows = []
    before_jsonl_uids = [r.get("person_uid") for r in facets_jsonl_rows]
    before_json_uids = [r.get("person_uid") for r in facets_json_rows]
    coach_facets: List[Dict[str, Any]] = [*facets_jsonl_rows, *facets_json_rows]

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
        defer_coach_backfill=defer_coach_backfill,
        coach_backfill_state=coach_backfill_state,
        resolution_metrics_out=resolution_metrics_out,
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
        if facets_jsonl_rows and [r.get("person_uid") for r in facets_jsonl_rows] != before_jsonl_uids:
            atomic(facets_jsonl_path, jsonl_bytes(facets_jsonl_rows))
        if facets_json_doc is not None and [r.get("person_uid") for r in facets_json_rows] != before_json_uids:
            atomic(
                facets_json_path,
                json.dumps(facets_json_doc, ensure_ascii=False, indent=2).encode("utf-8") + b"\n",
            )
    return bound_count, revoked_rks
