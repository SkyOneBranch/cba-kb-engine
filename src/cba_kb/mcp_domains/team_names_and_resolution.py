"""Authoritative multi-context CBA team_names, 4-tier entity resolution & assertion grading (REQ-282).

Extracted from ``analytics_and_packs.py`` (ENG-282-E0) and implements ``ENG-282-E2`` multi-context
team naming + homophone/club-scoped edit-distance-1 entity resolution with anti-ghost-dossier guards.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..club_registry import _levenshtein_1_or_more, _norm as _norm_club_token
from ..game_analytics import _metric_of, _parse_iso_ymd
from ..game_stats import build_team_org_resolver, resolve_team_org_id
from ..mcp_auth import AuthContext
from .availability_calculators import _PCT_METRICS

CORPORATE_NAME_BY_ORG: Dict[str, str] = {
    "ORG-CBA-GUANGDONG": "广东宏远",
    "ORG-CBA-SHENZHEN": "深圳新世纪",
    "ORG-CBA-LIAONING": "辽宁沈阳三生",
    "ORG-CBA-BEIJING": "北京首钢",
    "ORG-CBA-BEIKONG": "北京控股",
    "ORG-CBA-GUANGSHA": "浙江广厦",
    "ORG-CBA-ZHEJIANG": "浙江稠州",
    "ORG-CBA-SHANGHAI": "上海久事",
    "ORG-CBA-XINJIANG": "新疆广汇",
    "ORG-CBA-SHANDONG": "山东高速",
    "ORG-CBA-SHANXI": "山西国投",
    "ORG-CBA-JILIN": "吉林九台",
    "ORG-CBA-QINGDAO": "青岛国信海天",
    "ORG-CBA-GUANGZHOU": "广州龙狮",
    "ORG-CBA-JIANGSU": "江苏肯帝亚",
    "ORG-CBA-NANJING": "南京同曦",
    "ORG-CBA-FUJIAN": "福建浔兴",
    "ORG-CBA-TIANJIN": "天津荣钢",
    "ORG-CBA-SICHUAN": "四川锦城",
    "ORG-CBA-NINGBO": "宁波富邦",
    "ORG-CBA-BAYI": "八一富邦",
}

SHORT_TAG_BY_ORG: Dict[str, str] = {
    "ORG-CBA-GUANGDONG": "广东",
    "ORG-CBA-SHENZHEN": "深圳",
    "ORG-CBA-LIAONING": "辽宁",
    "ORG-CBA-BEIJING": "北京首钢",
    "ORG-CBA-BEIKONG": "北控",
    "ORG-CBA-GUANGSHA": "广厦",
    "ORG-CBA-ZHEJIANG": "浙江",
    "ORG-CBA-SHANGHAI": "上海",
    "ORG-CBA-XINJIANG": "新疆",
    "ORG-CBA-SHANDONG": "山东",
    "ORG-CBA-SHANXI": "山西",
    "ORG-CBA-JILIN": "吉林",
    "ORG-CBA-QINGDAO": "青岛",
    "ORG-CBA-GUANGZHOU": "广州",
    "ORG-CBA-JIANGSU": "江苏",
    "ORG-CBA-NANJING": "同曦",
    "ORG-CBA-FUJIAN": "福建",
    "ORG-CBA-TIANJIN": "天津",
    "ORG-CBA-SICHUAN": "四川",
    "ORG-CBA-NINGBO": "宁波",
    "ORG-CBA-BAYI": "八一",
}

_DISTINGUISHING_TOKENS_BY_ORG: Dict[str, Tuple[str, ...]] = {
    "ORG-CBA-GUANGDONG": ("广东", "宏远"),
    "ORG-CBA-SHENZHEN": ("深圳", "东莞", "新世纪"),
    "ORG-CBA-LIAONING": ("辽宁",),
    "ORG-CBA-BEIJING": ("北京", "首钢"),
    "ORG-CBA-BEIKONG": ("北控", "北京控股", "紫禁", "重庆"),
    "ORG-CBA-GUANGSHA": ("广厦",),
    "ORG-CBA-ZHEJIANG": ("稠州", "浙江稠州", "万马"),
    "ORG-CBA-SHANGHAI": ("上海",),
    "ORG-CBA-XINJIANG": ("新疆",),
    "ORG-CBA-SHANDONG": ("山东",),
    "ORG-CBA-SHANXI": ("山西",),
    "ORG-CBA-JILIN": ("吉林",),
    "ORG-CBA-QINGDAO": ("青岛",),
    "ORG-CBA-GUANGZHOU": ("广州", "佛山", "龙狮"),
    "ORG-CBA-JIANGSU": ("江苏", "肯帝亚", "南钢"),
    "ORG-CBA-NANJING": ("南京", "同曦"),
    "ORG-CBA-FUJIAN": ("福建",),
    "ORG-CBA-TIANJIN": ("天津",),
    "ORG-CBA-SICHUAN": ("四川",),
    "ORG-CBA-NINGBO": ("宁波",),
    "ORG-CBA-BAYI": ("八一",),
}


def _compare_op(observed: float, operator: str, target: float) -> Optional[bool]:
    op = str(operator or "").strip()
    if op == ">=":
        return observed >= target
    if op == ">":
        return observed > target
    if op == "<=":
        return observed <= target
    if op == "<":
        return observed < target
    if op in ("==", "="):
        return abs(observed - target) < 1e-6
    if op == "!=":
        return abs(observed - target) >= 1e-6
    return None


def _parse_target_number(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str) and raw.strip():
        try:
            val = float(raw.strip())
            return val if math.isfinite(val) else None
        except ValueError:
            return None
    return None


def build_team_names_context(
    dataset: Any,
    organization_id: Optional[str],
    *,
    season: Optional[str] = None,
    standings_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    match_team_fallback: Optional[str] = None,
    as_of_date: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Build Wire v3.4.0 5-key team_names context per (organization_id, season), respecting causal as_of_date."""
    oid = str(organization_id or "").strip().upper()
    if not oid:
        return None

    org_rec = (getattr(dataset, "by_org_id", {}) or {}).get(oid) if dataset is not None else None
    club_reg = getattr(dataset, "club_registry", None) if dataset is not None else None
    spec = club_reg.get_spec(oid) if club_reg is not None else None
    eff_standings = (
        standings_rows
        if standings_rows is not None
        else (getattr(dataset, "club_season_standings", ()) or ())
    )

    cp_doc = getattr(dataset, "operational_checkpoint", None) if dataset is not None else None
    default_season = str(cp_doc.get("target_season") or "").strip() if isinstance(cp_doc, Mapping) else ""
    req_season = str(season or "").strip()
    cutoff_ymd = str(as_of_date or "").strip()[:10]
    req_sea_is_span = bool(cutoff_ymd and len(req_season) == 9 and req_season[4] == "-" and req_season[:4].isdigit() and req_season[5:].isdigit())

    hist_best: Dict[str, Tuple[Tuple[str, int], str]] = {}
    corp_best: Dict[str, Tuple[Tuple[str, int], str]] = {}
    for idx_sr, sr in enumerate(eff_standings):
        if not isinstance(sr, Mapping):
            continue
        if str(sr.get("organization_id") or "").strip().upper() != oid:
            continue
        sr_as_of = str(sr.get("as_of_date") or sr.get("observed_until") or sr.get("snapshot_date") or "").strip()[:10]
        if cutoff_ymd and sr_as_of and sr_as_of > cutoff_ymd:
            continue
        sr_sea = str(sr.get("season") or "").strip()
        if req_sea_is_span and len(sr_sea) == 9 and sr_sea[4] == "-" and sr_sea[:4].isdigit() and sr_sea[5:].isdigit() and sr_sea > req_season:
            continue
        ord_key = (sr_as_of, idx_sr)
        st_nm = str(sr.get("season_team_name") or sr.get("team_name") or "").strip()
        cc_nm = str(sr.get("canonical_club_name") or "").strip()
        if sr_sea and st_nm and (sr_sea not in hist_best or ord_key >= hist_best[sr_sea][0]):
            hist_best[sr_sea] = (ord_key, st_nm)
        if sr_sea and cc_nm and (sr_sea not in corp_best or ord_key >= corp_best[sr_sea][0]):
            corp_best[sr_sea] = (ord_key, cc_nm)

    hist_names: Dict[str, str] = {k: v[1] for k, v in hist_best.items()}
    corp_from_standings: Dict[str, str] = {k: v[1] for k, v in corp_best.items()}

    historical_sorted = {k: hist_names[k] for k in sorted(hist_names.keys())}
    eff_season = req_season or default_season or (sorted(hist_names.keys())[-1] if hist_names else "")

    competition_name = ""
    if eff_season and eff_season in hist_names:
        competition_name = hist_names[eff_season]
    elif match_team_fallback and str(match_team_fallback).strip() and not str(match_team_fallback).strip().upper().startswith("ORG-"):
        competition_name = str(match_team_fallback).strip()
    elif spec is not None and eff_season and len(eff_season) >= 4 and eff_season[:4].isdigit():
        yr = int(eff_season[:4])
        scoped = [
            sp_nm
            for sp_nm, sy, ey in spec.sponsors
            if len(sp_nm) >= 3 and (sy is None or sy <= yr) and (ey is None or yr <= ey)
        ]
        if scoped:
            competition_name = scoped[-1]
    if not competition_name:
        if not req_season and historical_sorted:
            competition_name = list(historical_sorted.values())[-1]
        elif isinstance(org_rec, Mapping) and (org_rec.get("canonical_name") or org_rec.get("short_name")):
            competition_name = str(org_rec.get("canonical_name") or org_rec.get("short_name")).strip()
        elif spec is not None:
            competition_name = spec.canonical_name
        else:
            competition_name = oid

    short_tag = SHORT_TAG_BY_ORG.get(oid) or (
        str(org_rec.get("short_name") or "").strip() if isinstance(org_rec, Mapping) else ""
    ) or (spec.short_name if spec is not None else competition_name)

    default_corp = CORPORATE_NAME_BY_ORG.get(oid)
    raw_corp = corp_from_standings.get(eff_season) or (
        list(corp_from_standings.values())[-1] if corp_from_standings else ""
    )
    if raw_corp and raw_corp != competition_name:
        corporate_name = raw_corp
    elif default_corp:
        corporate_name = default_corp
    elif raw_corp:
        corporate_name = raw_corp
    elif spec is not None and spec.legal_names:
        corporate_name = spec.legal_names[0].replace("篮球俱乐部", "").replace("俱乐部", "")
    else:
        corporate_name = competition_name

    dist_tokens = _DISTINGUISHING_TOKENS_BY_ORG.get(oid, (short_tag,))
    has_distinguisher = any(tok and tok in competition_name for tok in dist_tokens)
    if not has_distinguisher and short_tag and short_tag not in competition_name:
        display_competition_name = f"{short_tag}（{competition_name}）"
    else:
        display_competition_name = competition_name

    return {
        "organization_id": oid,
        "season": eff_season or None,
        "competition_name": competition_name,
        "display_competition_name": display_competition_name,
        "corporate_name": corporate_name,
        "short_tag": short_tag,
        "historical_season_names": historical_sorted,
    }


