"""REQ-273 (v2.7.3) helper module for roster fidelity, aliases, tri-origin formatting, and batch modes.

Kept separate from entity_and_roster.py to preserve the <= 1,200-line ceiling under mcp_domains/.
"""
from __future__ import annotations

import copy
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .tier_guardrails import _sanitize_value_for_tier, record_visible_to_tier

_INACTIVE_ROSTER_STATUSES: frozenset[str] = frozenset({
    "CANCELLED",
    "CANCELED",
    "DELETED",
    "REVOKED",
    "UNREGISTERED",
    "WAIVED",
    "TRANSFERRED",
    "INACTIVE",
    "DEPARTED",
    "SUPERSEDED",
    "取消注册",
    "撤销注册",
})

_ABSENT_SENTINELS: frozenset[str] = frozenset({
    "",
    "none",
    "null",
    "unknown",
    "n/a",
    "na",
    "observed_absent",
    "observed_empty",
    "未知",
    "暂无",
    "—",
    "-",
})

MAX_BATCH_DOSSIER_NAMES = 30


def _clean_geo_value(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.casefold() in _ABSENT_SENTINELS:
        return None
    return s


def build_club_alias_metadata(
    club_registry: Any,
    org_id: Optional[str],
    org_record: Optional[Mapping[str, Any]] = None,
    *,
    current_year: int = 2026,
) -> Dict[str, Any]:
    """Return machine-readable canonical_name, short_name, current_sponsor_names, and known_aliases."""
    spec = club_registry.get_spec(org_id) if (club_registry is not None and org_id) else None
    org_map = org_record if isinstance(org_record, Mapping) else {}

    canonical_name = str(
        (spec.canonical_name if spec is not None else None)
        or org_map.get("canonical_name")
        or org_id
        or ""
    ).strip()
    short_name = str(
        (spec.short_name if spec is not None else None)
        or org_map.get("short_name")
        or canonical_name
    ).strip()

    current_sponsors: List[str] = []
    known_aliases: List[str] = []

    def _add_unique(target: List[str], value: Any) -> None:
        s = str(value or "").strip()
        if s and s not in target:
            target.append(s)

    if spec is not None:
        _add_unique(known_aliases, spec.canonical_name)
        _add_unique(known_aliases, spec.short_name)
        for nm in spec.short_names:
            _add_unique(known_aliases, nm)
        for nm in spec.legal_names:
            _add_unique(known_aliases, nm)
        for sp_name, start_y, end_y in spec.sponsors:
            _add_unique(known_aliases, sp_name)
            if end_y is None or end_y >= current_year:
                _add_unique(current_sponsors, sp_name)
        for nm in spec.predecessors:
            _add_unique(known_aliases, nm)

    for field in ("canonical_name", "short_name"):
        _add_unique(known_aliases, org_map.get(field))
    for nm in org_map.get("aliases") or ():
        _add_unique(known_aliases, nm)
    for nm in org_map.get("current_sponsor_names") or ():
        _add_unique(current_sponsors, nm)
        _add_unique(known_aliases, nm)

    if not current_sponsors and canonical_name:
        current_sponsors.append(canonical_name)

    return {
        "organization_id": org_id,
        "canonical_name": canonical_name,
        "short_name": short_name,
        "current_sponsor_names": current_sponsors,
        "known_aliases": known_aliases,
    }


def build_available_clubs_catalog(
    club_registry: Any,
    organizations: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Build machine-readable available_clubs list with sponsor/alias arrays for kb_status & roster errors."""
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for org in organizations or ():
        if not isinstance(org, Mapping):
            continue
        oid = str(org.get("organization_id") or "").strip()
        if not oid or oid in seen:
            continue
        seen.add(oid)
        meta = build_club_alias_metadata(club_registry, oid, org)
        meta["status"] = str(org.get("status") or "ACTIVE").strip().upper()
        out.append(meta)
    return out


def build_freshness_envelope(dataset: Any) -> Tuple[str, str, Dict[str, Any], Optional[str]]:
    """Return (observed_until, generation_id, freshness, freshness_warning_zh)."""
    op = getattr(dataset, "operational_checkpoint", None)
    op_map = op if isinstance(op, Mapping) else {}
    ppv = getattr(dataset, "published_projection_view", None)
    ppv_map = ppv if isinstance(ppv, Mapping) else {}

    observed_until = str(
        getattr(dataset, "observed_until", "") or op_map.get("observed_until") or ""
    ).strip()
    generation_id = str(
        getattr(dataset, "generation_id", "")
        or op_map.get("generation_id")
        or op_map.get("release_id")
        or getattr(dataset, "release_id", "")
        or ""
    ).strip()

    raw_freshness = ppv_map.get("freshness") or op_map.get("freshness")
    if isinstance(raw_freshness, Mapping):
        freshness = copy.deepcopy(dict(raw_freshness))
    else:
        freshness = {
            "as_of": observed_until,
            "source_health": "OK",
            "is_stale": False,
            "notice_zh": f"数据观察截止至 {observed_until or '未知'}",
        }

    is_stale = bool(freshness.get("is_stale") or freshness.get("stale"))
    source_health = str(freshness.get("source_health") or "OK").strip().upper()
    unhealthy = bool(source_health) and source_health not in ("OK", "HEALTHY")

    warning_zh: Optional[str] = None
    if is_stale or unhealthy:
        base_notice = str(freshness.get("notice_zh") or "").strip()
        detail = f"（source_health={source_health or 'UNKNOWN'}，observed_until={observed_until or '未知'}）"
        warning_zh = (
            f"数据新鲜度告警：{base_notice}{detail}"
            if base_notice
            else f"数据新鲜度告警：当前快照存在过期或上游异常{detail}"
        )

    return observed_until, generation_id, freshness, warning_zh


def is_inactive_foreign_row(row: Mapping[str, Any]) -> bool:
    """Return True if a foreign registration row is cancelled, revoked, or superseded."""
    if row.get("is_current_active") is False or row.get("superseded") is True:
        return True
    if str(row.get("superseded_by") or "").strip():
        return True
    for key in (
        "status_code",
        "status",
        "registration_status",
        "registration_status_raw",
        "display_status",
        "footnote_status",
        "footnote",
    ):
        val = str(row.get(key) or "").strip().upper()
        if not val:
            continue
        if val in _INACTIVE_ROSTER_STATUSES or any(tok in val for tok in ("CANCELLED", "CANCELED", "取消注册", "撤销注册")):
            return True
    return False


def annotate_foreign_identity_tracks(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Ensure every active foreign roster row carries explicit identity_track ('CONFIRMED' | 'UNDECIDED')."""
    out: List[Dict[str, Any]] = []
    for row in rows:
        item = copy.deepcopy(dict(row))
        uid = str(item.get("person_uid") or item.get("player_uid") or "").strip()
        existing_track = str(item.get("identity_track") or "").strip().upper()
        if uid.upper().startswith("PERS-") and existing_track != "UNDECIDED":
            item["identity_track"] = "CONFIRMED"
        else:
            item["identity_track"] = "UNDECIDED"
        out.append(item)
    return out


def _parse_iso_epoch(raw: Any) -> Tuple[int, float]:
    """Parse an ISO-8601 date/datetime string into (has_value, utc_epoch_seconds)."""
    from datetime import datetime, timezone

    text = str(raw or "").strip()
    if not text:
        return (0, float("-inf"))
    norm = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return (1, dt.timestamp())
    except ValueError:
        if len(text) >= 10:
            try:
                dt = datetime.fromisoformat(text[:10]).replace(tzinfo=timezone.utc)
                return (1, dt.timestamp())
            except ValueError:
                pass
        return (0, float("-inf"))


def _foreign_row_timestamp(row: Mapping[str, Any]) -> Tuple[int, float]:
    for key in (
        "published_at",
        "updated_at",
        "effective_at",
        "effective_date",
        "known_time",
        "as_of_date",
        "record_date",
        "registration_date",
    ):
        has_v, ts = _parse_iso_epoch(row.get(key))
        if has_v:
            return (1, ts)
    return (0, float("-inf"))


def _all_norm_foreign_names(row: Mapping[str, Any]) -> List[str]:
    vals: List[str] = []
    for key in ("player_zh", "canonical_name", "player_name", "player", "player_en"):
        raw = str(row.get(key) or "")
        norm = " ".join(raw.strip().casefold().split())
        if norm and norm not in vals:
            vals.append(norm)
    return vals


def resolve_active_foreign_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    default_org_id: Optional[str] = None,
    default_season: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Resolve foreign registration timeline per (org_id, season, identity) including same-day revocations.

    Confirmed UIDs are grouped strictly by UID (never merged or cancelled by a different UID with the
    same name). UID-less rows attach to a UID group only when that normalized name maps to a single
    unambiguous UID in the same (org_id, season).
    """
    parsed_rows: List[Tuple[int, str, str, str, List[str], Dict[str, Any]]] = []
    uids_by_org_season_name: Dict[Tuple[str, str, str], Set[str]] = {}
    for idx, raw in enumerate(rows or ()):
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        oid = str(item.get("organization_id") or default_org_id or item.get("club") or "").strip()
        sea = str(item.get("season") or default_season or "").strip()
        uid = str(item.get("person_uid") or item.get("player_uid") or "").strip()
        names = _all_norm_foreign_names(item)
        if uid:
            for nm in names:
                uids_by_org_season_name.setdefault((oid, sea, nm), set()).add(uid)
        parsed_rows.append((idx, oid, sea, uid, names, item))

    groups: Dict[Tuple[str, str, Tuple[str, str]], List[Tuple[Tuple[int, float], int, int, Dict[str, Any]]]] = {}
    group_order: List[Tuple[str, str, Tuple[str, str]]] = []
    for idx, oid, sea, uid, names, item in parsed_rows:
        if uid:
            ikey: Tuple[str, str] = ("UID", uid)
        else:
            matched_uids: Set[str] = set()
            for nm in names:
                matched_uids.update(uids_by_org_season_name.get((oid, sea, nm), set()))
            if len(matched_uids) == 1:
                ikey = ("UID", next(iter(matched_uids)))
            elif names:
                ikey = ("NAME", names[0])
            else:
                ikey = ("ROW", str(item.get("record_key") or idx))
        gkey = (oid, sea, ikey)
        if gkey not in groups:
            groups[gkey] = []
            group_order.append(gkey)
        inact_rank = 1 if is_inactive_foreign_row(item) else 0
        groups[gkey].append((_foreign_row_timestamp(item), inact_rank, idx, item))

    survivors: List[Dict[str, Any]] = []
    for gkey in group_order:
        members = groups[gkey]
        # Order by (has_ts, utc_epoch, inactive_wins_same_ts_tie, source_order)
        members.sort(key=lambda t: (t[0][0], t[0][1], t[1], t[2]))
        winner = members[-1][3]
        if is_inactive_foreign_row(winner):
            continue
        # N04: preserve confirmed group UID only when that UID's latest anchored state was NOT waived/inactive
        if gkey[2][0] == "UID" and not str(winner.get("person_uid") or winner.get("player_uid") or "").strip():
            uid_members = [
                m for m in members
                if str(m[3].get("person_uid") or m[3].get("player_uid") or "").strip() == gkey[2][1]
            ]
            if uid_members and not is_inactive_foreign_row(uid_members[-1][3]):
                winner = dict(winner)
                winner["person_uid"] = gkey[2][1]
                if gkey[2][1].upper().startswith("PERS-") and any(
                    str(m[3].get("identity_track") or "").strip().upper() != "UNDECIDED"
                    for m in uid_members
                ):
                    winner["identity_track"] = "CONFIRMED"
        survivors.append(winner)

    return annotate_foreign_identity_tracks(survivors)


def compute_contract_distribution(
    active_domestic: Sequence[Mapping[str, Any]],
    active_foreign: Sequence[Mapping[str, Any]],
    ledger_entries: Optional[Sequence[Mapping[str, Any]]] = None,
    *,
    legacy_v264_foreign_ledger: bool = False,
) -> Dict[str, int]:
    """Aggregate contract_distribution from deduplicated active_domestic + resolved active_foreign."""
    dist: Dict[str, int] = {}
    for row in active_domestic or ():
        if not isinstance(row, Mapping):
            continue
        reg_type = str(row.get("registration_type") or "").strip().upper()
        if reg_type == "STAFF":
            continue
        nested_c = row.get("contract") if isinstance(row.get("contract"), Mapping) else {}
        raw_cat = str(
            row.get("contract_category")
            or row.get("contract_type")
            or nested_c.get("contract_category")
            or ""
        ).strip()
        cat = raw_cat or "UNKNOWN"
        dist[cat] = dist.get(cat, 0) + 1

    valid_active_foreign = [
        row
        for row in (active_foreign or ())
        if isinstance(row, Mapping)
        and str(row.get("registration_type") or "").strip().upper() != "STAFF"
        and not is_inactive_foreign_row(row)
    ]

    foreign_cnt = len(valid_active_foreign)
    if legacy_v264_foreign_ledger and ledger_entries and valid_active_foreign:
        active_foreign_uids = {
            str(r.get("person_uid") or r.get("player_uid") or "").strip()
            for r in valid_active_foreign
            if str(r.get("person_uid") or r.get("player_uid") or "").strip()
        }
        active_foreign_names = {
            nm for r in valid_active_foreign for nm in _all_norm_foreign_names(r)
        }
        ledger_foreign_cnt = 0
        ledger_has_unknown = False
        ledger_has_cancelled_foreign = False
        for entry in ledger_entries:
            if not isinstance(entry, Mapping):
                continue
            rt = str(entry.get("registration_type") or "").strip().upper()
            if rt == "STAFF":
                continue
            if rt == "FOREIGN":
                if is_inactive_foreign_row(entry):
                    ledger_has_cancelled_foreign = True
                    continue
                e_uid = str(entry.get("person_uid") or entry.get("player_uid") or "").strip()
                if e_uid:
                    if e_uid in active_foreign_uids:
                        ledger_foreign_cnt += 1
                elif any(nm in active_foreign_names for nm in _all_norm_foreign_names(entry)):
                    ledger_foreign_cnt += 1
            else:
                lcat = str(entry.get("contract_category") or entry.get("contract_type") or "").strip().upper()
                if lcat in ("", "UNKNOWN", "N/A", "NONE", "NULL"):
                    ledger_has_unknown = True
        if ledger_foreign_cnt > 0 and not ledger_has_unknown and not ledger_has_cancelled_foreign:
            foreign_cnt = min(ledger_foreign_cnt, len(valid_active_foreign))

    if foreign_cnt > 0:
        dist["外援"] = dist.get("外援", 0) + foreign_cnt
    return dist


def _claim_visible(claim: Mapping[str, Any], *, tier: str, cutoff: Any = None) -> bool:
    from ..mcp_auth import tier_allows_internal
    from .tier_guardrails import record_visible_to_tier

    if not record_visible_to_tier(claim, tier):
        return False
    is_public = not tier_allows_internal(tier)
    if is_public:
        vis = str(claim.get("visibility") or "").strip().lower()
        if vis and vis not in ("public", "public_safe"):
            return False
        ctier = str(claim.get("tier") or claim.get("access_tier") or "").strip().lower()
        if ctier and ctier not in ("public", "public_safe"):
            return False
        stage = str(claim.get("usage_rights_stage") or "").strip().upper()
        if stage == "INTERNAL_MODEL_ALLOWED":
            return False
    if cutoff is not None:
        if not cutoff.includes(claim.get("known_time")):
            return False
    return True


def _canonical_origin_field(raw_field: Any) -> str:
    fld = str(raw_field or "").strip().lower()
    if fld in ("native_place", "籍贯", "ancestral_home"):
        return "native_place"
    if fld in ("birth_place", "出生地", "birthplace"):
        return "birth_place"
    if fld in ("supplying_unit", "输送单位", "feeder_unit"):
        return "supplying_unit"
    return fld


def format_person_origins(
    person: Mapping[str, Any],
    bio: Mapping[str, Any],
    *,
    tier: str = "public",
    cutoff: Any = None,
) -> Dict[str, Any]:
    """Strictly project tri-origin geographic fields with tier & cutoff filtering (never conflating birth_place into native_place)."""
    p_map = person if isinstance(person, Mapping) else {}
    b_map = bio if isinstance(bio, Mapping) else {}

    raw_claims: List[Dict[str, Any]] = []
    seen_claims: Set[Tuple[str, str, str, str]] = set()
    visible_vals_by_field: Dict[str, List[str]] = {"native_place": [], "birth_place": [], "supplying_unit": []}
    blocked_vals_by_field: Dict[str, Set[str]] = {"native_place": set(), "birth_place": set(), "supplying_unit": set()}
    claim_tracked_fields: Set[str] = set()
    for _container in (b_map, p_map):
        _gov = _container.get("_origin_claim_fields")
        if isinstance(_gov, (list, tuple, set, frozenset)):
            for _gf in _gov:
                _cgf = _canonical_origin_field(_gf)
                if _cgf in visible_vals_by_field:
                    claim_tracked_fields.add(_cgf)

    for src_claims in (b_map.get("origin_claims"), p_map.get("origin_claims")):
        if isinstance(src_claims, Sequence) and not isinstance(src_claims, (str, bytes)):
            for cl in src_claims:
                if not isinstance(cl, Mapping):
                    continue
                fld_raw = str(cl.get("field") or cl.get("attribute") or cl.get("kind") or "").strip().lower()
                cfld = _canonical_origin_field(fld_raw)
                val = _clean_geo_value(cl.get("value") or cl.get("place") or cl.get("unit"))
                if cfld in visible_vals_by_field:
                    claim_tracked_fields.add(cfld)
                if not _claim_visible(cl, tier=tier, cutoff=cutoff):
                    if val and cfld in blocked_vals_by_field:
                        blocked_vals_by_field[cfld].add(val)
                    continue
                if not val:
                    continue
                if cfld in visible_vals_by_field and val not in visible_vals_by_field[cfld]:
                    visible_vals_by_field[cfld].append(val)
                src_label = str(cl.get("source") or cl.get("source_label") or cl.get("source_title") or "").strip()
                spage = str(cl.get("source_page") if cl.get("source_page") is not None else "").strip()
                key = (fld_raw, val, src_label, spage)
                if key in seen_claims:
                    continue
                seen_claims.add(key)
                entry: Dict[str, Any] = {
                    "field": fld_raw or "unknown",
                    "value": val,
                    "source": src_label or None,
                    "source_page": cl.get("source_page"),
                }
                if cl.get("source_url"):
                    entry["source_url"] = cl.get("source_url")
                if cl.get("quote_span"):
                    entry["quote_span"] = cl.get("quote_span")
                raw_claims.append(entry)

    def _resolve_scalar(cfld: str) -> Optional[str]:
        # Prefer visible claim values when present; suppress scalars backed by blocked/future claims
        # or lacking provable known_time under historical cutoff.
        if visible_vals_by_field[cfld]:
            # Check if a container scalar matches one of the visible claims
            for container in (b_map, p_map):
                cand = _clean_geo_value(container.get(cfld))
                if cand and cand in visible_vals_by_field[cfld]:
                    return cand
            return visible_vals_by_field[cfld][0]
        if cfld in claim_tracked_fields:
            return None
        for container in (b_map, p_map):
            cand = _clean_geo_value(container.get(cfld))
            if not cand:
                continue
            if cand in blocked_vals_by_field[cfld]:
                continue
            if not _claim_visible(container, tier=tier, cutoff=cutoff):
                continue
            return cand
        return None

    return {
        "native_place": _resolve_scalar("native_place"),
        "birth_place": _resolve_scalar("birth_place"),
        "supplying_unit": _resolve_scalar("supplying_unit"),
        "origin_claims": raw_claims,
    }

def resolve_person_primary_club_and_names(
    dataset: Any,
    person: Mapping[str, Any],
    bio: Mapping[str, Any],
) -> Tuple[Optional[str], Optional[str], List[str]]:
    """Backfill primary_club (current active club first, else longest tenure) and bilingual english_name/aliases."""
    uid = str(person.get("person_uid") or "").strip()
    primary_club = _clean_geo_value(person.get("primary_club")) or _clean_geo_value(person.get("current_club"))

    if not primary_club and uid:
        # 1. Prefer current active registration
        for row in (*getattr(dataset, "master_rows", ()), *getattr(dataset, "foreign_rows", ())):
            if not isinstance(row, Mapping):
                continue
            if str(row.get("person_uid") or row.get("player_uid") or "").strip() != uid:
                continue
            if row.get("is_current_active") is False:
                continue
            oid = str(row.get("organization_id") or "").strip()
            org = getattr(dataset, "by_org_id", {}).get(oid) if oid else None
            cname = (
                (org.get("canonical_name") or org.get("short_name")) if isinstance(org, Mapping) else None
            ) or row.get("club_official") or row.get("club")
            if cname:
                primary_club = str(cname).strip()
                break

    if not primary_club:
        # 2. Longest tenure club from role_tenures
        counts: Dict[str, int] = {}
        for t in person.get("role_tenures") or ():
            if not isinstance(t, Mapping):
                continue
            oid = str(t.get("organization_id") or "").strip()
            org = getattr(dataset, "by_org_id", {}).get(oid) if oid else None
            cname = str(
                ((org.get("canonical_name") or org.get("short_name")) if isinstance(org, Mapping) else None)
                or t.get("organization_name")
                or t.get("club")
                or ""
            ).strip()
            if cname:
                counts[cname] = counts.get(cname, 0) + 1
        if counts:
            primary_club = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]

    english_name = _clean_geo_value(person.get("english_name")) or _clean_geo_value(bio.get("english_name"))
    if not english_name and uid:
        for row in (*getattr(dataset, "foreign_rows", ()), *getattr(dataset, "master_rows", ())):
            if not isinstance(row, Mapping):
                continue
            if str(row.get("person_uid") or row.get("player_uid") or "").strip() == uid:
                en = _clean_geo_value(row.get("player_en") or row.get("player_name_en"))
                if en:
                    english_name = en
                    break

    aliases: List[str] = []
    for candidate in (
        *(person.get("aliases") or ()),
        *(bio.get("aliases") or ()),
        english_name,
    ):
        s = str(candidate or "").strip()
        if s and s not in aliases:
            aliases.append(s)

    return primary_club, english_name, aliases


def attach_player_origins_to_roster(
    dataset: Any,
    rows: List[Dict[str, Any]],
    *,
    tier: str,
) -> List[Dict[str, Any]]:
    """Inline tri-origin geographic fields onto each player row when include_player_origins=True."""
    from ..kc_visibility import project_public_bio
    from ..mcp_auth import tier_allows_internal

    out: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        uid = str(item.get("person_uid") or item.get("player_uid") or "").strip()
        person = getattr(dataset, "_person_by_uid", {}).get(uid, {}) if uid else {}
        bio = getattr(dataset, "bio_profiles", {}).get(uid, {}) if uid else {}
        if bio and not tier_allows_internal(tier):
            bio = project_public_bio(bio)
        origins = format_person_origins(person, bio, tier=tier, cutoff=getattr(dataset, '_cutoff', None))
        item.update(origins)
        out.append(item)
    return out


def build_all_clubs_compact_roster(
    dataset: Any,
    *,
    season: str,
    include_player_origins: bool,
    auth_context: Any,
) -> Dict[str, Any]:
    """Return compact rosters for all 20 active clubs in a single get_club_roster(club='ALL') call."""
    tier = auth_context.effective_tier
    observed_until, generation_id, freshness, warning_zh = build_freshness_envelope(dataset)
    active_orgs = [
        org
        for org in (getattr(dataset, "organizations", ()) or ())
        if isinstance(org, Mapping)
        and str(org.get("status") or "ACTIVE").strip().upper() != "HISTORICAL_DISSOLVED"
        and str(org.get("organization_id") or "").strip()
    ]
    clubs_out: List[Dict[str, Any]] = []
    for org in active_orgs:
        oid = str(org["organization_id"]).strip()
        single = dataset.tool_get_club_roster(
            {
                "club": oid,
                "season": season,
                "include_player_origins": include_player_origins,
            },
            auth_context,
        )
        clubs_out.append(
            {
                "organization_id": oid,
                "club": single.get("club"),
                "canonical_name": single.get("canonical_name"),
                "short_name": single.get("short_name"),
                "current_sponsor_names": single.get("current_sponsor_names") or [],
                "known_aliases": single.get("known_aliases") or [],
                "coaching_staff": single.get("coaching_staff"),
                "active_roster": dict(single.get("active_roster") or {"domestic": [], "foreign": []}),
                "contract_distribution": single.get("contract_distribution") or {},
            }
        )

    result: Dict[str, Any] = {
        "club": "ALL",
        "mode": "ALL_ACTIVE_CLUBS",
        "season": season or "ALL",
        "club_count": len(clubs_out),
        "clubs": clubs_out,
        "observed_until": observed_until,
        "generation_id": generation_id,
        "freshness": freshness,
        "effective_tier": tier,
    }
    if warning_zh:
        result["freshness_warning_zh"] = warning_zh
    return _sanitize_value_for_tier(result, tier)


def build_batch_person_dossiers(
    dataset: Any,
    *,
    names: Sequence[Any],
    club_hint: Optional[str],
    auth_context: Any,
) -> Dict[str, Any]:
    """Batch resolve up to 30 person names into compact summary + tri-origin records."""
    if not isinstance(names, Sequence) or isinstance(names, (str, bytes)):
        raise ValueError("INVALID_BATCH_NAMES: names must be a list of strings")
    if len(names) == 0:
        raise ValueError("INVALID_BATCH_NAMES: names must not be empty")
    if len(names) > MAX_BATCH_DOSSIER_NAMES:
        raise ValueError(
            f"BATCH_NAMES_LIMIT_EXCEEDED: received {len(names)} names, maximum allowed is {MAX_BATCH_DOSSIER_NAMES}"
        )

    tier = auth_context.effective_tier
    observed_until, generation_id, freshness, warning_zh = build_freshness_envelope(dataset)
    items: List[Dict[str, Any]] = []
    for raw_name in names:
        q = str(raw_name or "").strip()
        if not q:
            items.append({"query": q, "status": "NOT_FOUND", "summary": None})
            continue
        person, meta_or_err = dataset._resolve_single_person(
            person_uid=None,
            name=q,
            club_hint=club_hint,
        )
        if person is None:
            st = str((meta_or_err or {}).get("status") or "NOT_FOUND")
            entry: Dict[str, Any] = {
                "query": q,
                "status": "AMBIGUOUS" if st == "AMBIGUOUS" else "NOT_FOUND",
                "summary": None,
            }
            if isinstance(meta_or_err, Mapping) and meta_or_err.get("candidates"):
                entry["candidates"] = copy.deepcopy(meta_or_err["candidates"])
            elif isinstance(meta_or_err, Mapping) and meta_or_err.get("matches"):
                entry["candidates"] = copy.deepcopy(meta_or_err["matches"])
            items.append(entry)
            continue

        uid = str(person["person_uid"])
        dossier = dataset.tool_get_person_dossier(
            {"person_uid": uid, "sections": ["summary", "bio"]},
            auth_context,
        )
        items.append(
            {
                "query": q,
                "status": "FOUND",
                "person_uid": uid,
                "canonical_name": person.get("canonical_name"),
                "summary": dossier.get("summary"),
            }
        )

    result: Dict[str, Any] = {
        "mode": "BATCH",
        "requested_count": len(names),
        "items": items,
        "observed_until": observed_until,
        "generation_id": generation_id,
        "freshness": freshness,
        "effective_tier": tier,
    }
    if warning_zh:
        result["freshness_warning_zh"] = warning_zh
    return _sanitize_value_for_tier(result, tier)


def collect_club_linked_content(
    dataset: Any,
    *,
    org_id: Optional[str],
    club_query: str,
    tier: str,
) -> List[Dict[str, Any]]:
    """Collect, filter, and origin_source_key-fold ContentEnvelopes referencing a club."""
    from ..content_envelope import normalize_content_envelopes
    from .comparisons_and_slots import apply_consensus_guardrail, fold_envelopes_by_origin_source_key
    from .tier_guardrails import _is_public_record_allowed

    if not org_id and not club_query:
        return []

    def _allowed(row: Any) -> bool:
        if not isinstance(row, Mapping):
            return False
        if not record_visible_to_tier(row, tier):
            return False
        if tier == "public" and not _is_public_record_allowed(row):
            return False
        return True

    vis_env = [r for r in getattr(dataset, "content_envelopes", ()) or () if _allowed(r)]
    if not vis_env:
        return []
    normalized = normalize_content_envelopes(vis_env)
    matched: List[Dict[str, Any]] = []
    for item in normalized:
        clubs = item.get("mentioned_clubs") or ()
        hit = any(
            dataset._club_matches(c, club_query) or (org_id and dataset._club_matches(c, org_id))
            for c in clubs
        )
        if not hit:
            continue
        guarded = apply_consensus_guardrail(item, tier=tier)
        if guarded is not None:
            matched.append(guarded)
    return fold_envelopes_by_origin_source_key(matched)

from .dataset_optional_domains import bridge_active_foreign_rows_to_persons  # noqa: E402,F401
