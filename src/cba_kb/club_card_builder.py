"""Club Panorama Card builder for CBA organizations (REQ-240 P0-2).

Strictly local, zero-network, zero-Drive-API:
- Aggregates multi-season domestic + foreign rosters, 3-facet coaching staff
  governance, and organization-projected StoryRecords into a single markdown card.
- Enforces validate_card_visibility() and verify_public_safe_card_text() under
  visibility="public_safe".
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .canonical_projection import clean_foreign_english_name
from .common import atomic, coerce_int_metric
from .consumer_surface import scrub_raw_drive_ids_for_consumer
from .kc_render import (
    CitationRegistry,
    _safe_filename_part,
    _sanitize_public_free_text,
    validate_card_style,
)
from .kc_visibility import validate_card_visibility, verify_public_safe_card_text
from .role_facets import build_coach_role_facets


def _norm_token(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split()).casefold()


def club_card_consumer_filename(
    club_label: str,
    seasons_label: str,
    *,
    visibility: str = "internal_full",
) -> str:
    """Build self-describing Chinese consumer filename for club panorama cards."""
    vis = validate_card_visibility(visibility)
    safe_club = _safe_filename_part(club_label, "club_name")
    safe_seasons = _safe_filename_part(seasons_label, "seasons")
    if vis == "public_safe":
        return f"俱乐部全景卡_{safe_club}_{safe_seasons}_PUBLIC_CURRENT.md"
    return f"俱乐部全景卡_{safe_club}_{safe_seasons}_CURRENT.md"


def _normalize_org_profile(
    club_query: str,
    organization_profile: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    if organization_profile is None:
        raw: Dict[str, Any] = {}
    elif hasattr(organization_profile, "to_dict") and callable(organization_profile.to_dict):
        raw = dict(organization_profile.to_dict())
    elif isinstance(organization_profile, Mapping):
        raw = dict(organization_profile)
    else:
        raw = {}

    q = club_query.strip()
    org_id = str(raw.get("organization_id") or "").strip() or q
    canonical_name = str(raw.get("canonical_name") or "").strip() or q
    short_name = str(raw.get("short_name") or "").strip() or canonical_name
    aliases_raw = raw.get("aliases") or ()
    aliases = [str(a).strip() for a in aliases_raw if str(a).strip()]
    league = str(raw.get("league") or "CBA").strip() or "CBA"
    city = str(raw.get("city") or "").strip() or None
    return {
        "organization_id": org_id,
        "canonical_name": canonical_name,
        "short_name": short_name,
        "aliases": aliases,
        "league": league,
        "city": city,
    }


def _club_match_tokens(club_query: str, org: Mapping[str, Any]) -> set[str]:
    tokens = {
        _norm_token(club_query),
        _norm_token(org.get("organization_id")),
        _norm_token(org.get("canonical_name")),
        _norm_token(org.get("short_name")),
        *(_norm_token(a) for a in (org.get("aliases") or ())),
    }
    tokens.discard("")
    return tokens


def _row_matches_club(row: Mapping[str, Any], club_tokens: set[str]) -> bool:
    row_tokens = {
        _norm_token(row.get("organization_id")),
        _norm_token(row.get("club_official")),
        _norm_token(row.get("club")),
        _norm_token(row.get("club_id")),
        _norm_token(row.get("team_name")),
        _norm_token(row.get("team_id")),
    }
    row_tokens.discard("")
    if not row_tokens:
        return False
    return bool(row_tokens & club_tokens)


def _normalize_facet_item(item: Any) -> Optional[Dict[str, Any]]:
    if hasattr(item, "to_dict") and callable(item.to_dict):
        return dict(item.to_dict())
    if isinstance(item, Mapping):
        return dict(item)
    return None


def _project_org_stories(
    story_records: Sequence[Mapping[str, Any]],
    *,
    organization_id: str,
    visibility: str,
) -> List[Dict[str, Any]]:
    if not story_records:
        return []
    try:
        from .story_record import project_stories_for_entity

        return project_stories_for_entity(
            story_records,
            entity_id=organization_id,
            entity_kind="organization",
            visibility=visibility,
        )
    except ImportError:
        projected: List[Dict[str, Any]] = []
        is_public = visibility == "public_safe"
        for st in story_records:
            if not isinstance(st, Mapping):
                continue
            org_ids = [str(x).strip() for x in (st.get("organization_ids") or ())]
            if organization_id not in org_ids:
                continue
            src = st.get("canonical_source") if isinstance(st.get("canonical_source"), Mapping) else {}
            if is_public and str(src.get("source_kind") or "").strip().lower() == "unreferenced_encyclopedia":
                continue
            vis_pol = st.get("visibility_policy") if isinstance(st.get("visibility_policy"), Mapping) else {}
            if is_public and vis_pol.get("public_export_allowed") is False:
                continue
            org_summary = str(st.get("organization_summary") or "").strip()
            if org_summary:
                chosen_summary = org_summary
            else:
                parts = [p for p in (st.get("participants") or ()) if isinstance(p, Mapping)]
                chosen_summary = ""
                for preferred_role in ("ACTION_INITIATOR", "SUBJECT_INTERVIEWEE"):
                    for p in parts:
                        if str(p.get("role") or "").strip() == preferred_role:
                            cand = str(p.get("public_perspective_summary") or "").strip()
                            if cand:
                                chosen_summary = cand
                                break
                    if chosen_summary:
                        break
                if not chosen_summary:
                    for p in parts:
                        cand = str(p.get("public_perspective_summary") or "").strip()
                        if cand:
                            chosen_summary = cand
                            break
            projected.append({
                "story_id": st.get("story_id"),
                "title": st.get("title"),
                "occurred_season": st.get("occurred_season"),
                "occurred_date": st.get("occurred_date"),
                "published_at": st.get("published_at"),
                "canonical_source": src,
                "summary": chosen_summary or str(st.get("title") or ""),
            })
        return projected


CLUB_SEASON_ROSTER_LEDGER_SCHEMA = "cba-kb.club-season-roster-ledger.v1"

_LEDGER_BUCKET_MAP: Dict[str, str] = {
    "RETAINED": "retained",
    "RETAINED_DOMESTIC": "retained",
    "RETAINED_FOREIGN": "retained",
    "留队": "retained",
    "留队球员": "retained",
    "NEW_SIGNING_OR_YOUTH_PROMOTION": "joined",
    "JOINED": "joined",
    "NEW_SIGNING": "joined",
    "YOUTH_PROMOTION": "joined",
    "新援": "joined",
    "青训上调": "joined",
    "RETIRED_TO_CLUB_COACH": "retired_to_club_coach",
    "RETIRED_TO_COACH": "retired_to_club_coach",
    "退役转任本队教练": "retired_to_club_coach",
    "DEPARTED_OR_TRANSFERRED": "departed",
    "DEPARTED": "departed",
    "TRANSFERRED": "departed",
    "离队": "departed",
    "转会": "departed",
    "STAGED_FOREIGN_25_26": "staged_foreign_25_26",
    "STAGED_FOREIGN": "staged_foreign_25_26",
    "阶段性外援": "staged_foreign_25_26",
}


def build_club_panorama_card(
    club_query: str,
    *,
    seasons: Sequence[str] = ("2025-2026", "2026-2027"),
    organization_profile: Optional[Mapping[str, Any]] = None,
    master_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    foreign_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    staff_snapshots: Optional[Sequence[Mapping[str, Any]]] = None,
    coach_role_facets: Optional[Sequence[Any]] = None,
    story_records: Optional[Sequence[Mapping[str, Any]]] = None,
    roster_ledger: Optional[Sequence[Mapping[str, Any]]] = None,
    visibility: str = "internal_full",
    card_style: str = "classic",
    person_registry: Optional[Mapping[str, Any]] = None,
    social_profiles: Optional[Mapping[str, Any] | Sequence[Mapping[str, Any]]] = None,
    social_posts: Optional[Sequence[Mapping[str, Any]]] = None,
    output_dir: Optional[str | Path] = None,
    observed_until: Optional[str] = None,
    person_bio_profiles: Optional[Mapping[str, Any] | Sequence[Mapping[str, Any]]] = None,
    career_stats: Optional[Sequence[Mapping[str, Any]]] = None,
    club_season_standings: Optional[Sequence[Mapping[str, Any]]] = None,
    club_honors: Optional[Mapping[str, Any] | Sequence[Mapping[str, Any]]] = None,
    match_results: Optional[Sequence[Mapping[str, Any]]] = None,
    game_logs: Optional[Sequence[Mapping[str, Any]]] = None,
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Assemble and render a multi-season Club Panorama Card.

    Aggregates 2-season roster (domestic + foreign), 3-facet coaching staff,
    offseason roster changes, and organization-projected story timeline.
    """
    if not isinstance(club_query, str) or not club_query.strip():
        raise ValueError("CLUB_QUERY_REQUIRED")

    vis = validate_card_visibility(visibility)
    style = validate_card_style(card_style)
    is_public = vis == "public_safe"
    is_wiki_v241 = style == "wiki_v241"

    org = _normalize_org_profile(club_query, organization_profile)
    organization_id = org["organization_id"]
    club_name = org["canonical_name"]
    short_name = org["short_name"]
    club_tokens = _club_match_tokens(club_query, org)

    season_list = [str(s).strip() for s in (seasons or ()) if str(s).strip()]
    if not season_list:
        season_list = ["2025-2026", "2026-2027"]
    seasons_label = "_".join(season_list)

    # 1. Multi-season roster aggregation (domestic + foreign)
    roster_by_season: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
        s: {"domestic": [], "foreign": []} for s in season_list
    }
    for row in master_rows or ():
        if not isinstance(row, Mapping):
            continue
        if row.get("is_current_active") is False:
            continue
        if not _row_matches_club(row, club_tokens):
            continue
        row_season = str(row.get("season") or "").strip()
        if row_season in roster_by_season:
            roster_by_season[row_season]["domestic"].append(dict(row))
        elif not row_season and season_list:
            roster_by_season[season_list[-1]]["domestic"].append(dict(row))

    for row in foreign_rows or ():
        if not isinstance(row, Mapping):
            continue
        if not _row_matches_club(row, club_tokens):
            continue
        row_season = str(row.get("season") or "").strip()
        if row_season in roster_by_season:
            roster_by_season[row_season]["foreign"].append(dict(row))
        elif not row_season and season_list:
            roster_by_season[season_list[-1]]["foreign"].append(dict(row))

    # Supplement roster_by_season from roster_ledger for active/registered players not already listed
    for row in roster_ledger or ():
        if not isinstance(row, Mapping):
            continue
        if not _row_matches_club(row, club_tokens):
            continue
        row_season = str(row.get("season") or "").strip()
        if row_season not in roster_by_season:
            continue
        r_status = str(row.get("status") or "").strip().upper()
        if r_status and r_status not in {"ACTIVE", "RETAINED", "JOINED", "REGISTERED"}:
            continue
        r_role = str(row.get("role") or "PLAYER").strip().upper()
        if r_role not in ("", "PLAYER"):
            continue
        p_nm = str(row.get("canonical_name") or row.get("player_name") or row.get("player") or "").strip()
        p_uid = str(row.get("person_uid") or "").strip()
        if not p_nm and not p_uid:
            continue
        reg_type = str(row.get("registration_type") or "DOMESTIC").strip().upper()
        bucket = "foreign" if reg_type == "FOREIGN" else "domestic"
        existing_names = {
            str(x.get("player") or x.get("player_zh") or x.get("player_name") or x.get("canonical_name") or "").strip()
            for x in roster_by_season[row_season]["domestic"] + roster_by_season[row_season]["foreign"]
        }
        existing_uids = {
            str(x.get("person_uid") or x.get("player_uid") or "").strip()
            for x in roster_by_season[row_season]["domestic"] + roster_by_season[row_season]["foreign"]
            if x.get("person_uid") or x.get("player_uid")
        }
        if (p_uid and p_uid in existing_uids) or (p_nm and p_nm in existing_names):
            continue
        sup = dict(row)
        if bucket == "domestic":
            sup.setdefault("player", p_nm)
            sup.setdefault("player_name", p_nm)
        else:
            sup.setdefault("player_zh", p_nm)
            sup.setdefault("player_name", p_nm)
        roster_by_season[row_season][bucket].append(sup)

    # Deduplicate each single-season roster table so each player appears at most once per season (INV-13)
    def _dom_row_score(r: Mapping[str, Any]) -> tuple[int, int, int, int]:
        not_superseded = 1 if r.get("is_current_active") is not False else 0
        st_txt = f"{r.get('registration_status') or ''} {r.get('display_status') or ''}".upper()
        not_pre = 0 if ("PRE_REGISTERED" in st_txt or "预注册" in st_txt) else 1
        is_completed = 1 if ("注册完成" in st_txt or "REGISTERED" in st_txt or "ACTIVE" in st_txt) else 0
        filled = sum(
            1
            for k in ("contract_category", "display_contract_category", "contract_expires_on", "registration_method", "former_club_raw", "source_url")
            if str(r.get(k) or "").strip() not in ("", "未记录", "None", "—")
        )
        return (not_superseded, not_pre, is_completed, filled)

    def _for_row_score(r: Mapping[str, Any]) -> tuple[int, int, int]:
        not_superseded = 1 if r.get("is_current_active") is not False else 0
        has_en = 1 if clean_foreign_english_name(r.get("player_en") or r.get("player_name_en"), zh_name=r.get("player_zh")) else 0
        filled = sum(
            1
            for k in ("jersey_number", "position", "nationality", "source_url")
            if str(r.get(k) or "").strip() not in ("", "-", "—", "未记录")
        )
        return (not_superseded, has_en, filled)

    for _s_lbl, _buckets in roster_by_season.items():
        for _bname, _score_fn in (("domestic", _dom_row_score), ("foreign", _for_row_score)):
            _orig_rows = _buckets[_bname]
            if len(_orig_rows) <= 1:
                continue
            _grouped: Dict[str, List[Dict[str, Any]]] = {}
            _group_order: List[str] = []
            for _rw in _orig_rows:
                _uid_k = str(_rw.get("person_uid") or _rw.get("player_uid") or "").strip().casefold()
                _nm_k = str(_rw.get("player_zh") or _rw.get("player") or _rw.get("canonical_name") or _rw.get("player_name") or "").strip().casefold()
                _gk = f"uid:{_uid_k}" if _uid_k else (f"nm:{_nm_k}" if _nm_k else str(id(_rw)))
                if _gk not in _grouped:
                    # Also merge by name if an un-linked row shares the exact player name with a UID-linked group
                    _alt_k = f"nm:{_nm_k}"
                    if _uid_k and _alt_k in _grouped:
                        _grouped[_gk] = _grouped.pop(_alt_k)
                        _group_order[_group_order.index(_alt_k)] = _gk
                    elif not _uid_k and _nm_k:
                        _matched_uid_k = next(
                            (k for k in _group_order if k.startswith("uid:") and any(
                                str(x.get("player_zh") or x.get("player") or x.get("canonical_name") or x.get("player_name") or "").strip().casefold() == _nm_k
                                for x in _grouped[k]
                            )),
                            None,
                        )
                        if _matched_uid_k is not None:
                            _gk = _matched_uid_k
                if _gk not in _grouped:
                    _grouped[_gk] = []
                    _group_order.append(_gk)
                _grouped[_gk].append(_rw)
            _deduped_rows: List[Dict[str, Any]] = []
            for _gk in _group_order:
                _grp = _grouped[_gk]
                if len(_grp) == 1:
                    _deduped_rows.append(_grp[0])
                    continue
                _ranked = sorted(_grp, key=_score_fn, reverse=True)
                _win = dict(_ranked[0])
                for _oth in _ranked[1:]:
                    for _fk in ("person_uid", "player_uid", "player_en", "player_name_en", "jersey_number", "position", "nationality", "contract_category", "contract_expires_on", "registration_method", "source_url"):
                        if not str(_win.get(_fk) or "").strip() and str(_oth.get(_fk) or "").strip():
                            _win[_fk] = _oth[_fk]
                _deduped_rows.append(_win)
            _buckets[_bname] = _deduped_rows

    # 2. 3-facet coaching staff aggregation
    normalized_facets: List[Dict[str, Any]] = []
    seen_coach_keys: set[tuple[str, str]] = set()
    for raw_facet in coach_role_facets or ():
        fd = _normalize_facet_item(raw_facet)
        if not fd:
            continue
        f_org = _norm_token(fd.get("organization_id"))
        if f_org and f_org not in club_tokens:
            continue
        f_season = str(fd.get("season") or "").strip()
        if f_season and f_season not in season_list:
            continue
        key = (_norm_token(fd.get("person_uid") or fd.get("person_name")), f_season)
        seen_coach_keys.add(key)
        normalized_facets.append(fd)

    for snap in staff_snapshots or ():
        if not isinstance(snap, Mapping):
            continue
        s_org = _norm_token(snap.get("organization_id") or snap.get("club_official") or snap.get("club"))
        if s_org and s_org not in club_tokens:
            continue
        s_season = str(snap.get("season") or "").strip()
        if s_season and s_season not in season_list:
            continue
        pname = str(snap.get("person_name") or "").strip()
        puid = str(snap.get("person_uid") or "").strip() or None
        if not pname and not puid:
            continue
        eff_season = s_season or season_list[-1]
        key = (_norm_token(puid or pname), eff_season)
        if key in seen_coach_keys:
            continue
        seen_coach_keys.add(key)
        evidence_refs = [
            str(snap.get(k)).strip()
            for k in ("source_url", "evidence_ref")
            if isinstance(snap.get(k), str) and str(snap.get(k)).strip()
        ]
        facet_obj = build_coach_role_facets(
            person_uid=puid,
            person_name=pname or str(puid or ""),
            organization_id=organization_id,
            season=eff_season,
            league_listed_role=snap.get("league_listed_role") or snap.get("role"),
            club_appointed_role=snap.get("club_appointed_role"),
            gameday_acting_role=snap.get("gameday_acting_role"),
            evidence_refs=evidence_refs,
        )
        normalized_facets.append(facet_obj.to_dict())

    # 3. Organization-projected story timeline & official social media
    projected_stories = _project_org_stories(
        story_records or (),
        organization_id=organization_id,
        visibility=vis,
    )
    raw_sp = (
        social_profiles.get("profiles")
        if isinstance(social_profiles, Mapping) and isinstance(social_profiles.get("profiles"), Sequence)
        else (
            list(social_profiles)
            if isinstance(social_profiles, Sequence) and not isinstance(social_profiles, (str, bytes))
            else []
        )
    )
    raw_posts = list(social_posts) if social_posts is not None else []
    org_social: Optional[Dict[str, Any]] = None
    if raw_sp or raw_posts:
        from .social_workbench import project_social_for_organization

        org_social = project_social_for_organization(
            organization_id,
            club_tokens=sorted(club_tokens),
            profiles=raw_sp or (),
            posts=raw_posts,
            visibility=vis,
        )

    # 3b. Offseason roster changes & all_roster_members (REQ-241 P0-2 D-02)
    season_player_sets: Dict[str, set[str]] = {}
    all_members_set: set[str] = set()
    for s in season_list:
        pset: set[str] = set()
        for r in roster_by_season[s]["domestic"]:
            nm = str(r.get("player") or r.get("player_name") or "").strip()
            if nm:
                pset.add(nm)
                all_members_set.add(nm)
        for r in roster_by_season[s]["foreign"]:
            nm = str(r.get("player_zh") or r.get("player_name") or r.get("player_en") or r.get("player") or "").strip()
            if nm:
                pset.add(nm)
                all_members_set.add(nm)
        season_player_sets[s] = pset

    for fd in normalized_facets:
        c_nm = str(fd.get("person_name") or "").strip()
        if c_nm:
            all_members_set.add(c_nm)

    if isinstance(person_registry, Mapping):
        from .person_registry import classify_person_category

        for p_entry in person_registry.get("persons") or ():
            if not isinstance(p_entry, Mapping):
                continue
            if classify_person_category(p_entry) == "CHRONICLER":
                continue
            cname = str(p_entry.get("canonical_name") or "").strip()
            if not cname:
                continue
            for t in p_entry.get("role_tenures") or ():
                if not isinstance(t, Mapping):
                    continue
                t_tokens = {
                    _norm_token(t.get("organization_id")),
                    _norm_token(t.get("organization_name")),
                }
                t_tokens.discard("")
                if t_tokens & club_tokens:
                    all_members_set.add(cname)
                    break

    from_season = season_list[-2] if len(season_list) >= 2 else season_list[0]
    to_season = season_list[-1]
    prev_players = season_player_sets.get(from_season, set())
    curr_players = season_player_sets.get(to_season, set())

    retired_to_coach_set: set[str] = set()
    staged_foreign_set: set[str] = set()
    ledger_used = False

    if roster_ledger:
        l_retained: set[str] = set()
        l_joined: set[str] = set()
        l_retired_coach: set[str] = set()
        l_departed: set[str] = set()
        l_staged_foreign: set[str] = set()
        for row in roster_ledger:
            if not isinstance(row, Mapping):
                continue
            row_schema = str(row.get("schema") or "").strip()
            if row_schema and row_schema != CLUB_SEASON_ROSTER_LEDGER_SCHEMA:
                raise ValueError(f"INVALID_ROSTER_LEDGER_SCHEMA:{row_schema}")
            r_tokens = {
                _norm_token(row.get("organization_id")),
                _norm_token(row.get("club_name")),
                _norm_token(row.get("club_official")),
                _norm_token(row.get("club")),
            }
            r_tokens.discard("")
            if r_tokens and not (r_tokens & club_tokens):
                continue
            pname = str(
                row.get("person_name") or row.get("player_name") or row.get("player") or ""
            ).strip()
            if not pname:
                continue
            raw_bucket = str(
                row.get("movement_bucket") or row.get("bucket") or row.get("movement") or ""
            ).strip()
            bucket_key = _LEDGER_BUCKET_MAP.get(raw_bucket.upper()) or _LEDGER_BUCKET_MAP.get(raw_bucket)
            if not bucket_key:
                continue
            ledger_used = True
            all_members_set.add(pname)
            if bucket_key == "retained":
                l_retained.add(pname)
            elif bucket_key == "joined":
                l_joined.add(pname)
            elif bucket_key == "retired_to_club_coach":
                l_retired_coach.add(pname)
            elif bucket_key == "departed":
                l_departed.add(pname)
            elif bucket_key == "staged_foreign_25_26":
                l_staged_foreign.add(pname)

        if ledger_used:
            # Retired player -> club coach and staged foreigns MUST NEVER appear in departed
            l_departed -= l_retired_coach
            l_departed -= l_staged_foreign
            retained_players = sorted(l_retained)
            joined_players = sorted(l_joined)
            retired_to_coach_players = sorted(l_retired_coach)
            departed_players = sorted(l_departed)
            staged_foreign_players = sorted(l_staged_foreign)

    if not ledger_used:
        coach_names_to_season = {
            str(fd.get("person_name") or "").strip()
            for fd in normalized_facets
            if str(fd.get("person_name") or "").strip()
            and (not fd.get("season") or str(fd.get("season")).strip() == to_season)
        }
        if len(season_list) >= 2:
            retained_players = sorted(prev_players & curr_players)
            joined_players = sorted(curr_players - prev_players)
            raw_departed = prev_players - curr_players
            retired_to_coach_set = raw_departed & coach_names_to_season
            departed_players = sorted(raw_departed - retired_to_coach_set)
            retired_to_coach_players = sorted(retired_to_coach_set)
            staged_foreign_players = sorted(staged_foreign_set)
        else:
            retained_players = sorted(curr_players)
            joined_players = []
            retired_to_coach_players = []
            departed_players = []
            staged_foreign_players = []

    offseason_roster_changes: Dict[str, Any] = {
        "from_season": from_season,
        "to_season": to_season,
        "retained": retained_players,
        "joined": joined_players,
        "retired_to_club_coach": retired_to_coach_players,
        "departed": departed_players,
        "staged_foreign_25_26": staged_foreign_players,
    }
    all_roster_members: List[str] = sorted(all_members_set)

    # 4. Render Markdown
    from .club_registry import ClubRegistry
    _reg_b1 = ClubRegistry.builtin()
    _spec_b1 = _reg_b1.get_spec(organization_id)

    # Build bio lookup for merged active roster (F2: never fall back to name when UID is explicit)
    bio_by_uid: Dict[str, Mapping[str, Any]] = {}
    bios_by_name: Dict[str, List[Mapping[str, Any]]] = {}
    raw_bios = (
        person_bio_profiles.get("profiles")
        if isinstance(person_bio_profiles, Mapping) and isinstance(person_bio_profiles.get("profiles"), Sequence)
        else (
            list(person_bio_profiles.get("profiles").values())
            if isinstance(person_bio_profiles, Mapping) and isinstance(person_bio_profiles.get("profiles"), Mapping)
            else (
                list(person_bio_profiles)
                if isinstance(person_bio_profiles, Sequence) and not isinstance(person_bio_profiles, (str, bytes))
                else []
            )
        )
    )
    for b_item in raw_bios or ():
        if not isinstance(b_item, Mapping):
            continue
        b_uid = str(b_item.get("person_uid") or "").strip()
        b_nm = str(b_item.get("canonical_name") or "").strip()
        if b_uid:
            bio_by_uid[b_uid] = b_item
        if b_nm:
            bios_by_name.setdefault(b_nm.casefold(), []).append(b_item)

    def _resolve_roster_bio(p_uid: str, p_name: str) -> Mapping[str, Any]:
        if p_uid:
            return bio_by_uid.get(p_uid) or {}
        cands = bios_by_name.get(p_name.casefold(), [])
        if len(cands) != 1:
            return {}
        cand = cands[0]
        c_oid = str(cand.get("organization_id") or "").strip().upper()
        if c_oid and c_oid != organization_id:
            return {}
        c_club = _norm_token(cand.get("current_club") or cand.get("club"))
        if c_club and c_club not in club_tokens:
            return {}
        return cand

    # Build cross-season foreign attribute inheritance (UID-first, unambiguous name only when UID absent)
    def _clean_foreign_attr(val: Any) -> str:
        if val is None or isinstance(val, bool):
            return ""
        s = str(val).strip()
        return "" if s in ("", "-", "—", "NONE", "None", "null", "NULL") else s

    _foreign_name_uids: Dict[str, set[str]] = {}
    _all_foreign_candidates: List[Mapping[str, Any]] = []
    for _ss_rev in reversed(season_list):
        _all_foreign_candidates.extend(roster_by_season[_ss_rev]["foreign"])
    _all_foreign_candidates.extend(
        sorted(
            (fr for fr in (foreign_rows or ()) if isinstance(fr, Mapping)),
            key=lambda x: str(x.get("season") or ""),
            reverse=True,
        )
    )
    for _fr in _all_foreign_candidates:
        _f_uid = str(_fr.get("person_uid") or _fr.get("player_uid") or "").strip()
        _f_zh = _clean_foreign_attr(
            _fr.get("player_zh") or _fr.get("canonical_name") or _fr.get("player_name")
        )
        if _f_zh and _f_uid:
            _foreign_name_uids.setdefault(_f_zh.casefold(), set()).add(_f_uid)

    foreign_cross_by_uid: Dict[str, Dict[str, Any]] = {}
    foreign_cross_by_name: Dict[str, Dict[str, Any]] = {}
    for _fr in _all_foreign_candidates:
        _f_uid = str(_fr.get("person_uid") or _fr.get("player_uid") or "").strip()
        _f_zh = _clean_foreign_attr(
            _fr.get("player_zh") or _fr.get("canonical_name") or _fr.get("player_name")
        )
        _f_en_raw = _fr.get("player_en") or _fr.get("player_name_en") or (
            _fr.get("player") if str(_fr.get("player") or "").strip() != _f_zh else None
        )
        _f_en = clean_foreign_english_name(_f_en_raw, zh_name=_f_zh)
        _f_h = coerce_int_metric(_fr.get("height_cm"), suffix="cm")
        _f_by = _clean_foreign_attr(_fr.get("birth_year"))
        if not _f_by and isinstance(_fr.get("birth_date"), str) and len(_fr["birth_date"]) >= 4:
            _f_by = _clean_foreign_attr(_fr["birth_date"][:4])
        _attrs = {
            "player_en": _f_en or "",
            "position": _clean_foreign_attr(_fr.get("position")),
            "jersey_number": _clean_foreign_attr(_fr.get("jersey_number")),
            "nationality": _clean_foreign_attr(_fr.get("nationality")),
            "height_cm": _f_h,
            "birth_year": _f_by,
        }
        if _f_uid:
            _bucket_u = foreign_cross_by_uid.setdefault(_f_uid, {})
            for _ak, _av in _attrs.items():
                if _av not in ("", None) and _ak not in _bucket_u:
                    _bucket_u[_ak] = _av
        if _f_zh and len(_foreign_name_uids.get(_f_zh.casefold(), set())) <= 1:
            _bucket_n = foreign_cross_by_name.setdefault(_f_zh.casefold(), {})
            for _ak, _av in _attrs.items():
                if _av not in ("", None) and _ak not in _bucket_n:
                    _bucket_n[_ak] = _av

    def _resolve_foreign_cross(p_uid: str, p_zh: str) -> Mapping[str, Any]:
        if p_uid:
            return foreign_cross_by_uid.get(p_uid) or {}
        if p_zh and p_zh not in ("-", "—"):
            return foreign_cross_by_name.get(p_zh.casefold()) or {}
        return {}

    # Extract club honors if provided (supports cba-kb.club-honors.v1 top-level or per-club mapping)
    _club_honor_entry: Mapping[str, Any] = {}
    if isinstance(club_honors, Mapping):
        if isinstance(club_honors.get("clubs"), Mapping):
            _club_honor_entry = club_honors["clubs"].get(organization_id) or {}
        elif str(club_honors.get("organization_id") or "").strip().upper() == organization_id or "championships" in club_honors or "championship_count" in club_honors:
            _club_honor_entry = club_honors
    _champ_count_raw = _club_honor_entry.get("championship_count") if isinstance(_club_honor_entry, Mapping) else None
    _championships_list = list(_club_honor_entry.get("championships") or ()) if isinstance(_club_honor_entry, Mapping) else []
    _awards_list = list(
        (_club_honor_entry.get("major_individual_awards") or _club_honor_entry.get("official_awards") or _club_honor_entry.get("awards") or ())
        if isinstance(_club_honor_entry, Mapping) else ()
    )
    _retired_list = list(_club_honor_entry.get("retired_jerseys") or ()) if isinstance(_club_honor_entry, Mapping) else []
    _hist_coaches_list = list(_club_honor_entry.get("historical_head_coaches") or ()) if isinstance(_club_honor_entry, Mapping) else []
    _champ_count = int(_champ_count_raw) if isinstance(_champ_count_raw, int) else len(_championships_list)

    # Collect club standings early so current_team_name & team-name history share one source
    club_standings = [
        dict(sr)
        for sr in (club_season_standings or ())
        if isinstance(sr, Mapping)
        and (
            str(sr.get("organization_id") or "").strip().upper() == organization_id
            or _norm_token(sr.get("club") or sr.get("club_name") or sr.get("team_name")) in club_tokens
        )
    ]
    club_standings_chrono = sorted(club_standings, key=lambda x: str(x.get("season") or ""))

    def _standing_url(item: Mapping[str, Any]) -> str:
        for uk in ("regular_source_url", "playoff_source_url", "source_url", "url"):
            u = str(item.get(uk) or "").strip()
            if u.startswith("https://"):
                return u
        return ""

    def _standing_sha(item: Mapping[str, Any]) -> str:
        for sk in ("regular_raw_sha256", "playoff_raw_sha256", "raw_sha256", "evidence_sha256"):
            s = str(item.get(sk) or "").strip().lower()
            if len(s) == 64 and all(c in "0123456789abcdef" for c in s):
                return s
        return ""

    def _has_verifiable_standing_evidence(sr: Mapping[str, Any]) -> bool:
        return bool(_standing_sha(sr) or _standing_url(sr))

    # Build 5-slot Infobox metadata (tri-slot separation: legal_full vs current_team_name vs short_disp)
    legal_full = (_spec_b1.legal_names[0] if (_spec_b1 and _spec_b1.legal_names) else club_name)
    _standings_curr_name = ""
    for _sr_cur in reversed(club_standings_chrono):
        if str(_sr_cur.get("season") or "").strip() == to_season and _has_verifiable_standing_evidence(_sr_cur):
            _standings_curr_name = str(
                _sr_cur.get("season_team_name") or _sr_cur.get("team_name") or ""
            ).strip()
            if _standings_curr_name:
                break
    current_team_name = _standings_curr_name or (_spec_b1.canonical_name if _spec_b1 else club_name)
    club_name = current_team_name
    short_disp = (" / ".join(_spec_b1.short_names[:2]) if (_spec_b1 and _spec_b1.short_names) else short_name)
    short_main = (_spec_b1.short_name if _spec_b1 else short_name)
    mascot_disp = (_spec_b1.mascots[0] if (_spec_b1 and _spec_b1.mascots) else "未记录")
    youth_disp = (_spec_b1.youth_affiliate if (_spec_b1 and _spec_b1.youth_affiliate) else "")
    city_disp = str(org.get("city") or (_spec_b1.name_history[-1][2] if (_spec_b1 and _spec_b1.name_history) else "")).strip()
    club_infobox_rows: List[Tuple[str, str]] = [
        ("法定俱乐部全称", legal_full),
        ("当前参赛队名（冠名）", current_team_name),
        ("常用简称", short_disp),
        ("队标与吉祥物", mascot_disp),
    ]
    if _champ_count > 0:
        club_infobox_rows.append(("CBA 总冠军", f"{_champ_count} 次 CBA 总冠军"))
    if youth_disp:
        club_infobox_rows.append(("预备队 / 青训关联名", youth_disp))
    club_infobox_rows.append(("所属联赛", str(org.get("league") or "CBA")))
    if city_disp:
        club_infobox_rows.append(("所在城市", city_disp))

    club_status = str(org.get("status") or (_spec_b1.status if _spec_b1 else "ACTIVE")).strip().upper()
    league_label = str(org.get("league") or "CBA")
    if club_status == "HISTORICAL_DISSOLVED":
        former_list: List[str] = []
        if _spec_b1:
            for sp_n, _, _ in _spec_b1.sponsors:
                if sp_n and sp_n not in former_list and sp_n != short_main:
                    former_list.append(sp_n)
        former_disp = " / ".join(former_list[:2]) or current_team_name
        exit_clause = "，于 2020 年 10 月退出联赛" if organization_id == "ORG-CBA-BAYI" else "，现已退出联赛"
        club_deck = (
            f"{legal_full}（曾用参赛队名：{former_disp}，简称{short_main}）"
            f"曾是中国男子篮球职业联赛（{league_label}）参赛俱乐部{exit_clause}。"
        )
    else:
        distinct_short = ""
        for s_cand in (short_main, *(_spec_b1.short_names if _spec_b1 else ())):
            sc = str(s_cand or "").strip()
            if sc and sc.casefold() != current_team_name.casefold():
                distinct_short = sc
                break
        paren_desc = (
            f"现参赛队名：{current_team_name}，简称{distinct_short}"
            if distinct_short
            else f"现参赛队名：{current_team_name}"
        )
        club_deck = (
            f"{legal_full}（{paren_desc}）"
            f"是中国男子篮球职业联赛（{league_label}）参赛俱乐部"
            + (f"，主场位于{city_disp}" if city_disp else "")
            + "。"
        )

    cit_reg = CitationRegistry(visibility=vis)
    cba_tid_global = str(org.get("cba_team_id") or "").strip()
    official_club_url = (
        f"https://www.cbaleague.com/data/#/team?teamId={cba_tid_global}"
        if cba_tid_global
        else "https://www.cbaleague.com/"
    )

    def _register_section_refs(
        items: Sequence[Mapping[str, Any]],
        *,
        default_label: str,
    ) -> str:
        ref_indices: List[int] = []
        for item in items:
            if not isinstance(item, Mapping):
                continue
            raw_u = _standing_url(item) or str(item.get("source_url") or item.get("url") or "").strip()
            raw_sha = _standing_sha(item) or str(
                item.get("regular_raw_sha256")
                or item.get("playoff_raw_sha256")
                or item.get("raw_sha256")
                or item.get("evidence_sha256")
                or ""
            ).strip()
            if not raw_u and not raw_sha:
                continue
            idx = cit_reg.register(
                label=str(item.get("source_title") or item.get("title") or default_label),
                url=raw_u or None,
                source_kind=str(item.get("source_kind") or "official_record"),
                published_at=str(item.get("published_at") or "") or None,
                evidence_sha256=raw_sha or None,
            )
            if idx is not None and idx not in ref_indices:
                ref_indices.append(idx)
            if len(ref_indices) >= 4:
                break
        return "".join(cit_reg.format_ref(i) for i in ref_indices)
    if is_wiki_v241:
        lines: List[str] = [f"# {club_name}"]
        lines.extend(["", f'<p class="deck">{club_deck}</p>'])
        lines.extend([
            "",
            "## 俱乐部概况",
            *[f"- {k}：{v}" for k, v in club_infobox_rows],
        ])

        audit_notes_collected: List[str] = []

        def _append_season_roster_tables(s_label: str, *, include_bio: bool = False) -> None:
            dom_rows = roster_by_season[s_label]["domestic"]
            for_rows = roster_by_season[s_label]["foreign"]
            lines.extend(["", f"### {s_label} 国内球员名单"])
            if dom_rows:
                if include_bio:
                    lines.extend([
                        "| 球员 | 号码 | 位置 | 身高 | 出生年 | 合同类别 | 到期日 | 注册方式 | 原俱乐部 | 注册状态 | 覆盖状态 |",
                        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
                    ])
                else:
                    lines.extend([
                        "| 球员 | 合同类别 | 到期日 | 注册方式 | 原俱乐部 | 注册状态 | 覆盖状态 |",
                        "| --- | --- | --- | --- | --- | --- | --- |",
                    ])
                for r in dom_rows:
                    p_disp = str(r.get("player") or r.get("player_name") or "-").strip()
                    p_uid = str(r.get("person_uid") or r.get("player_uid") or "").strip()
                    bio_m = _resolve_roster_bio(p_uid, p_disp)
                    jersey_v = str(r.get("jersey_number") or bio_m.get("jersey_number") or "—").strip() or "—"
                    pos_v = str(r.get("position") or bio_m.get("position") or "—").strip() or "—"
                    h_raw = coerce_int_metric(bio_m.get("height_cm"), suffix="cm")
                    height_v = f"{h_raw}cm" if h_raw is not None else "—"
                    by_raw = bio_m.get("birth_year")
                    if not by_raw and isinstance(bio_m.get("birth_date"), str) and len(bio_m["birth_date"]) >= 4:
                        by_raw = bio_m["birth_date"][:4]
                    birth_v = str(by_raw or "—").strip() or "—"

                    cat = str(r.get("display_contract_category") or r.get("contract_category") or "未记录").strip() or "未记录"
                    exp = str(r.get("contract_expires_on") or r.get("contract_term_raw") or "未记录").strip() or "未记录"
                    method = str(r.get("registration_method") or "未记录").strip() or "未记录"
                    former = str(r.get("former_club_raw") or r.get("display_former_club") or r.get("former_club") or "未记录").strip() or "未记录"
                    if former == "/":
                        former = "未记录"
                    reg_st = str(r.get("display_status") or r.get("registration_status_raw") or r.get("registration_status") or "未记录").strip() or "未记录"
                    cov_st = str(r.get("display_coverage_status") or "待核实").strip() or "待核实"
                    note = str(r.get("format_anomaly_audit_note") or "").strip()
                    if note and note not in audit_notes_collected:
                        audit_notes_collected.append(note)
                    if is_public:
                        p_disp = _sanitize_public_free_text(p_disp, fallback="-")
                        cat = _sanitize_public_free_text(cat, fallback="-")
                        exp = _sanitize_public_free_text(exp, fallback="-")
                        method = _sanitize_public_free_text(method, fallback="-")
                        former = _sanitize_public_free_text(former, fallback="-")
                        reg_st = _sanitize_public_free_text(reg_st, fallback="-")
                        cov_st = _sanitize_public_free_text(cov_st, fallback="-")
                    if include_bio:
                        lines.append(
                            f"| {p_disp} | {jersey_v} | {pos_v} | {height_v} | {birth_v} | {cat} | {exp} | {method} | {former} | {reg_st} | {cov_st} |"
                        )
                    else:
                        lines.append(f"| {p_disp} | {cat} | {exp} | {method} | {former} | {reg_st} | {cov_st} |")
            else:
                lines.append("- 当前快照暂无国内球员注册记录。")

            if for_rows:
                if include_bio:
                    lines.extend([
                        "",
                        f"### {s_label} 外籍球员名单",
                        "| 中文名 | 英文名 | 位置 | 球衣号码 | 国籍 | 身高 | 出生年 |",
                        "| --- | --- | --- | --- | --- | --- | --- |",
                    ])
                else:
                    lines.extend([
                        "",
                        f"### {s_label} 外籍球员名单",
                        "| 中文名 | 英文名 | 位置 | 球衣号码 |",
                        "| --- | --- | --- | --- |",
                    ])
                for r in for_rows:
                    p_zh = str(r.get("player_zh") or r.get("canonical_name") or r.get("player_name") or "-").strip()
                    p_en_raw = r.get("player_en") or r.get("player_name_en") or (
                        r.get("player") if str(r.get("player") or "").strip() != p_zh else None
                    )
                    p_uid = str(r.get("person_uid") or r.get("player_uid") or "").strip()
                    cross_m = _resolve_foreign_cross(p_uid, p_zh)
                    bio_m = _resolve_roster_bio(p_uid, p_zh)
                    p_en = (
                        clean_foreign_english_name(p_en_raw, zh_name=p_zh)
                        or _clean_foreign_attr(cross_m.get("player_en"))
                        or "—"
                    )
                    pos = (
                        _clean_foreign_attr(r.get("position"))
                        or _clean_foreign_attr(cross_m.get("position"))
                        or _clean_foreign_attr(bio_m.get("position"))
                        or "—"
                    )
                    jersey = (
                        _clean_foreign_attr(r.get("jersey_number"))
                        or _clean_foreign_attr(cross_m.get("jersey_number"))
                        or _clean_foreign_attr(bio_m.get("jersey_number"))
                        or "—"
                    )
                    nat = (
                        _clean_foreign_attr(r.get("nationality"))
                        or _clean_foreign_attr(cross_m.get("nationality"))
                        or _clean_foreign_attr(bio_m.get("nationality"))
                        or "—"
                    )
                    h_raw = None
                    for _h_cand in (r.get("height_cm"), cross_m.get("height_cm"), bio_m.get("height_cm")):
                        h_raw = coerce_int_metric(_h_cand, suffix="cm")
                        if h_raw is not None:
                            break
                    height_v = f"{h_raw}cm" if h_raw is not None else "—"
                    by_raw = (
                        _clean_foreign_attr(r.get("birth_year"))
                        or _clean_foreign_attr(cross_m.get("birth_year"))
                        or _clean_foreign_attr(bio_m.get("birth_year"))
                    )
                    if not by_raw and isinstance(r.get("birth_date"), str) and len(r["birth_date"]) >= 4:
                        by_raw = _clean_foreign_attr(r["birth_date"][:4])
                    if not by_raw and isinstance(bio_m.get("birth_date"), str) and len(bio_m["birth_date"]) >= 4:
                        by_raw = _clean_foreign_attr(bio_m["birth_date"][:4])
                    birth_v = by_raw or "—"
                    if is_public:
                        p_zh = _sanitize_public_free_text(p_zh, fallback="—")
                        p_en = _sanitize_public_free_text(p_en, fallback="—")
                    if include_bio:
                        lines.append(f"| {p_zh} | {p_en} | {pos} | {jersey} | {nat} | {height_v} | {birth_v} |")
                    else:
                        lines.append(f"| {p_zh} | {p_en} | {pos} | {jersey} |")

        def _render_staff_facet_lines(facets: Sequence[Mapping[str, Any]]) -> None:
            from .canonical_projection import display_role_zh

            empty_label = "未见公开任命记录" if is_public else "OBSERVED_EMPTY"
            for fd in facets:
                c_name = str(fd.get("person_name") or fd.get("person_uid") or "-")
                c_season = str(fd.get("season") or "-")
                raw_l = fd.get("league_listed_role")
                raw_c = fd.get("club_appointed_role")
                raw_g = fd.get("gameday_acting_role")
                l_role = display_role_zh(raw_l) if raw_l and str(raw_l).strip().upper() != "OBSERVED_EMPTY" else empty_label
                c_role = display_role_zh(raw_c) if raw_c and str(raw_c).strip().upper() != "OBSERVED_EMPTY" else empty_label
                g_role = display_role_zh(raw_g) if raw_g and str(raw_g).strip().upper() != "OBSERVED_EMPTY" else empty_label
                lines.append(
                    f"- {c_name}（{c_season}）：联赛注册 `{l_role}`｜俱乐部任命 `{c_role}`｜临场执教 `{g_role}`"
                )
                if fd.get("has_institutional_discrepancy"):
                    from .canonical_projection import display_discrepancy_zh

                    d_code = str(fd.get("discrepancy_code") or "LEAGUE_VS_CLUB_ROLE_DISCREPANCY")
                    d_label = display_discrepancy_zh(d_code) if is_public else d_code
                    raw_expl = str(fd.get("discrepancy_explanation") or "").strip()
                    if is_public and raw_expl.startswith("League registration lists role as"):
                        from .canonical_projection import display_role_zh
                        raw_expl = (
                            f"联赛官方注册职务为「{display_role_zh(l_role)}」，"
                            f"俱乐部公开任命职务为「{display_role_zh(c_role)}」"
                            f"（反映联赛注册资格槽位与俱乐部实际执教分工的制度口径差异）。"
                        )
                    expl = _sanitize_public_free_text(raw_expl, fallback="-") if is_public else raw_expl
                    if expl and expl != "-":
                        lines.append(f"  * 制度口径差异（{d_label}）：{expl}")

        # Deduplicate staff facets strictly by (org_id, season, person_name, normalized_role_code)
        # while never merging two distinct explicit PERS-* UIDs.
        deduped_facets: List[Dict[str, Any]] = []
        if normalized_facets:
            from .canonical_projection import normalize_coach_role_code

            def _non_empty_facet_val(v: Any) -> bool:
                s = str(v or "").strip()
                return bool(s) and s.upper() != "OBSERVED_EMPTY"

            staff_buckets: Dict[tuple[str, str, str, str], List[Dict[str, Any]]] = {}
            staff_order: List[tuple[str, str, str, str]] = []
            for fd in normalized_facets:
                c_name_key = str(fd.get("person_name") or fd.get("person_uid") or "-").strip().casefold()
                c_season = str(fd.get("season") or "").strip()
                norm_code = normalize_coach_role_code(
                    fd.get("league_listed_role") or fd.get("club_appointed_role") or fd.get("gameday_acting_role")
                )
                bkey = (organization_id, c_season, c_name_key, norm_code)
                if bkey not in staff_buckets:
                    staff_buckets[bkey] = []
                    staff_order.append(bkey)
                staff_buckets[bkey].append(fd)

            def _facet_rank(item: Mapping[str, Any]) -> tuple[int, int, int]:
                has_disc = 1 if item.get("has_institutional_discrepancy") else 0
                has_uid = 1 if str(item.get("person_uid") or "").strip().startswith("PERS-") else 0
                filled = sum(
                    1
                    for k in ("league_listed_role", "club_appointed_role", "gameday_acting_role", "discrepancy_explanation")
                    if _non_empty_facet_val(item.get(k))
                )
                return (has_disc, filled, has_uid)

            for bkey in staff_order:
                grp = staff_buckets[bkey]
                distinct_uids = {
                    str(x.get("person_uid") or "").strip()
                    for x in grp
                    if str(x.get("person_uid") or "").strip().startswith("PERS-")
                }
                if len(distinct_uids) > 1:
                    by_u: Dict[str, List[Dict[str, Any]]] = {}
                    for x in grp:
                        by_u.setdefault(str(x.get("person_uid") or "").strip(), []).append(x)
                    for sub in by_u.values():
                        deduped_facets.append(sorted(sub, key=_facet_rank, reverse=True)[0])
                else:
                    ranked_grp = sorted(grp, key=_facet_rank, reverse=True)
                    winner = dict(ranked_grp[0])
                    for other in ranked_grp[1:]:
                        for rk in ("person_uid", "league_listed_role", "club_appointed_role", "gameday_acting_role", "discrepancy_code", "discrepancy_explanation"):
                            if not _non_empty_facet_val(winner.get(rk)) and _non_empty_facet_val(other.get(rk)):
                                winner[rk] = other[rk]
                        if other.get("has_institutional_discrepancy"):
                            winner["has_institutional_discrepancy"] = True
                    deduped_facets.append(winner)

            # Second pass: coalesce complementary institutional facets (e.g. league_listed_role
            # from team_staff_snapshots + club_appointed_role/discrepancy from pilot context)
            # for the same (org, season, coach) when UIDs and non-empty roles do not conflict.
            merged_comp: List[Dict[str, Any]] = []
            for item in deduped_facets:
                i_uid = str(item.get("person_uid") or "").strip()
                i_name = str(item.get("person_name") or item.get("person_uid") or "-").strip().casefold()
                i_season = str(item.get("season") or "").strip()
                matched = False
                for existing in merged_comp:
                    e_uid = str(existing.get("person_uid") or "").strip()
                    e_name = str(existing.get("person_name") or existing.get("person_uid") or "-").strip().casefold()
                    e_season = str(existing.get("season") or "").strip()
                    if (e_season, e_name) != (i_season, i_name):
                        continue
                    if (
                        e_uid.startswith("PERS-")
                        and i_uid.startswith("PERS-")
                        and e_uid != i_uid
                    ):
                        continue
                    el = normalize_coach_role_code(existing.get("league_listed_role")) if _non_empty_facet_val(existing.get("league_listed_role")) else ""
                    il = normalize_coach_role_code(item.get("league_listed_role")) if _non_empty_facet_val(item.get("league_listed_role")) else ""
                    ec = normalize_coach_role_code(existing.get("club_appointed_role")) if _non_empty_facet_val(existing.get("club_appointed_role")) else ""
                    ic = normalize_coach_role_code(item.get("club_appointed_role")) if _non_empty_facet_val(item.get("club_appointed_role")) else ""
                    if (el and il and el != il) or (ec and ic and ec != ic):
                        continue
                    for rk in (
                        "person_uid",
                        "league_listed_role",
                        "club_appointed_role",
                        "gameday_acting_role",
                        "discrepancy_code",
                        "discrepancy_explanation",
                    ):
                        if not _non_empty_facet_val(existing.get(rk)) and _non_empty_facet_val(item.get(rk)):
                            existing[rk] = item[rk]
                    if item.get("has_institutional_discrepancy"):
                        existing["has_institutional_discrepancy"] = True
                    matched = True
                    break
                if not matched:
                    merged_comp.append(dict(item))
            deduped_facets = merged_comp

        staff_seasons_present = sorted(
            {str(fd.get("season") or "").strip() for fd in deduped_facets if str(fd.get("season") or "").strip()}
        )
        active_staff_season = to_season if to_season in staff_seasons_present else (
            staff_seasons_present[-1] if staff_seasons_present else to_season
        )
        current_staff_facets = [
            fd for fd in deduped_facets
            if str(fd.get("season") or "").strip() in ("", active_staff_season)
        ]
        historical_staff_by_season: Dict[str, List[Dict[str, Any]]] = {}
        for fd in deduped_facets:
            cs = str(fd.get("season") or "").strip()
            if cs and cs != active_staff_season:
                historical_staff_by_season.setdefault(cs, []).append(fd)

        # --- Top Core Area: Latest Season Roster + Current Staff + Offseason Diff + Stories + Social ---
        _latest_roster_refs = _register_section_refs(
            [*roster_by_season[to_season]["domestic"], *roster_by_season[to_season]["foreign"]],
            default_label=f"CBA 官方 {to_season} 赛季 {current_team_name} 球员注册公示",
        )
        lines.extend(["", f"## {to_season} 最新阵容"])
        if _latest_roster_refs:
            lines.append(f"来源：CBA 官方赛季注册公示与阶段外援名单{_latest_roster_refs}。")
        else:
            lines.append("来源：当前快照未附带可核验原件链接（待补充核验）。")
        _append_season_roster_tables(to_season, include_bio=True)

        # --- Recent Match Results (last 5 FINAL matches for this club) ---
        if match_results:
            club_final_matches = [
                dict(mr)
                for mr in match_results
                if isinstance(mr, Mapping)
                and str(mr.get("status") or "").strip().upper() == "FINAL"
                and (not str(mr.get("season") or "").strip() or str(mr.get("season") or "").strip() == str(to_season).strip())
                and (
                    str(mr.get("home_org_id") or "").strip() == organization_id
                    or str(mr.get("away_org_id") or "").strip() == organization_id
                )
            ]
            club_final_matches.sort(key=lambda r: (str(r.get("game_date") or ""), str(r.get("game_id") or "")), reverse=True)
            recent_5_matches = club_final_matches[:5]
            if recent_5_matches:
                from .game_analytics import compute_club_recent_form
                from .game_stats import compute_match_key_players

                form_info = compute_club_recent_form(
                    organization_id,
                    to_season,
                    match_results,
                    game_logs or (),
                    organizations=organizations,
                )
                _m_refs = _register_section_refs(
                    recent_5_matches,
                    default_label=f"CBA 官方 {current_team_name} 当季近期赛果记录",
                )
                lines.extend([
                    "",
                    "## 当季近期赛果（近 5 场）",
                    f"走势摘要：**近 5 场 {form_info['last_5_record']}** ｜ 当前：**{form_info['streak_label']}**",
                    (
                        f"来源：CBA 官方赛事赛果记录{_m_refs}。"
                        if _m_refs
                        else "来源：当前快照未附带可核验原件链接（待补充核验）。"
                    ),
                    "| 日期 | 轮次 | 主客 | 对手 | 比分 | 胜负 | 本队最佳球员 |",
                    "| --- | --- | --- | --- | --- | --- | --- |",
                ])
                _r5_gids = {str(m.get("game_id") or "").strip() for m in recent_5_matches if m.get("game_id")}
                _r5_logs_by_gid: Dict[str, List[Mapping[str, Any]]] = {}
                for _gl5 in game_logs or ():
                    if isinstance(_gl5, Mapping) and str(_gl5.get("game_id") or "").strip() in _r5_gids:
                        _r5_logs_by_gid.setdefault(str(_gl5.get("game_id")).strip(), []).append(_gl5)
                for mr in recent_5_matches:
                    is_home = str(mr.get("home_org_id") or "").strip() == organization_id
                    ha = "主" if is_home else "客"
                    opp_oid = str(mr.get("away_org_id") if is_home else mr.get("home_org_id") or "").strip()
                    opp_cand = _reg_b1.get_candidate(opp_oid) if opp_oid else None
                    opp_name = opp_cand.canonical_name if opp_cand else str(mr.get("away_team") if is_home else mr.get("home_team") or "—")
                    hs = mr.get("home_score")
                    aws = mr.get("away_score")
                    score_txt = f"{hs}-{aws}" if hs is not None and aws is not None else "—"
                    if isinstance(hs, int) and isinstance(aws, int):
                        won = (hs > aws) if is_home else (aws > hs)
                        wl = "胜" if won else ("负" if hs != aws else "平")
                    else:
                        wl = "—"
                    kp = compute_match_key_players(
                        mr,
                        _r5_logs_by_gid.get(str(mr.get("game_id") or "").strip(), ()),
                        top_k=1,
                        organizations=organizations,
                    )
                    team_kp = kp["home"] if is_home else kp["away"]
                    if team_kp:
                        bp = team_kp[0]
                        best_txt = f"{bp.get('player_name') or '—'} {bp.get('points')}分{bp.get('assists')}助"
                    else:
                        best_txt = "暂无技术统计"
                    lines.append(
                        f"| {mr.get('game_date') or '—'} | {mr.get('round_label') or '—'} | {ha} | {opp_name} | {score_txt} | {wl} | {best_txt} |"
                    )

        # --- Name History & Sponsor Evolution Dual Tables (Club Wiki 2.0) ---
        _standings_team_spans: List[Tuple[str, str, str]] = []
        _standings_ev_rows: List[Mapping[str, Any]] = []
        _unsourced_standings_seen = False
        for _sr in club_standings_chrono:
            _ss = str(_sr.get("season") or "").strip()
            _stm = str(_sr.get("season_team_name") or _sr.get("team_name") or "").strip()
            if _ss and _stm:
                if _has_verifiable_standing_evidence(_sr):
                    if _standings_team_spans and _standings_team_spans[-1][2] == _stm:
                        _prev_s, _, _ = _standings_team_spans[-1]
                        _standings_team_spans[-1] = (_prev_s, _ss, _stm)
                    else:
                        _standings_team_spans.append((_ss, _ss, _stm))
                    _standings_ev_rows.append(_sr)
                else:
                    _unsourced_standings_seen = True

        if (_spec_b1 is not None and (_spec_b1.name_history or _spec_b1.sponsors)) or _standings_team_spans or _unsourced_standings_seen:
            _hist_refs = _register_section_refs(
                _standings_ev_rows,
                default_label=f"CBA 官方 {current_team_name} 球队档案与参赛队名沿革",
            )
            lines.extend(["", "## 球队名称与冠名沿革"])
            if _hist_refs:
                lines.append(f"来源：CBA 官方球队档案与赛季注册/战绩统计{_hist_refs}。")
            elif _unsourced_standings_seen:
                lines.append("来源：当前快照战绩记录缺乏可核验原件（sha256/url），缺证沿革按规范列为未知/待核实，不以官网首页兜底。")
            else:
                lines.append("来源：CBA 俱乐部静态名录档案（待补充逐条原件引用）。")
            if _standings_team_spans:
                lines.extend([
                    "",
                    "### 历年 CBA 官方参赛队名沿革",
                    "| 赛季区间 | 官方参赛队名 |",
                    "| --- | --- |",
                ])
                for _s_start, _s_end, _s_tm in _standings_team_spans:
                    _span_lbl = _s_start if _s_start == _s_end else f"{_s_start} ～ {_s_end}"
                    lines.append(f"| {_span_lbl} | {_s_tm} |")
            if _spec_b1 is not None and _spec_b1.name_history:
                lines.extend([
                    "",
                    "### 俱乐部主体与主场沿革",
                    "| 时期 | 主体名称 | 主场城市 | 沿革说明 |",
                    "| --- | --- | --- | --- |",
                ])
                for era, nh_name, nh_city, nh_note in _spec_b1.name_history:
                    lines.append(f"| {era} | {nh_name} | {nh_city} | {nh_note} |")
            if _spec_b1 is not None and _spec_b1.sponsors:
                lines.extend([
                    "",
                    "### 历年联赛商业冠名",
                    "| 冠名名称 | 起始年份 | 截止年份 |",
                    "| --- | --- | --- |",
                ])
                for sp_name, sp_start, sp_end in _spec_b1.sponsors:
                    end_disp = "至今" if (sp_end is None or sp_end >= 2028) else str(sp_end)
                    lines.append(f"| {sp_name} | {sp_start or '—'} | {end_disp} |")

        # --- Objective Notable / Long-Serving Players ---
        notable_rows: List[Tuple[int, int, str, str]] = []
        notable_stat_sources: List[Mapping[str, Any]] = []
        if career_stats or isinstance(person_registry, Mapping):
            stats_by_person: Dict[str, Dict[str, Any]] = {}
            for st in career_stats or ():
                if not isinstance(st, Mapping):
                    continue
                phase = str(st.get("phase") or "REGULAR").strip().upper()
                if phase not in ("", "REGULAR", "REGULAR_SEASON"):
                    continue
                st_tok = str(st.get("organization_id") or st.get("club") or "").strip()
                res_st = _reg_b1.resolve_strict(st_tok, season=str(st.get("season") or "") or None) if st_tok else None
                st_oid = res_st.organization_id if (res_st and res_st.is_resolved) else st_tok
                if st_oid != organization_id and _norm_token(st_tok) not in club_tokens:
                    continue
                p_uid = str(st.get("person_uid") or "").strip()
                p_nm = str(st.get("player_name") or p_uid).strip()
                if not p_uid and not p_nm:
                    continue
                if st.get("source_url") or st.get("raw_sha256"):
                    notable_stat_sources.append(st)
                key_p = p_uid or p_nm
                bucket = stats_by_person.setdefault(key_p, {"name": p_nm, "seasons": set(), "games": 0})
                if st.get("season"):
                    bucket["seasons"].add(str(st["season"]).strip())
                gp = st.get("games_played")
                if isinstance(gp, (int, float)) and not isinstance(gp, bool):
                    bucket["games"] += int(gp)
            for key_p, bucket in stats_by_person.items():
                n_seasons = len(bucket["seasons"])
                n_games = bucket["games"]
                if n_seasons >= 5 or n_games >= 150:
                    basis = f"代表本队出战 {n_seasons} 季 / {n_games} 场"
                    notable_rows.append((n_seasons, n_games, bucket["name"], basis))
        if notable_rows:
            notable_rows.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
            _notable_refs = _register_section_refs(
                notable_stat_sources,
                default_label=f"CBA 官方常规赛技术统计（{current_team_name} 长期效力人物汇总）",
            )
            _notable_src_line = (
                f"注：以下由系统基于库内已收录 CBA 常规赛官方技术统计自动汇总（筛选条件：代表本队常规赛出战 ≥ 5 个赛季或 ≥ 150 场；不含季后赛，统计范围受当前入库赛季约束）{_notable_refs}。"
                if _notable_refs
                else "注：以下由系统基于库内已收录 CBA 常规赛官方技术统计自动汇总（筛选条件：代表本队常规赛出战 ≥ 5 个赛季或 ≥ 150 场；不含季后赛；当前快照未附带可核验原件链接，待补充核验）。"
            )
            lines.extend([
                "",
                "## 队史长期效力与代表性在档人物",
                _notable_src_line,
            ])
            for _, _, n_name, basis in notable_rows[:25]:
                n_disp = _sanitize_public_free_text(n_name, fallback="-") if is_public else n_name
                lines.append(f"- {n_disp}：{basis}")

        # --- Optional Season Standings Slot (render ONLY when data exists) ---
        if club_standings:
            def _first_not_none(*vals: Any) -> Any:
                for v in vals:
                    if v is not None and v != "":
                        return v
                return None

            def _resolve_opp_name(opp_oid: Any, opp_fallback: Any = None) -> str:
                raw_oid = str(opp_oid or "").strip()
                if raw_oid:
                    cand = _reg_b1.get_candidate(raw_oid)
                    if cand is not None:
                        return cand.canonical_name
                fb = str(opp_fallback or "").strip()
                if fb and not fb.startswith("ORG-CBA-"):
                    return fb
                return ""

            def _format_playoff_finish(sr: Mapping[str, Any], po_nested: Mapping[str, Any]) -> str:
                code = str(_first_not_none(sr.get("playoff_finish_code"), po_nested.get("finish_code")) or "").strip().upper()
                po_base = str(_first_not_none(sr.get("playoff_finish"), sr.get("playoff_result"), po_nested.get("finish")) or "—").strip()
                series = str(_first_not_none(sr.get("finals_series_record"), po_nested.get("finals_series_record")) or "").strip()
                opp_oid = _first_not_none(sr.get("finals_opponent_org_id"), po_nested.get("finals_opponent_org_id"))
                opp_name = _resolve_opp_name(opp_oid, _first_not_none(sr.get("finals_opponent_name"), po_nested.get("finals_opponent_name")))
                if series and "-" in series:
                    parts = [p.strip() for p in series.split("-", 1)]
                    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                        a_s, b_s = parts
                        if code == "CHAMPION":
                            opp_txt = f"胜{opp_name}" if opp_name else "胜对手"
                            return f"总冠军（{a_s}–{b_s} {opp_txt}）"
                        if code == "RUNNER_UP":
                            opp_txt = f"负{opp_name}" if opp_name else "负对手"
                            return f"亚军（{b_s}–{a_s} {opp_txt}）"
                return po_base

            club_standings.sort(key=lambda x: str(x.get("season") or ""), reverse=True)
            _standings_refs = _register_section_refs(
                club_standings,
                default_label=f"CBA 官方历年赛季战绩统计（{current_team_name}）",
            )
            lines.extend([
                "",
                "## 历年成绩",
                (
                    f"来源：CBA 官方赛季战绩与季后赛记录{_standings_refs}。"
                    if _standings_refs
                    else "来源：当前快照未附带可核验原件链接（待补充核验）。"
                ),
                "| 赛季 | 参赛队名 | 胜 | 负 | 胜率 | 排名 | 季后赛成绩 |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ])
            for sr in club_standings:
                reg_nested = sr.get("regular_season") if isinstance(sr.get("regular_season"), Mapping) else {}
                po_nested = sr.get("playoffs") if isinstance(sr.get("playoffs"), Mapping) else {}
                team_v = str(_first_not_none(sr.get("season_team_name"), sr.get("team_name"), sr.get("canonical_club_name")) or "—").strip()
                wins_v = _first_not_none(sr.get("reg_wins"), sr.get("wins"), reg_nested.get("wins"))
                losses_v = _first_not_none(sr.get("reg_losses"), sr.get("losses"), reg_nested.get("losses"))
                win_rate_v = _first_not_none(sr.get("reg_win_rate"), sr.get("win_rate"), reg_nested.get("win_rate"))
                if win_rate_v is None and isinstance(wins_v, int) and isinstance(losses_v, int) and (wins_v + losses_v) > 0:
                    win_rate_v = f"{(wins_v / (wins_v + losses_v)) * 100:.1f}%"
                rank_v = _first_not_none(sr.get("reg_rank"), sr.get("rank"), reg_nested.get("rank"))
                po_disp = _format_playoff_finish(sr, po_nested)
                if is_public:
                    team_v = _sanitize_public_free_text(team_v, fallback="—")
                    po_disp = _sanitize_public_free_text(po_disp, fallback="—")
                lines.append(
                    f"| {sr.get('season') or '—'} | {team_v} | {wins_v if wins_v is not None else '—'} | "
                    f"{losses_v if losses_v is not None else '—'} | {win_rate_v or '—'} | "
                    f"{rank_v if rank_v is not None else '—'} | {po_disp} |"
                )

        # --- Optional Club Honors & Official Awards Slot (render ONLY when data exists; Unknown != 0) ---
        if _championships_list or _awards_list or _retired_list:
            _honor_ev_items: List[Mapping[str, Any]] = [
                *[x for x in _championships_list if isinstance(x, Mapping)],
                *[x for x in _awards_list if isinstance(x, Mapping)],
                *[x for x in _retired_list if isinstance(x, Mapping)],
            ]
            if isinstance(_club_honor_entry, Mapping):
                _honor_ev_items.append(_club_honor_entry)
            _honor_refs = _register_section_refs(
                _honor_ev_items,
                default_label=f"CBA 官方队史荣誉与官方奖项记录（{current_team_name}）",
            )
            lines.extend([
                "",
                "## 队史荣誉与官方奖项",
                (
                    f"来源：CBA 官方队史荣誉与奖项记录{_honor_refs}。"
                    if _honor_refs
                    else "来源：当前快照未附带可核验原件链接（待补充核验）。"
                ),
            ])
            if _championships_list:
                lines.extend([
                    "",
                    "### CBA 总冠军记录",
                    "| 赛季 | 夺冠队名 | 总决赛比分 | 亚军对手 | 总决赛MVP |",
                    "| --- | --- | --- | --- | --- |",
                ])
                for ch in sorted(_championships_list, key=lambda x: str(x.get("season") or ""), reverse=True):
                    if not isinstance(ch, Mapping):
                        continue
                    c_ss = str(ch.get("season") or "—")
                    c_tm = str(ch.get("season_team_name") or club_name)
                    c_rec = str(ch.get("finals_series_record") or "—").replace("-", "–")
                    r_oid = str(ch.get("runner_up_org_id") or "").strip()
                    r_cand = _reg_b1.get_candidate(r_oid) if r_oid else None
                    c_opp = r_cand.canonical_name if r_cand else str(ch.get("runner_up_team_name") or "—")
                    c_mvp = str(ch.get("finals_mvp") or "—")
                    if is_public:
                        c_tm = _sanitize_public_free_text(c_tm, fallback="—")
                        c_opp = _sanitize_public_free_text(c_opp, fallback="—")
                        c_mvp = _sanitize_public_free_text(c_mvp, fallback="—")
                    lines.append(f"| {c_ss} | {c_tm} | {c_rec} | {c_opp} | {c_mvp} |")
            if _awards_list:
                lines.extend([
                    "",
                    "### 联赛官方个人奖项",
                    "| 赛季 | 奖项 | 获奖人 | 所属队名 |",
                    "| --- | --- | --- | --- |",
                ])
                for aw in sorted(_awards_list, key=lambda x: str(x.get("season") or ""), reverse=True):
                    if not isinstance(aw, Mapping):
                        continue
                    a_ss = str(aw.get("season") or "—")
                    a_nm = str(aw.get("award_name") or aw.get("award_key") or "—")
                    a_pl = str(aw.get("player_name") or "—")
                    a_tm = str(aw.get("team_name") or club_name)
                    if is_public:
                        a_nm = _sanitize_public_free_text(a_nm, fallback="—")
                        a_pl = _sanitize_public_free_text(a_pl, fallback="—")
                        a_tm = _sanitize_public_free_text(a_tm, fallback="—")
                    lines.append(f"| {a_ss} | {a_nm} | {a_pl} | {a_tm} |")
        _rj_refs = _register_section_refs(_retired_list, default_label=f"{club_name} 退役球衣官方公告") if _retired_list else ""
        lines.extend(["", "## 退役球衣"])
        if _retired_list:
            lines.extend([
                f"来源：官方公告{_rj_refs}。" if _rj_refs else "来源：官方公告。",
                "| 球衣号码 | 球员 | 备注 |",
                "| --- | --- | --- |",
            ])
            for rj in _retired_list:
                if not isinstance(rj, Mapping):
                    continue
                lines.append(f"| {rj.get('jersey_number') or '—'} | {rj.get('player_name') or '—'} | {rj.get('note') or '—'} |")
        else:
            lines.append("暂未收录官方出处。")

        _hhc_refs = _register_section_refs(_hist_coaches_list, default_label=f"{club_name} 历任主教练官方档案") if _hist_coaches_list else ""
        lines.extend(["", "## 历任主教练"])
        if _hist_coaches_list:
            lines.extend([
                f"来源：官方档案{_hhc_refs}。" if _hhc_refs else "来源：官方档案。",
                "| 任期 | 主教练 | 职务 |",
                "| --- | --- | --- |",
            ])
            for hhc in _hist_coaches_list:
                if not isinstance(hhc, Mapping):
                    continue
                t_span = f"{hhc.get('tenure_season_start') or '—'} ~ {hhc.get('tenure_season_end') or '—'}"
                r_code = str(hhc.get("role_code") or "HEAD_COACH").strip().upper()
                r_zh = {"HEAD_COACH": "主教练", "ACTING_HEAD_COACH": "代理主教练", "ASSISTANT_COACH": "助理教练"}.get(r_code, "主教练")
                lines.append(f"| {t_span} | {hhc.get('coach_name') or '—'} | {r_zh} |")
        else:
            lines.append("暂未收录官方出处。")

        if current_staff_facets:
            _staff_refs = _register_section_refs(
                current_staff_facets,
                default_label=f"CBA 官方注册与俱乐部教练组公示（{current_team_name}）",
            )
            lines.extend([
                "",
                "## 教练组与治理角色",
                (
                    f"来源：官方注册名单与俱乐部公告{_staff_refs}。"
                    if _staff_refs
                    else "来源：当前快照未附带可核验原件链接（待补充核验）。"
                ),
            ])
            _render_staff_facet_lines(current_staff_facets)

        lines.extend([
            "",
            "## 休赛期阵容变动",
            f"- 对比周期：{from_season} -> {to_season}",
            f"- 留队球员（含留用外援）（{len(retained_players)}）：{'、'.join(retained_players) if retained_players else '无'}",
            f"- 新援与青训上调（{len(joined_players)}）：{'、'.join(joined_players) if joined_players else '无'}",
            f"- 退役转任本队教练（{len(retired_to_coach_players)}）：{'、'.join(retired_to_coach_players) if retired_to_coach_players else '无'}",
            f"- 离队/转会球员（{len(departed_players)}）：{'、'.join(departed_players) if departed_players else '无'}",
            f"- 25-26 阶段性注册/出场外援（{len(staged_foreign_players)}）：{'、'.join(staged_foreign_players) if staged_foreign_players else '无'}",
        ])

        if projected_stories:
            lines.extend(["", "## 球队故事与关键事件"])
            for st in projected_stories:
                st_season = str(st.get("occurred_season") or "-")
                st_title = str(st.get("title") or "-")
                raw_sum = str(st.get("summary") or st.get("public_perspective_summary") or "-").strip()
                if is_public:
                    st_title = _sanitize_public_free_text(st_title, fallback="-")
                    st_sum = _sanitize_public_free_text(raw_sum, fallback="-")
                else:
                    st_sum = raw_sum or "-"
                c_src = st.get("canonical_source")
                ref_s = ""
                if isinstance(c_src, Mapping):
                    idx = cit_reg.register(
                        label=str(c_src.get("title") or c_src.get("label") or st_title),
                        url=str(c_src.get("url") or "") or None,
                        source_kind=str(c_src.get("source_kind") or "") or None,
                        published_at=str(c_src.get("published_at") or "") or None,
                        publisher=str(c_src.get("publisher") or "") or None,
                        source_id=str(c_src.get("source_id") or "") or None,
                    )
                    if idx is not None:
                        ref_s = cit_reg.format_ref(idx)
                lines.append(f"- [{st_season}] {st_title}：{st_sum}{ref_s}")
                if not is_public and st.get("internal_verbatim_or_note"):
                    lines.append(f"  * 内部摘录：{st['internal_verbatim_or_note']}")

        if org_social and (org_social.get("accounts") or org_social.get("posts")):
            lines.extend(["", "## 官方社交媒体"])
            for acc in org_social.get("accounts") or ():
                plat = str(acc.get("platform") or "").strip()
                handle = str(acc.get("account_handle_or_id") or "").strip()
                url = str(acc.get("clean_profile_url") or "").strip()
                raw_badge = str(acc.get("verification_badge") or "").strip()
                badge = raw_badge or (
                    "官方蓝V认证"
                    if str(acc.get("operator_type") or "").strip().upper() == "CLUB_OFFICIAL_BLUE_V"
                    else ""
                )
                label = f"{plat} `{handle}`" if handle else plat
                if badge:
                    label += f"（{badge}）"
                if url:
                    lines.append(f"- {label}：[{url}]({url})")
                else:
                    lines.append(f"- {label}")
            for post in org_social.get("posts") or ():
                p_date = str(post.get("published_at") or "-")
                p_url = str(post.get("clean_post_url") or "").strip()
                p_sum = str(post.get("summary_or_quote") or "-").strip()
                if is_public:
                    p_sum = _sanitize_public_free_text(p_sum, fallback="-")
                ep_tag = str(post.get("epistemic_tag") or "[俱乐部官方蓝V · CLUB_OFFICIAL]")
                link_part = f"（[原动态]({p_url})）" if p_url else ""
                lines.append(f"- [{p_date}] {ep_tag} {p_sum}{link_part}")

        # --- Bottom Historical Reference Area: Reverse Chronological Order ---
        historical_seasons = list(reversed(season_list[:-1]))
        extra_hist_staff_seasons = sorted(
            [s for s in historical_staff_by_season if s not in historical_seasons],
            reverse=True,
        )
        if historical_seasons or extra_hist_staff_seasons:
            lines.extend(["", "## 跨赛季阵容名单（历史赛季档案 · 倒序）"])
            for s in historical_seasons:
                _append_season_roster_tables(s)
                if historical_staff_by_season.get(s):
                    lines.extend(["", f"### {s} 历史教练组与治理角色"])
                    _render_staff_facet_lines(historical_staff_by_season[s])
            for s in extra_hist_staff_seasons:
                lines.extend(["", f"### {s} 历史教练组与治理角色"])
                _render_staff_facet_lines(historical_staff_by_season[s])

        lines.extend(["", "## 外部链接"])
        cba_tid = str(org.get("cba_team_id") or "").strip()
        if cba_tid:
            lines.append(f"- CBA 官网球队主页：https://www.cbaleague.com/data/#/team?teamId={cba_tid}")
        else:
            lines.append("- CBA 联赛官网：https://www.cbaleague.com/")
        if org_social and org_social.get("accounts"):
            for acc in org_social["accounts"]:
                plat = str(acc.get("platform") or "").strip()
                handle = str(acc.get("account_handle_or_id") or "").strip()
                url = str(acc.get("clean_profile_url") or "").strip()
                if url:
                    lines.append(f"- {plat}（{handle or club_name}）：[{url}]({url})")

        ref_md = cit_reg.render_markdown_references(heading="## 参考资料")
        if ref_md:
            lines.extend(["", ref_md])

        lines.extend([
            "",
            '<details class="audit-drawer">',
            "<summary>数据审计与观测边界</summary>",
            "",
            f"- 俱乐部：{club_name}" if is_public else f"- Organization ID: {organization_id}",
            f"- 观测截止：{observed_until or '待核实'}" if is_public else f"- observed_until: {observed_until or 'UNKNOWN'}",
            f"- seasons_covered: {', '.join(season_list)}",
            *(["- Visibility: PUBLIC_SAFE"] if is_public else []),
            *(f"- {anote}" for anote in audit_notes_collected),
            "",
            "</details>",
        ])
    else:
        lines = [
            f"# 俱乐部全景卡｜{club_name}（{organization_id}）｜{seasons_label}｜CURRENT"
        ]
        if is_public:
            lines.append("- Visibility: PUBLIC_SAFE")
        lines.append("")

        lines.extend([
            "## Observation Horizon",
            f"- observed_until: {observed_until or 'UNKNOWN'}",
            f"- seasons_covered: {', '.join(season_list)}",
            "",
            "## Organization Profile",
            f"- Organization ID: {organization_id}",
            f"- Canonical Name: {club_name}",
            f"- Short Name: {short_name}",
            f"- League: {org['league']}",
        ])
        if org.get("city"):
            lines.append(f"- City: {org['city']}")

        lines.extend([
            "",
            f"## Multi-Season Roster ({', '.join(season_list)})",
        ])
        for s in season_list:
            dom_rows = roster_by_season[s]["domestic"]
            for_rows = roster_by_season[s]["foreign"]
            lines.extend([
                "",
                f"### {s} Domestic Roster",
            ])
            if dom_rows:
                lines.extend([
                    "| Player | Contract Category | Registration Status |",
                    "| --- | --- | --- |",
                ])
                for r in dom_rows:
                    p_disp = str(r.get("player") or r.get("player_name") or "-").strip()
                    cat = str(r.get("display_contract_category") or r.get("contract_category") or "未记录").strip() or "未记录"
                    reg_st = str(r.get("display_status") or r.get("registration_status_raw") or r.get("registration_status") or "未记录").strip() or "未记录"
                    if is_public:
                        p_disp = _sanitize_public_free_text(p_disp, fallback="-")
                        cat = _sanitize_public_free_text(cat, fallback="-")
                        reg_st = _sanitize_public_free_text(reg_st, fallback="-")
                    lines.append(f"| {p_disp} | {cat} | {reg_st} |")
            else:
                lines.append("- No domestic roster records observed in local snapshot.")

            if for_rows:
                lines.extend([
                    "",
                    f"### {s} Foreign Roster",
                    "| Player (ZH) | Player (EN) | Position | Jersey |",
                    "| --- | --- | --- | --- |",
                ])
                for r in for_rows:
                    p_zh = str(r.get("player_zh") or r.get("player_name") or "-").strip()
                    p_en = str(r.get("player_en") or r.get("player_name_en") or r.get("player") or "-").strip()
                    pos = str(r.get("position") or "-").strip()
                    jersey = str(r.get("jersey_number") or "-").strip()
                    if is_public:
                        p_zh = _sanitize_public_free_text(p_zh, fallback="-")
                        p_en = _sanitize_public_free_text(p_en, fallback="-")
                    lines.append(f"| {p_zh} | {p_en} | {pos} | {jersey} |")

        lines.extend([
            "",
            "## Coaching Staff (3-Facet Role Governance)",
        ])
        if normalized_facets:
            for fd in normalized_facets:
                c_name = str(fd.get("person_name") or fd.get("person_uid") or "-")
                c_season = str(fd.get("season") or "-")
                l_role = str(fd.get("league_listed_role") or "OBSERVED_EMPTY")
                c_role = str(fd.get("club_appointed_role") or "OBSERVED_EMPTY")
                g_role = str(fd.get("gameday_acting_role") or "OBSERVED_EMPTY")
                lines.append(
                    f"- {c_name} ({c_season}): "
                    f"league_listed_role={l_role} | "
                    f"club_appointed_role={c_role} | "
                    f"gameday_acting_role={g_role}"
                )
                if fd.get("has_institutional_discrepancy"):
                    d_code = str(fd.get("discrepancy_code") or "LEAGUE_VS_CLUB_ROLE_DISCREPANCY")
                    raw_expl = str(fd.get("discrepancy_explanation") or "").strip()
                    expl = (
                        _sanitize_public_free_text(raw_expl, fallback="-")
                        if is_public
                        else raw_expl
                    )
                    if expl and expl != "-":
                        lines.append(f"  * Discrepancy [{d_code}]: {expl}")
                    else:
                        lines.append(f"  * Discrepancy [{d_code}]")
        else:
            lines.append("- No coaching staff facets observed in local snapshot.")

        lines.extend([
            "",
            "## Organization Narrative & Story Timeline",
        ])
        if projected_stories:
            for st in projected_stories:
                st_season = str(st.get("occurred_season") or "-")
                st_title = str(st.get("title") or "-")
                raw_sum = str(
                    st.get("summary") or st.get("public_perspective_summary") or "-"
                ).strip()
                if is_public:
                    st_title = _sanitize_public_free_text(st_title, fallback="-")
                    st_sum = _sanitize_public_free_text(raw_sum, fallback="-")
                else:
                    st_sum = raw_sum or "-"
                lines.append(f"- [{st_season}] {st_title}: {st_sum}")
                if not is_public and st.get("internal_verbatim_or_note"):
                    lines.append(f"  * Internal Note: {st['internal_verbatim_or_note']}")
        else:
            lines.append("- No organization stories projected in local snapshot.")

    body_text = scrub_raw_drive_ids_for_consumer("\n".join(lines))
    markdown = body_text.rstrip() + "\n\nend_marker: true\n"

    if is_public:
        verify_public_safe_card_text(markdown)

    filename = club_card_consumer_filename(
        short_name or club_name,
        seasons_label,
        visibility=vis,
    )
    card_bytes = markdown.encode("utf-8")
    card_sha256 = hashlib.sha256(card_bytes).hexdigest()
    card_path_str: Optional[str] = None

    if output_dir is not None:
        out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        card_file = out_path / filename
        atomic(card_file, card_bytes)
        card_path_str = str(card_file)

    return {
        "status": "BUILT",
        "club_query": club_query.strip(),
        "organization_id": organization_id,
        "club_name": club_name,
        "short_name": short_name,
        "club_status": club_status,
        "seasons": season_list,
        "visibility": vis,
        "card_style": style,
        "observed_until": observed_until,
        "club_deck": club_deck,
        "club_infobox": club_infobox_rows,
        "championship_count": _champ_count,
        "roster_by_season": roster_by_season,
        "offseason_roster_changes": offseason_roster_changes,
        "all_roster_members": all_roster_members,
        "coaching_staff": normalized_facets,
        "projected_stories": projected_stories,
        "social_section": org_social,
        "citations": cit_reg.entries() if is_wiki_v241 else [],
        "filename": filename,
        "card_path": card_path_str,
        "card_sha256": card_sha256,
        "markdown": markdown,
        "drive_api_called": False,
        "network_called": False,
    }