def _person_associated_org_ids(dataset: Any, person: Mapping[str, Any], lookup: Mapping[str, str]) -> Set[str]:
    oids: Set[str] = set()
    uid = str(person.get("person_uid") or "").strip()
    for k in ("primary_organization_id", "organization_id", "current_organization_id", "last_registered_organization_id"):
        v = str(person.get(k) or "").strip()
        if v:
            r = resolve_team_org_id(v, resolver=lookup) or (v if v.startswith("ORG-") else None)
            if r:
                oids.add(r)
    for ck in ("current_club", "primary_club", "last_registered_club"):
        cv = str(person.get(ck) or "").strip()
        if cv:
            r = resolve_team_org_id(cv, resolver=lookup)
            if r:
                oids.add(r)
    for t in person.get("role_tenures") or ():
        if isinstance(t, Mapping):
            for tk in ("organization_id", "organization_name", "club"):
                tv = str(t.get(tk) or "").strip()
                if tv:
                    r = resolve_team_org_id(tv, resolver=lookup) or (tv if tv.startswith("ORG-") else None)
                    if r:
                        oids.add(r)
    if uid:
        for coll in (getattr(dataset, "roster_ledger", ()) or (), getattr(dataset, "master_rows", ()) or ()):
            for row in coll:
                if isinstance(row, Mapping) and str(row.get("person_uid") or row.get("player_uid") or "").strip() == uid:
                    rv = str(row.get("organization_id") or row.get("club") or row.get("club_official") or "").strip()
                    if rv:
                        r = resolve_team_org_id(rv, resolver=lookup) or (rv if rv.startswith("ORG-") else None)
                        if r:
                            oids.add(r)
    return oids


def _format_candidate_summary(dataset: Any, person: Mapping[str, Any], lookup: Mapping[str, str]) -> Dict[str, Any]:
    uid = str(person.get("person_uid") or "").strip()
    oid = str(person.get("primary_organization_id") or person.get("organization_id") or "").strip()
    if not oid:
        assoc = sorted(_person_associated_org_ids(dataset, person, lookup))
        oid = assoc[0] if assoc else ""
    org_rec = (getattr(dataset, "by_org_id", {}) or {}).get(oid) if oid else None
    org_nm = str(
        person.get("current_club")
        or ((org_rec.get("canonical_name") or org_rec.get("short_name")) if isinstance(org_rec, Mapping) else "")
        or oid
    ).strip()
    return {
        "entity_id": uid,
        "person_uid": uid,
        "canonical_name": str(person.get("canonical_name") or "").strip(),
        "organization_id": oid or None,
        "organization_name": org_nm or None,
        "club": org_nm,
    }


def resolve_analytics_person_with_meta(
    dataset: Any,
    *,
    person_uid: Optional[str] = None,
    name: Optional[str] = None,
    club_hint: Optional[str] = None,
) -> Tuple[Optional[str], Dict[str, Any]]:
    """4-tier person resolver: EXACT -> ALIAS -> PINYIN_HOMOPHONE -> CLUB_SCOPED_EDIT_DISTANCE_1."""
    lookup = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    hint_raw = str(club_hint or "").strip()
    hint_oid: Optional[str] = None
    if hint_raw:
        if hint_raw in (getattr(dataset, "by_org_id", {}) or {}):
            hint_oid = hint_raw
        else:
            reg_res = dataset.club_registry.resolve_search(hint_raw) if hasattr(dataset, "club_registry") else None
            if reg_res is not None and reg_res.is_resolved and reg_res.organization_id:
                hint_oid = reg_res.organization_id
            else:
                hint_oid = resolve_team_org_id(hint_raw, resolver=lookup)

    if person_uid and str(person_uid).strip():
        uid_s = str(person_uid).strip()
        p_obj = (getattr(dataset, "by_person_uid", {}) or {}).get(uid_s)
        if isinstance(p_obj, Mapping):
            csum = _format_candidate_summary(dataset, p_obj, lookup)
            return uid_s, {
                "mode": "EXACT",
                "queried_name": uid_s,
                "resolved_person_uid": uid_s,
                "resolved_name": csum["canonical_name"],
                "organization_id": csum["organization_id"],
                "organization_name": csum["organization_name"],
                "candidates": [],
            }
        return None, {
            "mode": "NOT_FOUND_REJECTED",
            "queried_name": uid_s,
            "resolved_person_uid": None,
            "resolved_name": None,
            "organization_id": hint_oid,
            "organization_name": None,
            "candidates": [],
        }

    q_raw = str(name or "").strip()
    q_norm = _norm_club_token(q_raw)
    if not q_norm:
        return None, {
            "mode": "NOT_FOUND_REJECTED",
            "queried_name": q_raw,
            "resolved_person_uid": None,
            "resolved_name": None,
            "organization_id": hint_oid,
            "organization_name": None,
            "candidates": [],
        }

    persons_pool = [
        p for p in (getattr(dataset, "persons", ()) or ())
        if isinstance(p, Mapping) and str(p.get("person_uid") or "").strip()
    ]

    def _narrow_by_club(cands: List[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
        if not hint_oid or len(cands) <= 1:
            return cands
        scoped = [p for p in cands if hint_oid in _person_associated_org_ids(dataset, p, lookup)]
        return scoped if scoped else cands

    def _finalize_tier(cands: List[Mapping[str, Any]], mode: str) -> Optional[Tuple[Optional[str], Dict[str, Any]]]:
        if not cands:
            return None
        dedup: List[Mapping[str, Any]] = []
        seen_u: Set[str] = set()
        for p in cands:
            u = str(p.get("person_uid") or "").strip()
            if u and u not in seen_u:
                seen_u.add(u)
                dedup.append(p)
        narrowed = _narrow_by_club(dedup)
        if len(narrowed) == 1:
            csum = _format_candidate_summary(dataset, narrowed[0], lookup)
            return csum["person_uid"], {
                "mode": mode,
                "queried_name": q_raw,
                "resolved_person_uid": csum["person_uid"],
                "resolved_name": csum["canonical_name"],
                "organization_id": csum["organization_id"],
                "organization_name": csum["organization_name"],
                "candidates": [],
            }
        return None, {
            "mode": "AMBIGUOUS_REJECTED",
            "queried_name": q_raw,
            "resolved_person_uid": None,
            "resolved_name": None,
            "organization_id": hint_oid,
            "organization_name": None,
            "candidates": [_format_candidate_summary(dataset, p, lookup) for p in narrowed],
        }

    exact_hits = [
        p for p in persons_pool
        if q_norm in (
            _norm_club_token(p.get("person_uid")),
            _norm_club_token(p.get("canonical_name")),
            _norm_club_token(p.get("english_name")),
        )
    ]
    res1 = _finalize_tier(exact_hits, "EXACT")
    if res1 is not None:
        return res1

    alias_hits = [
        p for p in persons_pool
        if any(_norm_club_token(a) == q_norm for a in (p.get("aliases") or ()) if a)
    ]
    res2 = _finalize_tier(alias_hits, "ALIAS")
    if res2 is not None:
        return res2

    homophone_hits: List[Mapping[str, Any]] = []
    by_uid = getattr(dataset, "_person_by_uid", None) or getattr(dataset, "by_person_uid", {}) or {}
    p_by_py = getattr(dataset, "_person_by_pinyin", {}) or {}
    p_by_ini = getattr(dataset, "_person_by_initials", {}) or {}
    if len(q_norm) >= 2 and q_norm.isascii():
        for u in (*p_by_py.get(q_norm, ()), *p_by_ini.get(q_norm, ())):
            if u in by_uid and not str(u).upper().startswith("PERS-GRASS-"):
                homophone_hits.append(by_uid[u])
    elif len(q_norm) >= 2 and not q_norm.isascii() and hasattr(dataset, "club_registry"):
        for py_cand in dataset.club_registry.derive_pinyin_candidates(q_raw):
            for u in p_by_py.get(py_cand, ()):
                if u in by_uid and not str(u).upper().startswith("PERS-GRASS-"):
                    cname_clean = _norm_club_token(by_uid[u].get("canonical_name"))
                    if not cname_clean or cname_clean.isascii() or len(cname_clean) == len(q_norm):
                        homophone_hits.append(by_uid[u])
    res3 = _finalize_tier(homophone_hits, "PINYIN_HOMOPHONE")
    if res3 is not None:
        return res3

    if hint_oid and len(q_norm) >= 2 and not q_norm.isascii():
        ed1_hits: List[Mapping[str, Any]] = []
        for p in persons_pool:
            uid_p = str(p.get("person_uid") or "").strip()
            if uid_p.upper().startswith("PERS-GRASS-"):
                continue
            if hint_oid not in _person_associated_org_ids(dataset, p, lookup):
                continue
            cname_n = _norm_club_token(p.get("canonical_name"))
            if len(cname_n) >= 2 and not cname_n.isascii() and _levenshtein_1_or_more(q_norm, cname_n) == 1:
                ed1_hits.append(p)
        res4 = _finalize_tier(ed1_hits, "CLUB_SCOPED_EDIT_DISTANCE_1")
        if res4 is not None:
            return res4

    return None, {
        "mode": "NOT_FOUND_REJECTED",
        "queried_name": q_raw,
        "resolved_person_uid": None,
        "resolved_name": None,
        "organization_id": hint_oid,
        "organization_name": None,
        "candidates": [],
    }


def resolve_assertions_for_dataset(dataset: Any, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
    """Deterministic post-baseline FINAL assertion grading (CONFIRMED / REFUTED / PENDING_GAMES / INCONCLUSIVE)."""
    assertions = args.get("assertions")
    if not isinstance(assertions, list):
        raise ValueError("ASSERTIONS_MUST_BE_LIST")
    tier = auth_context.effective_tier
    vis_logs = dataset._visible_game_logs(tier)
    lookup = build_team_org_resolver(dataset.organizations)

    final_matches: Dict[str, Mapping[str, Any]] = {}
    team_wl_all: Dict[str, List[int]] = {}
    team_wl_by_season: Dict[Tuple[str, str], List[int]] = {}
    for mr in dataset.match_results or ():
        if not isinstance(mr, Mapping):
            continue
        gid = str(mr.get("game_id") or "").strip()
        if not gid or str(mr.get("status") or "").strip().upper() != "FINAL":
            continue
        final_matches[gid] = mr
        h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
        a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
        hs, aws = mr.get("home_score"), mr.get("away_score")
        ms = str(mr.get("season") or "").strip()
        if h_o and a_o and isinstance(hs, (int, float)) and isinstance(aws, (int, float)) and hs != aws:
            for oid, won in ((h_o, hs > aws), (a_o, aws > hs)):
                team_wl_all.setdefault(oid, [0, 0])[0 if won else 1] += 1
                if ms:
                    team_wl_by_season.setdefault((ms, oid), [0, 0])[0 if won else 1] += 1

    def _team_win_pct(oid: Optional[str], season_val: Optional[str]) -> Optional[float]:
        if not oid:
            return None
        rec = team_wl_by_season.get((str(season_val).strip(), oid)) if season_val else None
        if not rec:
            rec = team_wl_all.get(oid)
        if not rec or (rec[0] + rec[1]) <= 0:
            return None
        return rec[0] / float(rec[0] + rec[1])

    def _opp_matches(opp_oid: Optional[str], opp_filter: str, season_val: Optional[str]) -> bool:
        fl = opp_filter.strip().lower()
        if not fl or fl == "all":
            return True
        if fl == "win_pct_gt_050":
            wp = _team_win_pct(opp_oid, season_val)
            return wp is not None and wp > 0.5
        if fl == "win_pct_lte_050":
            wp = _team_win_pct(opp_oid, season_val)
            return wp is not None and wp <= 0.5
        target_opp = resolve_team_org_id(opp_filter, resolver=lookup) or opp_filter.strip()
        return bool(opp_oid and opp_oid == target_opp)

    results: List[Dict[str, Any]] = []
    for idx, item in enumerate(assertions):
        if not isinstance(item, Mapping):
            continue
        aid = str(item.get("assertion_id") or f"assertion-{idx}").strip()
        entity_id = dataset._resolve_assertion_entity_id(item, lookup)
        metric = str(item.get("metric") or "").strip().lower()
        operator = str(item.get("operator") or ">=").strip()
        raw_target = item.get("target_value") if "target_value" in item else item.get("threshold")
        target_num = _parse_target_number(raw_target)
        season = item.get("season")
        opp_filter = str(item.get("opponent_filter") or "all").strip()
        baseline_gids = {str(g).strip() for g in (item.get("baseline_game_ids") or ()) if str(g).strip()}

        raw_wg = item.get("window_games")
        window_games: Optional[int] = None
        if raw_wg is not None and not isinstance(raw_wg, bool):
            try:
                wg_i = int(raw_wg)
                if wg_i > 0:
                    window_games = wg_i
            except (TypeError, ValueError):
                window_games = None
        min_games = max(1, int(item.get("min_games") or 1)) if window_games is None else window_games

        baseline_date = _parse_iso_ymd(item.get("baseline_date") or item.get("baseline_observed_until"))
        if not baseline_date and item.get("baseline_generation_id"):
            cl = getattr(dataset, "changes_ledger", {}) or {}
            if str(cl.get("prior_generation_id") or "") == str(item["baseline_generation_id"]):
                baseline_date = _parse_iso_ymd(cl.get("prior_observed_until"))

        if entity_id.startswith("ORG-"):
            post_matches: List[Tuple[Mapping[str, Any], bool]] = []
            for gid, mr in sorted(final_matches.items(), key=lambda kv: (str(kv[1].get("game_date") or ""), kv[0])):
                if gid in baseline_gids or (season and str(mr.get("season") or "").strip() != season):
                    continue
                gd = _parse_iso_ymd(mr.get("game_date"))
                if baseline_date and (not gd or gd <= baseline_date):
                    continue
                h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
                a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
                if h_o == entity_id and _opp_matches(a_o, opp_filter, season):
                    post_matches.append((mr, True))
                elif a_o == entity_id and _opp_matches(h_o, opp_filter, season):
                    post_matches.append((mr, False))
            eval_gids = [str(m.get("game_id") or "") for m, _ in post_matches]
            if len(eval_gids) < min_games:
                results.append({"assertion_id": aid, "status": "PENDING_GAMES", "observed_value": None, "evaluated_game_ids": eval_gids})
                continue
            if window_games is not None:
                post_matches = post_matches[:window_games]
                eval_gids = eval_gids[:window_games]

            obs: Optional[float] = None
            if metric == "wins":
                obs = float(sum(1 for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float)) and ((m["home_score"] > m["away_score"]) if ih else (m["away_score"] > m["home_score"]))))
            elif metric == "losses":
                obs = float(sum(1 for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float)) and ((m["home_score"] < m["away_score"]) if ih else (m["away_score"] < m["home_score"]))))
            elif metric == "points_for_avg":
                vals = [float(m["home_score"] if ih else m["away_score"]) for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float))]
                obs = round(sum(vals) / len(vals), 2) if vals else None
            elif metric in _PCT_METRICS:
                eval_set = set(eval_gids)
                t_logs = [
                    gl for gl in vis_logs
                    if str(gl.get("game_id") or "").strip() in eval_set
                    and not (gl.get("did_not_play") is True or str(gl.get("dnp_reason") or "").strip())
                    and resolve_team_org_id(gl.get("organization_id"), gl.get("team_name"), gl.get("club_name"), resolver=lookup) == entity_id
                ]
                if t_logs:
                    n_t = len(t_logs)
                    fga_v = [v for r in t_logs if (v := _metric_of(r, "field_goals_attempted")) is not None]
                    if metric == "ts_pct":
                        pts_v = [v for r in t_logs if (v := _metric_of(r, "points")) is not None]
                        fta_v = [v for r in t_logs if (v := _metric_of(r, "free_throws_attempted")) is not None]
                        if len(pts_v) == n_t and len(fga_v) == n_t and len(fta_v) == n_t:
                            denom = 2.0 * (sum(fga_v) + 0.44 * sum(fta_v))
                            obs = round(sum(pts_v) / denom, 4) if denom > 0 else None
                    elif metric == "efg_pct":
                        fgm_v = [v for r in t_logs if (v := _metric_of(r, "field_goals_made")) is not None]
                        fg3_v = [v for r in t_logs if (v := _metric_of(r, "three_point_made")) is not None]
                        if len(fgm_v) == n_t and len(fg3_v) == n_t and len(fga_v) == n_t and sum(fga_v) > 0:
                            obs = round((sum(fgm_v) + 0.5 * sum(fg3_v)) / sum(fga_v), 4)
        else:
            post_logs: List[Mapping[str, Any]] = []
            for gl in vis_logs:
                if str(gl.get("person_uid") or gl.get("player_uid") or "").strip() != entity_id:
                    continue
                if gl.get("did_not_play") is True or str(gl.get("dnp_reason") or "").strip():
                    continue
                row_status = str(gl.get("status") or gl.get("game_status") or "").strip().upper()
                if row_status and row_status != "FINAL":
                    continue
                if season and str(gl.get("season") or "").strip() != season:
                    continue
                gid = str(gl.get("game_id") or "").strip()
                if not gid or gid in baseline_gids or gid not in final_matches:
                    continue
                mr = final_matches[gid]
                gd = _parse_iso_ymd(mr.get("game_date")) or _parse_iso_ymd(gl.get("game_date"))
                if baseline_date and (not gd or gd <= baseline_date):
                    continue
                if opp_filter and opp_filter.lower() != "all":
                    h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
                    a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
                    p_org = resolve_team_org_id(gl.get("organization_id"), gl.get("team_name"), gl.get("club_name"), resolver=lookup)
                    opp_o = a_o if p_org == h_o else (h_o if p_org == a_o else resolve_team_org_id(gl.get("opponent_org_id"), gl.get("opponent"), resolver=lookup))
                    if not _opp_matches(opp_o, opp_filter, season):
                        continue
                post_logs.append(gl)
            post_logs.sort(key=lambda r: (str(_parse_iso_ymd(final_matches[str(r.get("game_id") or "").strip()].get("game_date")) or r.get("game_date") or ""), str(r.get("game_id") or "")))
            eval_gids = [str(r.get("game_id") or "") for r in post_logs if r.get("game_id")]
            if len(eval_gids) < min_games:
                results.append({"assertion_id": aid, "status": "PENDING_GAMES", "observed_value": None, "evaluated_game_ids": eval_gids})
                continue
            if window_games is not None:
                post_logs = post_logs[:window_games]
                eval_gids = eval_gids[:window_games]

            avg_map = {
                "points_avg": "points", "pts_avg": "points", "pts": "points",
                "rebounds_avg": "rebounds", "reb_avg": "rebounds", "reb": "rebounds",
                "assists_avg": "assists", "ast_avg": "assists", "ast": "assists",
                "minutes_avg": "minutes_played", "min_avg": "minutes_played",
            }
            tot_map = {"total_pts": "points", "total_reb": "rebounds", "total_ast": "assists"}
            obs = None
            n_pl = len(post_logs)
            if metric in avg_map:
                vals = [v for r in post_logs if (v := _metric_of(r, avg_map[metric])) is not None]
                obs = round(sum(vals) / len(vals), 2) if vals else None
            elif metric in tot_map:
                vals = [v for r in post_logs if (v := _metric_of(r, tot_map[metric])) is not None]
                obs = round(sum(vals), 2) if len(vals) == n_pl and vals else None
            elif metric == "ts_pct":
                pts_v = [v for r in post_logs if (v := _metric_of(r, "points")) is not None]
                fga_v = [v for r in post_logs if (v := _metric_of(r, "field_goals_attempted")) is not None]
                fta_v = [v for r in post_logs if (v := _metric_of(r, "free_throws_attempted")) is not None]
                if len(pts_v) == n_pl and len(fga_v) == n_pl and len(fta_v) == n_pl:
                    denom = 2.0 * (sum(fga_v) + 0.44 * sum(fta_v))
                    obs = round(sum(pts_v) / denom, 4) if denom > 0 else None
            elif metric == "efg_pct":
                fgm_v = [v for r in post_logs if (v := _metric_of(r, "field_goals_made")) is not None]
                fg3_v = [v for r in post_logs if (v := _metric_of(r, "three_point_made")) is not None]
                fga_v = [v for r in post_logs if (v := _metric_of(r, "field_goals_attempted")) is not None]
                if len(fgm_v) == n_pl and len(fg3_v) == n_pl and len(fga_v) == n_pl and sum(fga_v) > 0:
                    obs = round((sum(fgm_v) + 0.5 * sum(fg3_v)) / sum(fga_v), 4)

        if obs is None or target_num is None:
            results.append({"assertion_id": aid, "status": "INCONCLUSIVE", "observed_value": obs, "evaluated_game_ids": eval_gids})
            continue
        target_cmp = (target_num / 100.0) if (metric in _PCT_METRICS and 0.0 <= obs <= 1.0 and 1.0 < target_num <= 100.0) else target_num
        passed = _compare_op(obs, operator, target_cmp)
        status = "INCONCLUSIVE" if passed is None else ("CONFIRMED" if passed else "REFUTED")
        results.append({"assertion_id": aid, "status": status, "observed_value": obs, "evaluated_game_ids": eval_gids})

    return {"results": results}
