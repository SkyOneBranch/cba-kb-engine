"""Atomic Fact Units, deterministic news value signals & quarter inflections (REQ-282 ENG-282-E1).

Pre-split from ``analytics_and_packs.py`` (ENG-282-E0) and re-exports multi-context ``team_names``,
4-tier entity resolution, and ``resolve_assertions_for_dataset`` from ``team_names_and_resolution``.
"""
from __future__ import annotations
from .fact_unit_helpers import collect_active_roster_uids_for_side, is_active_player_for_injury_signal, mint_rebound_pair_and_signal_afus

from bisect import bisect_left, bisect_right
from collections import defaultdict
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..game_analytics import _metric_of, _select_summable_phase_rows, normalize_competition_phase
from ..game_stats import build_team_org_resolver, resolve_team_org_id
from .dataset_optional_domains import _TrackedList, query_dataset_injury_events
from .team_names_and_resolution import (
    CORPORATE_NAME_BY_ORG,
    SHORT_TAG_BY_ORG,
    _compare_op,
    _parse_target_number,
    build_team_names_context,
    resolve_analytics_person_with_meta,
    resolve_assertions_for_dataset,
)

_MILESTONE_LADDERS: Tuple[Tuple[str, str, str, Tuple[int, ...]], ...] = (
    ("points", "points_total", "分", (10000, 9000, 8000, 7000, 6000, 5000, 4000, 3000, 2000, 1000)),
    ("rebounds", "rebounds_total", "个篮板", (5000, 4000, 3000, 2000, 1000)),
    ("assists", "assists_total", "次助攻", (3000, 2500, 2000, 1500, 1000)),
    ("steals", "steals_total", "次抢断", (1000, 800, 500)),
    ("blocks", "blocks_total", "次盖帽", (800, 500, 300)),
)


def _is_int_not_bool(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _exact_int_or_none(v: Any) -> Optional[int]:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and math.isfinite(v) and v.is_integer():
        return int(v)
    return None


def _make_shooting_unit(
    entity_id: str,
    entity_name: str,
    metric_family: str,
    label_zh: str,
    verb_zh: str,
    made_raw: Any,
    att_raw: Any,
) -> Optional[Dict[str, Any]]:
    made = _exact_int_or_none(made_raw)
    att = _exact_int_or_none(att_raw)
    if made is None or att is None or att < 0 or made < 0:
        return None
    base_shot = f"{att}{verb_zh}{made}中"
    prefixed = f"{label_zh}{base_shot}" if label_zh else base_shot
    variants = [
        f"{entity_name}{prefixed}",
        f"{entity_name}{base_shot}",
        prefixed,
        base_shot,
        f"{label_zh}{att}中{made}" if label_zh else f"{att}中{made}",
    ]
    nums: List[int | float] = [att, made]
    if att > 0:
        pct = round((made / float(att)) * 100.0, 1)
        canonical = f"{entity_name}{prefixed}（{pct:.1f}%）"
        variants.extend([canonical, f"{label_zh}命中率{pct:.1f}%" if label_zh else f"命中率{pct:.1f}%"])
        nums.append(pct)
    else:
        canonical = f"{entity_name}{prefixed}"
    return {
        "entity_id": entity_id,
        "entity_name": entity_name,
        "metric_family": metric_family,
        "canonical_phrase_zh": canonical,
        "accepted_variants_zh": list(dict.fromkeys(variants)),
        "numbers": nums,
    }


def _make_count_unit(
    entity_id: str,
    entity_name: str,
    metric_family: str,
    val_raw: Any,
    suffix_zh: str,
    extra_prefixes: Sequence[str] = (),
) -> Optional[Dict[str, Any]]:
    val = _exact_int_or_none(val_raw)
    if val is None:
        return None
    canonical = f"{entity_name}{val}{suffix_zh}"
    variants = [canonical, f"{val}{suffix_zh}", *(f"{pfx}{val}{suffix_zh}" for pfx in extra_prefixes)]
    return {
        "entity_id": entity_id,
        "entity_name": entity_name,
        "metric_family": metric_family,
        "canonical_phrase_zh": canonical,
        "accepted_variants_zh": list(dict.fromkeys(variants)),
        "numbers": [val],
    }


def build_game_atomic_fact_units(
    match_header: Mapping[str, Any], quarter_scores: Optional[Mapping[str, Any]], team_totals: Optional[Mapping[str, Any]], boxscore: Optional[Mapping[str, Any]], team_names: Optional[Mapping[str, Any]] = None, news_value_signals: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Deterministically mint entity-bound Chinese atomic fact units for a single game (0 != None)."""
    units: List[Dict[str, Any]] = []
    h_oid = str(match_header.get("home_org_id") or "").strip()
    a_oid = str(match_header.get("away_org_id") or "").strip()
    tn_h = (team_names or {}).get("home") if isinstance(team_names, Mapping) else None
    tn_a = (team_names or {}).get("away") if isinstance(team_names, Mapping) else None
    h_name = str((tn_h.get("competition_name") if isinstance(tn_h, Mapping) else None) or match_header.get("home_team_name") or h_oid).strip()
    a_name = str((tn_a.get("competition_name") if isinstance(tn_a, Mapping) else None) or match_header.get("away_team_name") or a_oid).strip()

    hs = _exact_int_or_none(match_header.get("home_score"))
    aws = _exact_int_or_none(match_header.get("away_score"))
    if hs is not None and h_oid:
        units.append({
            "entity_id": h_oid, "entity_name": h_name, "metric_family": "team_score",
            "canonical_phrase_zh": f"{h_name}全场{hs}分",
            "accepted_variants_zh": [f"{h_name}全场{hs}分", f"{h_name}{hs}分", f"全场仅得{hs}分", f"全场{hs}分"],
            "numbers": [hs],
        })
    if aws is not None and a_oid:
        units.append({
            "entity_id": a_oid, "entity_name": a_name, "metric_family": "team_score",
            "canonical_phrase_zh": f"{a_name}全场{aws}分",
            "accepted_variants_zh": [f"{a_name}全场{aws}分", f"{a_name}{aws}分", f"全场仅得{aws}分", f"全场{aws}分"],
            "numbers": [aws],
        })
    if hs is not None and aws is not None and h_oid and a_oid:
        units.append({
            "entity_id": f"{h_oid}:{a_oid}", "entity_name": f"{h_name}对阵{a_name}", "metric_family": "match_scoreline",
            "canonical_phrase_zh": f"{h_name}{hs}比{aws}{a_name}",
            "accepted_variants_zh": [f"{hs}比{aws}", f"{hs}:{aws}", f"{aws}比{hs}", f"{aws}:{hs}"],
            "numbers": [hs, aws],
        })

    if isinstance(quarter_scores, Mapping):
        hq = quarter_scores.get("home") if isinstance(quarter_scores.get("home"), list) else []
        aq = quarter_scores.get("away") if isinstance(quarter_scores.get("away"), list) else []
        q_labels = ("首节", "第二节", "第三节", "第四节", "加时赛")
        for idx in range(min(len(hq), len(aq))):
            hv, av = _exact_int_or_none(hq[idx]), _exact_int_or_none(aq[idx])
            if hv is not None and av is not None:
                qlab = q_labels[idx] if idx < len(q_labels) else f"第{idx + 1}节"
                units.append({
                    "entity_id": h_oid or "HOME", "entity_name": h_name, "metric_family": "quarter_score",
                    "canonical_phrase_zh": f"{h_name}{qlab}{hv}比{av}",
                    "accepted_variants_zh": [f"{qlab}{hv}比{av}", f"{qlab}{av}比{hv}", f"{h_name}{qlab}{hv}分"],
                    "numbers": [hv, av],
                })

    for side, oid, tname, side_sc in (("home", h_oid, h_name, hs), ("away", a_oid, a_name, aws)):
        tt = (team_totals or {}).get(side) if isinstance(team_totals, Mapping) else None
        if not isinstance(tt, Mapping) and isinstance(boxscore, Mapping) and side_sc is not None:
            b_rows = [r for r in (boxscore.get(side) or ()) if isinstance(r, Mapping)]
            b_pts = [_exact_int_or_none(r.get("pts") if "pts" in r else r.get("points")) for r in b_rows]
            if b_rows and all(v is not None for v in b_pts) and sum(int(v) for v in b_pts if v is not None) == side_sc:
                synth_tt: Dict[str, Any] = {}
                for tk_out, bk1, bk2 in (("fgm", "fgm", "field_goals_made"), ("fga", "fga", "field_goals_attempted"), ("fg3m", "fg3m", "three_point_made"), ("fg3a", "fg3a", "three_point_attempted"), ("ftm", "ftm", "free_throws_made"), ("fta", "fta", "free_throws_attempted"), ("reb", "reb", "rebounds"), ("oreb", "oreb", "offensive_rebounds"), ("dreb", "dreb", "defensive_rebounds"), ("ast", "ast", "assists"), ("tov", "tov", "turnovers")):
                    vals_k = [_exact_int_or_none(r.get(bk1) if bk1 in r else r.get(bk2)) for r in b_rows]
                    if all(v is not None for v in vals_k):
                        synth_tt[tk_out] = sum(int(v) for v in vals_k if v is not None)
                tt = synth_tt
        if isinstance(tt, Mapping) and oid:
            for fam, lab, verb, mk, ak in (
                ("team_fg", "投篮", "投", "fgm", "fga"),
                ("team_three_point", "三分", "投", "fg3m", "fg3a"),
                ("team_free_throw", "罚球", "罚", "ftm", "fta"),
            ):
                su = _make_shooting_unit(oid, tname, fam, lab, verb, tt.get(mk), tt.get(ak))
                if su is not None:
                    units.append(su)
            for fam, key_n, suf in (("team_rebounds", "reb", "篮板"), ("team_offensive_rebounds", "oreb", "前场篮板"), ("team_defensive_rebounds", "dreb", "后场篮板"), ("team_assists", "ast", "助攻"), ("team_turnovers", "tov", "失误")):
                cu = _make_count_unit(oid, tname, fam, tt.get(key_n), suf)
                if cu is not None:
                    units.append(cu)

    for side in ("home", "away"):
        rows = (boxscore or {}).get(side) if isinstance(boxscore, Mapping) else None
        if not isinstance(rows, list):
            continue
        for pr in rows:
            if not isinstance(pr, Mapping):
                continue
            puid = str(pr.get("person_uid") or pr.get("player_name") or "").strip()
            pname = str(pr.get("player_name") or puid).strip()
            if not puid or not pname:
                continue
            for fam, k_primary, k_alt, suf, pfxs in (
                ("player_points", "pts", "points", "分", ("得", "砍下", "贡献", "仅得")),
                ("player_rebounds", "reb", "rebounds", "篮板", ("抢下", "贡献")),
                ("player_assists", "ast", "assists", "助攻", ("送出",)),
                ("player_steals", "stl", "steals", "抢断", ()),
                ("player_blocks", "blk", "blocks", "盖帽", ()),
            ):
                raw_v = pr.get(k_primary) if k_primary in pr else pr.get(k_alt)
                cu = _make_count_unit(puid, pname, fam, raw_v, suf, pfxs)
                if cu is not None:
                    units.append(cu)
            for fam, lab, verb, mk1, mk2, ak1, ak2 in (
                ("player_fg", "投篮", "投", "fgm", "field_goals_made", "fga", "field_goals_attempted"),
                ("player_three_point", "三分", "投", "fg3m", "three_point_made", "fg3a", "three_point_attempted"),
                ("player_free_throw", "罚球", "罚", "ftm", "free_throws_made", "fta", "free_throws_attempted"),
            ):
                m_v = pr.get(mk1) if mk1 in pr else pr.get(mk2)
                a_v = pr.get(ak1) if ak1 in pr else pr.get(ak2)
                su = _make_shooting_unit(puid, pname, fam, lab, verb, m_v, a_v)
                if su is not None:
                    units.append(su)

    units.extend(mint_rebound_pair_and_signal_afus(h_oid=h_oid, a_oid=a_oid, h_name=h_name, a_name=a_name, team_totals=team_totals, news_value_signals=news_value_signals))
    return units


def build_research_pack_atomic_fact_units(
    entity_profile: Mapping[str, Any],
    advanced_form: Mapping[str, Any],
    availability_status: Optional[Mapping[str, Any]],
    career_seasons_summary: Optional[Mapping[str, Any]],
    team_names: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Build deterministic Chinese atomic fact units for a person or club research pack."""
    units: List[Dict[str, Any]] = []
    kind = str(entity_profile.get("entity_kind") or "").strip()
    if kind == "person":
        uid = str(entity_profile.get("person_uid") or "").strip()
        name = str(entity_profile.get("canonical_name") or uid).strip()
        s_avg = advanced_form.get("season_averages") if isinstance(advanced_form.get("season_averages"), Mapping) else {}
        for m_key, suf in (("pts", "分"), ("reb", "篮板"), ("ast", "助攻")):
            val = s_avg.get(m_key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                v_f = round(float(val), 1)
                units.append({
                    "entity_id": uid, "entity_name": name, "metric_family": f"player_season_avg_{m_key}",
                    "canonical_phrase_zh": f"{name}本季场均{v_f}{suf}",
                    "accepted_variants_zh": [f"{name}场均{v_f}{suf}", f"场均{v_f}{suf}"],
                    "numbers": [v_f],
                })
        if isinstance(availability_status, Mapping):
            gp = _exact_int_or_none(availability_status.get("player_games_played"))
            missed = _exact_int_or_none(availability_status.get("consecutive_team_games_missed"))
            if gp is not None:
                units.append({
                    "entity_id": uid, "entity_name": name, "metric_family": "player_availability",
                    "canonical_phrase_zh": f"{name}本季出战{gp}场",
                    "accepted_variants_zh": [f"{name}出战{gp}场", f"出战{gp}场"],
                    "numbers": [gp],
                })
            if missed is not None and missed > 0:
                units.append({
                    "entity_id": uid, "entity_name": name, "metric_family": "player_consecutive_missed",
                    "canonical_phrase_zh": f"{name}连续缺席{missed}场",
                    "accepted_variants_zh": [f"{name}连缺{missed}场", f"连续缺席{missed}场"],
                    "numbers": [missed],
                })
        if isinstance(career_seasons_summary, Mapping):
            sc = _exact_int_or_none(career_seasons_summary.get("seasons_count"))
            if sc is not None and sc > 0:
                units.append({
                    "entity_id": uid, "entity_name": name, "metric_family": "player_career_seasons",
                    "canonical_phrase_zh": f"{name}CBA生涯{sc}个赛季",
                    "accepted_variants_zh": [f"生涯{sc}个赛季", f"{sc}个赛季"],
                    "numbers": [sc],
                })
    elif kind == "organization":
        oid = str(entity_profile.get("organization_id") or "").strip()
        tname = str((team_names.get("display_competition_name") if isinstance(team_names, Mapping) else None) or entity_profile.get("canonical_name") or oid).strip()
        rec = advanced_form.get("record") if isinstance(advanced_form.get("record"), Mapping) else {}
        w, l_cnt = _exact_int_or_none(rec.get("wins")), _exact_int_or_none(rec.get("losses"))
        if w is not None and l_cnt is not None:
            units.append({
                "entity_id": oid, "entity_name": tname, "metric_family": "team_record",
                "canonical_phrase_zh": f"{tname}战绩{w}胜{l_cnt}负",
                "accepted_variants_zh": [f"{w}胜{l_cnt}负", f"{tname}{w}胜{l_cnt}负"],
                "numbers": [w, l_cnt],
            })
    return units


def check_exact_career_milestone_eligibility(
    person_season_stats: Sequence[Mapping[str, Any]],
    *,
    target_season: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify whether ALL prior career rows carry explicit non-null integer season_totals (Unknown != 0)."""
    t_sea = str(target_season or "").strip()
    prior_raw = [
        r for r in (person_season_stats or ())
        if isinstance(r, Mapping)
        and str(r.get("season") or "").strip()
        and (not t_sea or str(r.get("season") or "").strip() < t_sea)
    ]
    by_sea_phase: Dict[Tuple[str, str], List[Mapping[str, Any]]] = defaultdict(list)
    for r in prior_raw:
        by_sea_phase[(str(r.get("season") or "").strip(), normalize_competition_phase(r))].append(r)

    dedup_prior: List[Mapping[str, Any]] = []
    for sp_k in sorted(by_sea_phase.keys()):
        chosen_rows, _ = _select_summable_phase_rows(by_sea_phase[sp_k])
        dedup_prior.extend(chosen_rows)

    metric_totals: Dict[str, Optional[int]] = {}
    metric_eligible: Dict[str, bool] = {}
    has_prior = len(dedup_prior) > 0
    for _, tot_field, _, _ in _MILESTONE_LADDERS:
        ok = has_prior
        acc = 0
        for row in dedup_prior:
            st = row.get("season_totals")
            if not isinstance(st, Mapping) or not _is_int_not_bool(st.get(tot_field)):
                ok = False
                break
            acc += int(st[tot_field])
        metric_eligible[tot_field] = ok
        metric_totals[tot_field] = acc if ok else None

    return {
        "prior_seasons_rows_count": len(dedup_prior),
        "exact_milestone_eligible": bool(metric_eligible.get("points_total", False)),
        "metric_eligible": metric_eligible,
        "prior_exact_totals": metric_totals,
    }


def compute_quarter_inflections(
    match_header: Mapping[str, Any],
    quarter_scores: Optional[Mapping[str, Any]],
    team_names: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Identify >=12-pt single-quarter swings, halftime comebacks, and second-half collapses."""
    if not isinstance(quarter_scores, Mapping):
        return []
    hq, aq = quarter_scores.get("home"), quarter_scores.get("away")
    if not isinstance(hq, list) or not isinstance(aq, list) or len(hq) < 4 or len(aq) < 4:
        return []
    q_pairs: List[Tuple[int, int]] = []
    for idx in range(min(len(hq), len(aq))):
        hv, av = _exact_int_or_none(hq[idx]), _exact_int_or_none(aq[idx])
        if hv is None or av is None:
            return []
        q_pairs.append((hv, av))

    h_oid = str(match_header.get("home_org_id") or "").strip()
    a_oid = str(match_header.get("away_org_id") or "").strip()
    tn_h = (team_names or {}).get("home") if isinstance(team_names, Mapping) else None
    tn_a = (team_names or {}).get("away") if isinstance(team_names, Mapping) else None
    h_nm = str((tn_h.get("display_competition_name") if isinstance(tn_h, Mapping) else None) or match_header.get("home_team_name") or h_oid)
    a_nm = str((tn_a.get("display_competition_name") if isinstance(tn_a, Mapping) else None) or match_header.get("away_team_name") or a_oid)

    out: List[Dict[str, Any]] = []
    q_names = ("首节", "第二节", "第三节", "第四节", "加时赛")
    cum_h = cum_a = 0
    for idx, (hv, av) in enumerate(q_pairs):
        prev_diff = cum_h - cum_a
        cum_h += hv
        cum_a += av
        diff = hv - av
        if abs(diff) >= 12:
            win_oid, win_nm = (h_oid, h_nm) if diff > 0 else (a_oid, a_nm)
            w_sc, l_sc = (hv, av) if diff > 0 else (av, hv)
            qlab = q_names[idx] if idx < len(q_names) else f"第{idx + 1}节"
            twist = "扭转首节落后" if idx == 1 and ((diff > 0 and prev_diff < 0 and cum_h > cum_a) or (diff < 0 and prev_diff > 0 and cum_a > cum_h)) else ""
            out.append({
                "kind": "SINGLE_QUARTER_SWING", "period": f"Q{idx + 1}" if idx < 4 else f"OT{idx - 3}",
                "winner_org_id": win_oid, "team_score": w_sc, "opponent_score": l_sc, "net_margin": abs(diff),
                "summary_zh": f"{win_nm}{qlab}打出{w_sc}比{l_sc}单节净胜{abs(diff)}分{twist}",
            })

    h1_h, h1_a = q_pairs[0][0] + q_pairs[1][0], q_pairs[0][1] + q_pairs[1][1]
    h2_h, h2_a = q_pairs[2][0] + q_pairs[3][0], q_pairs[2][1] + q_pairs[3][1]
    tot_h = _exact_int_or_none(match_header.get("home_score"))
    tot_a = _exact_int_or_none(match_header.get("away_score"))
    tot_h = sum(x[0] for x in q_pairs) if tot_h is None else tot_h
    tot_a = sum(x[1] for x in q_pairs) if tot_a is None else tot_a

    if h1_h < h1_a and tot_h > tot_a:
        out.append({
            "kind": "HALFTIME_COMEBACK", "period": "H2", "winner_org_id": h_oid,
            "halftime_deficit": h1_a - h1_h, "final_margin": tot_h - tot_a,
            "summary_zh": f"{h_nm}半场{h1_h}比{h1_a}落后{h1_a - h1_h}分，下半场完成逆转以{tot_h}比{tot_a}获胜",
        })
    elif h1_a < h1_h and tot_a > tot_h:
        out.append({
            "kind": "HALFTIME_COMEBACK", "period": "H2", "winner_org_id": a_oid,
            "halftime_deficit": h1_h - h1_a, "final_margin": tot_a - tot_h,
            "summary_zh": f"{a_nm}半场{h1_a}比{h1_h}落后{h1_h - h1_a}分，下半场完成逆转以{tot_a}比{tot_h}获胜",
        })

    for oid, nm, h1_s, h1_opp, h2_s, h2_opp in ((h_oid, h_nm, h1_h, h1_a, h2_h, h2_a), (a_oid, a_nm, h1_a, h1_h, h2_a, h2_h)):
        h2_net = h2_opp - h2_s
        if h2_net >= 15 and (h2_s <= 32 or (h1_s > 0 and h2_s <= 0.62 * h1_s)):
            half_desc = f"上半场落后{h1_opp - h1_s}分" if h1_s < h1_opp else (f"上半场领先{h1_s - h1_opp}分" if h1_s > h1_opp else "上半场战平")
            out.append({
                "kind": "SECOND_HALF_COLLAPSE", "period": "H2", "organization_id": oid,
                "first_half_score": h1_s, "second_half_score": h2_s, "second_half_opponent_score": h2_opp,
                "second_half_net_deficit": h2_net,
                "summary_zh": f"{nm}{half_desc}，下半场仅得{h2_s}分（{h2_s}比{h2_opp}净负{h2_net}分）",
            })
    return out


_EMPTY_PLAYER_PRIOR_SNAP: Dict[str, Any] = {
    "metric_sums": {m: 0 for m, _, _, _ in _MILESTONE_LADDERS},
    "metric_complete": {m: True for m, _, _, _ in _MILESTONE_LADDERS},
    "pts_count": 0,
    "pts_sum": 0.0,
    "pts_max": None,
}


def _get_or_build_signals_index(
    dataset: Any,
    all_matches: Sequence[Mapping[str, Any]],
    visible_logs: Sequence[Mapping[str, Any]],
    visible_season_stats: Sequence[Mapping[str, Any]],
    tier: str,
) -> Dict[str, Any]:
    """Build O(G + L + S) pre-computed causal snapshots once per dataset/tier epoch (ENG-282-E0/E1)."""
    ds_epoch = dataset._mutation_epoch() if (dataset is not None and hasattr(dataset, "_mutation_epoch")) else (0 if dataset is not None else None)
    cache = getattr(dataset, "_req282_signals_cache", None) if dataset is not None else None
    ss_extra = 0 if (isinstance(visible_season_stats, _TrackedList) or isinstance(getattr(dataset, "_epoch_cell", None), list)) else hash(tuple(
        (s.get("person_uid"), s.get("season"), tuple(sorted(st.items())) if isinstance((st := s.get("season_totals")), Mapping) else st)
        for s in visible_season_stats if isinstance(s, Mapping)
    ))
    cache_key = (tier, ds_epoch, id(all_matches), len(all_matches), id(visible_logs), len(visible_logs), id(visible_season_stats), len(visible_season_stats), ss_extra)
    if ds_epoch is not None and isinstance(cache, dict):
        if cache.get("key") == cache_key:
            return cache["index"]
        if cache.get("epoch") == ds_epoch and isinstance(cache.get("tiers"), dict):
            t_hit = cache["tiers"].get(tier)
            if isinstance(t_hit, tuple) and len(t_hit) == 2 and t_hit[0] == cache_key:
                return t_hit[1]

    lookup = build_team_org_resolver((getattr(dataset, "organizations", ()) or ()) if dataset is not None else ())
    def _is_valid_ymd(d: str) -> bool:
        return len(d) == 10 and d[4] == "-" and d[7] == "-" and d[:4].isdigit() and d[5:7].isdigit() and d[8:10].isdigit()

    final_by_season: Dict[str, List[Tuple[str, str, str, str, int, int, Mapping[str, Any]]]] = defaultdict(list)
    final_date_by_gid: Dict[str, str] = {}
    any_match_date_by_gid: Dict[str, str] = {}
    for mr in all_matches:
        if not isinstance(mr, Mapping):
            continue
        gid = str(mr.get("game_id") or "").strip()
        gd = str(mr.get("game_date") or "").strip()[:10]
        if gid and _is_valid_ymd(gd):
            any_match_date_by_gid[gid] = gd
        if not gid or str(mr.get("status") or "").strip().upper() != "FINAL":
            continue
        sea = str(mr.get("season") or "").strip()
        hs, aws = _exact_int_or_none(mr.get("home_score")), _exact_int_or_none(mr.get("away_score"))
        h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), mr.get("home_team_name"), resolver=lookup) or str(mr.get("home_org_id") or "").strip()
        a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), mr.get("away_team_name"), resolver=lookup) or str(mr.get("away_org_id") or "").strip()
        if _is_valid_ymd(gd):
            final_date_by_gid[gid] = gd
        if sea and hs is not None and aws is not None:
            final_by_season[sea].append((gd, gid, h_o, a_o, hs, aws, mr))

    extreme_by_game: Dict[Tuple[str, str], Tuple[str, int, int, int, int]] = {}
    extreme_keys_by_season: Dict[str, List[Tuple[str, str]]] = {}
    extreme_vals_by_season: Dict[str, List[Tuple[int, int, int, int]]] = {}
    entering_streak_by_game: Dict[Tuple[str, str, str], Tuple[str, Optional[bool], int]] = {}
    streak_keys_by_team: Dict[Tuple[str, str], List[Tuple[str, str]]] = defaultdict(list)
    streak_vals_by_team: Dict[Tuple[str, str], List[Tuple[Optional[bool], int]]] = defaultdict(list)
    h2h_by_pair: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)

    for sea, rows in final_by_season.items():
        rows.sort(key=lambda t: (t[0], t[1]))
        e_keys: List[Tuple[str, str]] = []
        e_vals: List[Tuple[int, int, int, int]] = []
        run_cnt = 0
        run_min = 10**9
        run_max = -10**9
        run_margin = 0
        cur_streak: Dict[str, Tuple[Optional[bool], int]] = {}
        for gd, gid, h_o, a_o, hs, aws, _mr in rows:
            run_cnt += 1
            run_min, run_max, run_margin = min(run_min, hs, aws), max(run_max, hs, aws), max(run_margin, abs(hs - aws))
            extreme_by_game[(sea, gid)] = (gd, run_cnt, run_min, run_max, run_margin)
            e_keys.append((gd, gid))
            e_vals.append((run_cnt, run_min, run_max, run_margin))

            if h_o:
                st_h = cur_streak.get(h_o, (None, 0))
                entering_streak_by_game[(sea, gid, h_o)] = (gd, st_h[0], st_h[1])
            if a_o:
                st_a = cur_streak.get(a_o, (None, 0))
                entering_streak_by_game[(sea, gid, a_o)] = (gd, st_a[0], st_a[1])

            if hs != aws:
                for t_oid, t_won in ((h_o, hs > aws), (a_o, aws > hs)):
                    if not t_oid:
                        continue
                    prev_res, prev_len = cur_streak.get(t_oid, (None, 0))
                    nxt = (t_won, (prev_len + 1) if prev_res is t_won else 1)
                    cur_streak[t_oid] = nxt
                    streak_keys_by_team[(sea, t_oid)].append((gd, gid))
                    streak_vals_by_team[(sea, t_oid)].append(nxt)

            if h_o and a_o:
                pk = (sea, min(h_o, a_o), max(h_o, a_o))
                h2h_by_pair[pk].append({
                    "game_id": gid, "game_date": gd, "home_org_id": h_o,
                    "home_score": hs, "away_org_id": a_o, "away_score": aws,
                })
        extreme_keys_by_season[sea] = e_keys
        extreme_vals_by_season[sea] = e_vals

    logs_by_uid_season: Dict[Tuple[str, str], List[Tuple[str, str, Mapping[str, Any]]]] = defaultdict(list)
    undated_logs_by_uid_season: Dict[Tuple[str, str], List[Tuple[str, Mapping[str, Any]]]] = defaultdict(list)
    logs_by_gid: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for gl in visible_logs:
        if not isinstance(gl, Mapping):
            continue
        gid = str(gl.get("game_id") or "").strip()
        if gid:
            logs_by_gid[gid].append(gl)
        if gl.get("did_not_play") is True or str(gl.get("dnp_reason") or "").strip():
            continue
        uid = str(gl.get("person_uid") or gl.get("player_uid") or "").strip()
        sea = str(gl.get("season") or "").strip()
        if not (uid and sea):
            continue
        raw_gd = any_match_date_by_gid.get(gid) or str(gl.get("game_date") or "").strip()[:10]
        if gid and _is_valid_ymd(raw_gd):
            logs_by_uid_season[(uid, sea)].append((raw_gd, gid, gl))
        else:
            undated_logs_by_uid_season[(uid, sea)].append((gid, gl))

    player_prior_by_game: Dict[Tuple[str, str, str], Tuple[str, Dict[str, Any]]] = {}
    player_prior_keys: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
    player_after_vals: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}

    for k, plogs in logs_by_uid_season.items():
        plogs.sort(key=lambda t: (t[0], t[1]))
        uid_k, sea_k = k
        m_sums: Dict[str, int] = {m: 0 for m, _, _, _ in _MILESTONE_LADDERS}
        m_comp: Dict[str, bool] = {m: True for m, _, _, _ in _MILESTONE_LADDERS}
        p_cnt = 0
        p_sum = 0.0
        p_max: Optional[float] = None
        p_keys: List[Tuple[str, str]] = []
        p_after: List[Dict[str, Any]] = []
        idx_p = 0
        n_p = len(plogs)
        while idx_p < n_p:
            gd_cur, gid_cur, _ = plogs[idx_p]
            before_snap = {"metric_sums": dict(m_sums), "metric_complete": dict(m_comp), "pts_count": p_cnt, "pts_sum": p_sum, "pts_max": p_max}
            player_prior_by_game[(uid_k, sea_k, gid_cur)] = (gd_cur, before_snap)
            while idx_p < n_p and plogs[idx_p][0] == gd_cur and plogs[idx_p][1] == gid_cur:
                gl_row = plogs[idx_p][2]
                for g_metric, _, _, _ in _MILESTONE_LADDERS:
                    if m_comp[g_metric]:
                        v_l = _exact_int_or_none(_metric_of(gl_row, g_metric))
                        if v_l is None:
                            m_comp[g_metric] = False
                        else:
                            m_sums[g_metric] += v_l
                pts_v = _metric_of(gl_row, "points")
                if pts_v is not None:
                    f_pts = float(pts_v)
                    p_cnt += 1
                    p_sum += f_pts
                    if p_max is None or f_pts > p_max:
                        p_max = f_pts
                idx_p += 1
            p_keys.append((gd_cur, gid_cur))
            p_after.append({"metric_sums": dict(m_sums), "metric_complete": dict(m_comp), "pts_count": p_cnt, "pts_sum": p_sum, "pts_max": p_max})
        player_prior_keys[k] = p_keys
        player_after_vals[k] = p_after

    sstats_by_uid: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for sr in visible_season_stats:
        if isinstance(sr, Mapping):
            u = str(sr.get("person_uid") or "").strip()
            if u:
                sstats_by_uid[u].append(sr)

    idx = {
        "lookup": lookup, "final_by_season": final_by_season, "final_date_by_gid": final_date_by_gid,
        "extreme_by_game": extreme_by_game, "extreme_keys_by_season": extreme_keys_by_season, "extreme_vals_by_season": extreme_vals_by_season,
        "entering_streak_by_game": entering_streak_by_game, "streak_keys_by_team": streak_keys_by_team, "streak_vals_by_team": streak_vals_by_team,
        "h2h_by_pair": h2h_by_pair, "logs_by_uid_season": logs_by_uid_season, "undated_logs_by_uid_season": undated_logs_by_uid_season, "logs_by_gid": logs_by_gid,
        "player_prior_by_game": player_prior_by_game, "player_prior_keys": player_prior_keys, "player_after_vals": player_after_vals,
        "sstats_by_uid": sstats_by_uid, "elig_cache": {},
    }
    if dataset is not None and ds_epoch is not None:
        try:
            tiers_map = dict(cache["tiers"]) if (isinstance(cache, dict) and cache.get("epoch") == ds_epoch and isinstance(cache.get("tiers"), dict)) else {}
            tiers_map[tier] = (cache_key, idx)
            setattr(dataset, "_req282_signals_cache", {"epoch": ds_epoch, "tiers": tiers_map})
        except Exception:
            pass
    return idx


def _lookup_player_prior_snap(idx: Mapping[str, Any], pu: str, m_season: str, gid: str, t_date: str, causal_tuple: Tuple[str, str]) -> Mapping[str, Any]:
    hit = idx["player_prior_by_game"].get((pu, m_season, gid))
    if hit is not None and (not t_date or hit[0] == t_date):
        return hit[1]
    p_keys = idx["player_prior_keys"].get((pu, m_season))
    if not p_keys:
        return _EMPTY_PLAYER_PRIOR_SNAP
    pos = bisect_left(p_keys, causal_tuple)
    if pos <= 0:
        return _EMPTY_PLAYER_PRIOR_SNAP
    return idx["player_after_vals"][(pu, m_season)][pos - 1]


def compute_game_news_value_signals(
    dataset: Any,
    *,
    target_match: Mapping[str, Any],
    match_header: Mapping[str, Any],
    quarter_scores: Optional[Mapping[str, Any]],
    boxscore: Optional[Mapping[str, Any]],
    standings_context: Mapping[str, Any],
    team_names: Mapping[str, Any],
    all_matches: Sequence[Mapping[str, Any]],
    visible_logs: Sequence[Mapping[str, Any]],
    visible_season_stats: Sequence[Mapping[str, Any]],
    tier: str = "public",
) -> Tuple[int, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deterministically compute (news_value_score, news_value_signals, quarter_inflections) in O(1) per game."""
    idx = _get_or_build_signals_index(dataset, all_matches, visible_logs, visible_season_stats, tier)
    gid = str(match_header.get("game_id") or target_match.get("game_id") or "").strip()
    m_season = str(match_header.get("season") or target_match.get("season") or "").strip()
    t_date = str(match_header.get("match_date") or target_match.get("game_date") or "").strip()[:10]
    status = str(match_header.get("status") or target_match.get("status") or "").strip().upper()
    h_oid = str(match_header.get("home_org_id") or "").strip()
    a_oid = str(match_header.get("away_org_id") or "").strip()
    tn_h = team_names.get("home") if isinstance(team_names.get("home"), Mapping) else {}
    tn_a = team_names.get("away") if isinstance(team_names.get("away"), Mapping) else {}
    h_disp = str(tn_h.get("display_competition_name") or match_header.get("home_team_name") or h_oid)
    a_disp = str(tn_a.get("display_competition_name") or match_header.get("away_team_name") or a_oid)

    signals: List[Dict[str, Any]] = []
    q_inflections = compute_quarter_inflections(match_header, quarter_scores, team_names)

    if status != "FINAL" and h_oid and a_oid and dataset is not None:
        inj_items: List[Dict[str, Any]] = []
        inj_eids: List[str] = [h_oid, a_oid]
        for side_oid, side_nm in ((h_oid, h_disp), (a_oid, a_disp)):
            org_injs = query_dataset_injury_events(
                dataset, organization_id=side_oid, season=m_season or None,
                as_of_ymd=t_date or None, match_results=all_matches, tier=tier,
            )
            active_uids_side = collect_active_roster_uids_for_side(dataset, idx, side_oid, m_season, ref_date=t_date or None)
            p_by_uid = getattr(dataset, "by_person_uid", None) or getattr(dataset, "_person_by_uid", None) or {}
            for ev in org_injs:
                if str(ev.get("resolution_status") or "ACTIVE").upper() != "ACTIVE" or str(ev.get("availability_code") or "").upper() == "RETURNED_TO_PLAY":
                    continue
                pu = str(ev.get("person_uid") or "").strip()
                if not is_active_player_for_injury_signal(pu, p_by_uid, active_uids_side, season=m_season, ref_date=t_date or None):
                    continue
                pnm = str(ev.get("player_name") or (dataset._person_display_name(pu) if pu and hasattr(dataset, "_person_display_name") else pu)).strip()
                if pu and pu not in inj_eids:
                    inj_eids.append(pu)
                inj_items.append({
                    "organization_id": side_oid, "team_name": side_nm, "person_uid": pu or None,
                    "player_name": pnm, "availability_code": ev.get("availability_code"), "summary_zh": ev.get("summary_zh"),
                })
            if hasattr(dataset, "_club_roster_uids") and hasattr(dataset, "_compute_person_form_and_injuries"):
                for r_uid in dataset._club_roster_uids(side_oid, m_season or None):
                    if not r_uid or not is_active_player_for_injury_signal(str(r_uid), p_by_uid, active_uids_side, season=m_season, ref_date=t_date or None):
                        continue
                    p_only_logs = [gl for _, _, gl in idx["logs_by_uid_season"].get((r_uid, m_season), ())]
                    raw_f, _ = dataset._compute_person_form_and_injuries(
                        r_uid, vis_logs=p_only_logs, season=m_season or None,
                        as_of=t_date or None, explicit_club_id=side_oid, tier=tier,
                    )
                    av = raw_f.get("availability_status") or {}
                    missed = int(av.get("consecutive_team_games_missed") or 0)
                    if missed >= 3:
                        pnm = dataset._person_display_name(r_uid)
                        if r_uid not in inj_eids:
                            inj_eids.append(r_uid)
                        existing = next((x for x in inj_items if x.get("person_uid") == r_uid), None)
                        if existing is not None:
                            existing["consecutive_team_games_missed"] = missed
                        else:
                            inj_items.append({
                                "organization_id": side_oid, "team_name": side_nm, "person_uid": r_uid,
                                "player_name": pnm, "availability_code": av.get("active_injury_status") or "LONG_ABSENCE_WARNING",
                                "consecutive_team_games_missed": missed, "summary_zh": f"连续缺席{missed}场",
                            })
        pair_h2h = idx["h2h_by_pair"].get((m_season, min(h_oid, a_oid), max(h_oid, a_oid)), ())
        prior_h2h = [g for g in pair_h2h if not t_date or g["game_date"] <= t_date]
        if inj_items:
            p_desc = "；".join(
                f"{x['team_name']}·{x['player_name']}（{x.get('summary_zh') or x.get('availability_code') or '伤停'}"
                + (f"，连缺{x['consecutive_team_games_missed']}场" if x.get("consecutive_team_games_missed") else "") + "）"
                for x in inj_items[:6]
            )
            h2h_desc = ""
            if prior_h2h:
                last_h = prior_h2h[-1]
                lh_nm = h_disp if last_h["home_org_id"] == h_oid else a_disp
                la_nm = a_disp if last_h["away_org_id"] == a_oid else h_disp
                h2h_desc = f"；本季前序交手{lh_nm}{last_h['home_score']}比{last_h['away_score']}{la_nm}"
            signals.append({
                "code": "KEY_INJURY_MATCHUP", "weight": 22, "entity_ids": inj_eids,
                "summary_zh": f"赛前伤停对位：{p_desc}{h2h_desc}",
                "details": {"injuries_and_absences": inj_items, "prior_h2h_games": prior_h2h},
            })
        return min(100, 15 + sum(int(s["weight"]) for s in signals)), signals, q_inflections

    hs, aws = _exact_int_or_none(match_header.get("home_score")), _exact_int_or_none(match_header.get("away_score"))
    causal_tuple = (t_date or "9999-99-99", gid)

    all_box_players: List[Tuple[str, str, Mapping[str, Any]]] = []
    for side, side_oid in (("home", h_oid), ("away", a_oid)):
        for pr in ((boxscore or {}).get(side) or ()) if isinstance(boxscore, Mapping) else ():
            if isinstance(pr, Mapping) and str(pr.get("person_uid") or "").strip():
                all_box_players.append((side_oid, str(pr.get("person_uid")).strip(), pr))

    box_short_map = {"points": "pts", "rebounds": "reb", "assists": "ast", "steals": "stl", "blocks": "blk"}
    elig_cache: Dict[Tuple[str, str], Dict[str, Any]] = idx["elig_cache"]

    for side_oid, pu, pr in all_box_players:
        pname = str(pr.get("player_name") or pu).strip()
        elig_key = (pu, m_season)
        elig_info = elig_cache.get(elig_key)
        if elig_info is None:
            elig_info = check_exact_career_milestone_eligibility(idx["sstats_by_uid"].get(pu, ()), target_season=m_season)
            elig_cache[elig_key] = elig_info
        p_snap = _lookup_player_prior_snap(idx, pu, m_season, gid, t_date, causal_tuple)

        has_valid_tdate = len(t_date) == 10 and t_date[4] == "-" and t_date[7] == "-" and t_date[:4].isdigit()
        undated_for_p = [gl_u for gid_u, gl_u in idx["undated_logs_by_uid_season"].get((pu, m_season), ()) if not gid or gid_u != gid]
        other_dated_exists = (not has_valid_tdate) and any(gid_d != gid for _, gid_d, _ in idx["logs_by_uid_season"].get((pu, m_season), ()))

        for g_metric, tot_field, unit_zh, thresholds in _MILESTONE_LADDERS:
            if not elig_info["metric_eligible"].get(tot_field) or other_dated_exists:
                continue
            prior_base = elig_info["prior_exact_totals"].get(tot_field)
            if prior_base is None or not p_snap["metric_complete"].get(g_metric, True):
                continue
            if any((_exact_int_or_none(_metric_of(gl_u, g_metric)) is None or _exact_int_or_none(_metric_of(gl_u, g_metric)) != 0) for gl_u in undated_for_p):
                continue
            sk = box_short_map[g_metric]
            this_val = _exact_int_or_none(pr.get(sk) if sk in pr else pr.get(g_metric))
            if this_val is None or this_val <= 0:
                continue
            before_tot = prior_base + int(p_snap["metric_sums"].get(g_metric, 0))
            after_tot = before_tot + this_val
            for th in thresholds:
                if before_tot < th <= after_tot:
                    signals.append({
                        "code": "EXACT_CAREER_MILESTONE", "weight": 45,
                        "entity_ids": [pu, side_oid] if side_oid else [pu],
                        "summary_zh": f"{pname}本场得到{this_val}{unit_zh}，CBA生涯总计由{before_tot}升至{after_tot}{unit_zh}，正式跨越{th}{unit_zh}里程碑",
                        "details": {
                            "person_uid": pu, "player_name": pname, "metric": g_metric, "threshold": th,
                            "before_total": before_tot, "this_game_value": this_val, "after_total": after_tot,
                            "exact_milestone_eligible": True,
                        },
                    })
                    break

        prior_cnt = int(p_snap["pts_count"])
        prior_sum = float(p_snap["pts_sum"])
        prior_max_raw = p_snap["pts_max"]
        this_pts = _exact_int_or_none(pr.get("pts") if "pts" in pr else pr.get("points"))
        this_min = pr.get("minutes") if "minutes" in pr else pr.get("minutes_played")
        this_fgm = _exact_int_or_none(pr.get("fgm") if "fgm" in pr else pr.get("field_goals_made"))
        this_fga = _exact_int_or_none(pr.get("fga") if "fga" in pr else pr.get("field_goals_attempted"))

        if prior_cnt >= 5 and this_pts is not None and isinstance(this_min, (int, float)) and float(this_min) >= 15.0:
            prior_ppg = round(prior_sum / float(prior_cnt), 1)
            low_pts = this_pts <= 0.35 * prior_ppg
            cold_fg = bool(this_fgm is not None and this_fga is not None and this_fga >= 8 and (this_fgm / float(this_fga)) < 0.20)
            if prior_ppg >= 12.0 and (low_pts or cold_fg):
                mins_int = int(round(float(this_min)))
                fg_pct_val = round((this_fgm / float(this_fga)) * 100.0, 1) if (this_fgm is not None and this_fga) else None
                if low_pts:
                    u_kind = "LOW_SCORING_AND_COLD_SHOOTING" if cold_fg else "LOW_SCORING"
                    shot_tail = f"（投篮{this_fga}投{this_fgm}中）" if (this_fgm is not None and this_fga is not None) else ""
                    u_summary = f"{pname}本场出战{mins_int}分钟仅得{this_pts}分{shot_tail}，显著低于本季赛前场均{prior_ppg:.1f}分"
                elif float(this_pts) < prior_ppg:
                    u_kind = "COLD_SHOOTING_BELOW_AVG"
                    u_summary = (
                        f"{pname}本场出战{mins_int}分钟运动战投篮{this_fga}投仅{this_fgm}中"
                        f"（命中率{fg_pct_val:.1f}%），得{this_pts}分（低于本季赛前场均{prior_ppg:.1f}分）"
                    )
                else:
                    u_kind = "COLD_SHOOTING"
                    cmp_zh = f"高于本季赛前场均{prior_ppg:.1f}分" if float(this_pts) > prior_ppg else f"持平本季赛前场均{prior_ppg:.1f}分"
                    u_summary = (
                        f"{pname}本场出战{mins_int}分钟虽得{this_pts}分（{cmp_zh}），"
                        f"但运动战投篮{this_fga}投仅{this_fgm}中（命中率{fg_pct_val:.1f}%）"
                    )
                signals.append({
                    "code": "STAR_UNDERPERFORMANCE", "weight": 18, "entity_ids": [pu, side_oid] if side_oid else [pu],
                    "summary_zh": u_summary,
                    "details": {
                        "person_uid": pu, "player_name": pname, "points": this_pts,
                        "prior_games": prior_cnt, "prior_season_avg_pts": prior_ppg,
                        "fgm": this_fgm, "fga": this_fga, "fg_pct": fg_pct_val,
                        "underperformance_kind": u_kind,
                        "below_prior_season_avg_pts": bool(float(this_pts) < prior_ppg),
                    },
                })

        if prior_cnt >= 3 and this_pts is not None and prior_max_raw is not None:
            prior_max = int(round(float(prior_max_raw)))
            prior_ppg = round(prior_sum / float(prior_cnt), 1)
            if this_pts > prior_max and (this_pts >= 18 or (this_pts >= 15 and (this_pts - prior_ppg) >= 8.0)):
                signals.append({
                    "code": "PLAYER_SEASON_HIGH", "weight": 15, "entity_ids": [pu, side_oid] if side_oid else [pu],
                    "summary_zh": f"{pname}砍下个人本季单场新高{this_pts}分（赛前场均{prior_ppg:.1f}分，前序最高{prior_max}分）",
                    "details": {"person_uid": pu, "player_name": pname, "points": this_pts, "prior_season_high_pts": prior_max, "prior_season_avg_pts": prior_ppg},
                })

    if hs is not None and aws is not None:
        e_keys = idx["extreme_keys_by_season"].get(m_season) or ()
        e_vals = idx["extreme_vals_by_season"].get(m_season) or ()
        pos_e = bisect_right(e_keys, causal_tuple) if e_keys else 0
        ext_hit = idx["extreme_by_game"].get((m_season, gid))
        if ext_hit is not None and (not t_date or ext_hit[0] == t_date):
            c_cnt, min_sc, max_sc, max_margin = ext_hit[1], ext_hit[2], ext_hit[3], ext_hit[4]
        elif pos_e > 0:
            c_cnt, min_sc, max_sc, max_margin = e_vals[pos_e - 1]
        else:
            c_cnt, min_sc, max_sc, max_margin = 0, hs, aws, abs(hs - aws)
        prev_min_sc = e_vals[pos_e - 2][1] if pos_e >= 2 and len(e_vals) >= pos_e else None
        prev_max_sc = e_vals[pos_e - 2][2] if pos_e >= 2 and len(e_vals) >= pos_e else None
        prev_max_margin = e_vals[pos_e - 2][3] if pos_e >= 2 and len(e_vals) >= pos_e else None
        if c_cnt >= 2:
            for side_oid, side_nm, sc in ((h_oid, h_disp, hs), (a_oid, a_disp, aws)):
                if sc == min_sc and sc <= 75:
                    signals.append({
                        "code": "SEASON_RECORD_EXTREME", "weight": 30, "entity_ids": [side_oid] if side_oid else [],
                        "summary_zh": f"{side_nm}全场仅得{sc}分，创{m_season}赛季全联盟单场最低得分纪录",
                        "details": {"extreme_kind": "TEAM_SEASON_LOW_SCORE", "value": sc, "previous_extreme": prev_min_sc, "season": m_season},
                    })
                elif sc == max_sc and sc >= 130:
                    signals.append({
                        "code": "SEASON_RECORD_EXTREME", "weight": 26, "entity_ids": [side_oid] if side_oid else [],
                        "summary_zh": f"{side_nm}全场轰下{sc}分，创{m_season}赛季全联盟单场最高得分纪录",
                        "details": {"extreme_kind": "TEAM_SEASON_HIGH_SCORE", "value": sc, "previous_extreme": prev_max_sc, "season": m_season},
                    })
            if abs(hs - aws) == max_margin and abs(hs - aws) >= 30:
                w_oid, w_nm = (h_oid, h_disp) if hs > aws else (a_oid, a_disp)
                signals.append({
                    "code": "SEASON_RECORD_EXTREME", "weight": 24, "entity_ids": [w_oid] if w_oid else [],
                    "summary_zh": f"{w_nm}单场净胜{abs(hs - aws)}分，创{m_season}赛季全联盟最大分差纪录",
                    "details": {"extreme_kind": "SEASON_MAX_MARGIN", "value": abs(hs - aws), "previous_extreme": prev_max_margin, "season": m_season},
                })

    if hs is not None and aws is not None and hs != aws:
        st_h = standings_context.get("home") if isinstance(standings_context.get("home"), Mapping) else {}
        st_a = standings_context.get("away") if isinstance(standings_context.get("away"), Mapping) else {}
        home_won = hs > aws
        w_oid, l_oid = (h_oid, a_oid) if home_won else (a_oid, h_oid)
        w_nm, l_nm = (h_disp, a_disp) if home_won else (a_disp, h_disp)
        w_sc, l_sc = (hs, aws) if home_won else (aws, hs)
        w_st, l_st = (st_h, st_a) if home_won else (st_a, st_h)
        venue_zh = "主场" if home_won else "客场"
        w_rk, l_rk = _exact_int_or_none(w_st.get("rank")), _exact_int_or_none(l_st.get("rank"))
        w_wp, l_wp = w_st.get("win_pct"), l_st.get("win_pct")
        is_rank_upset = w_rk is not None and l_rk is not None and (w_rk - l_rk) >= 6
        is_wp_upset = isinstance(w_wp, (int, float)) and isinstance(l_wp, (int, float)) and (float(l_wp) - float(w_wp)) >= 0.25
        if is_rank_upset or is_wp_upset:
            summ = f"排名第{w_rk}的{w_nm}{venue_zh}{w_sc}比{l_sc}爆冷击败排名第{l_rk}的{l_nm}" if (w_rk is not None and l_rk is not None) else f"{w_nm}{venue_zh}{w_sc}比{l_sc}以下克上爆冷击败{l_nm}"
            signals.append({
                "code": "UPSET_WIN", "weight": 28, "entity_ids": [x for x in (w_oid, l_oid) if x],
                "summary_zh": summ,
                "details": {"winner_org_id": w_oid, "loser_org_id": l_oid, "winner_rank": w_rk, "loser_rank": l_rk, "winner_score": w_sc, "loser_score": l_sc},
            })

    if q_inflections:
        signals.append({
            "code": "QUARTER_INFLECTION", "weight": 18, "entity_ids": [x for x in (h_oid, a_oid) if x],
            "summary_zh": "；".join(qi["summary_zh"] for qi in q_inflections[:2]),
            "details": {"inflections": q_inflections},
        })

    if hs is not None and aws is not None and hs != aws:
        for side_oid, side_nm, side_won in ((h_oid, h_disp, hs > aws), (a_oid, a_disp, aws > hs)):
            if not side_oid:
                continue
            st_hit = idx["entering_streak_by_game"].get((m_season, gid, side_oid))
            if st_hit is not None and (not t_date or st_hit[0] == t_date):
                last_res, entering_len = st_hit[1], st_hit[2]
            else:
                s_keys = idx["streak_keys_by_team"].get((m_season, side_oid)) or ()
                pos_s = bisect_left(s_keys, causal_tuple) if s_keys else 0
                if pos_s > 0:
                    last_res, entering_len = idx["streak_vals_by_team"][(m_season, side_oid)][pos_s - 1]
                else:
                    last_res, entering_len = None, 0
            if last_res is None or entering_len <= 0:
                continue
            if last_res is True and side_won and entering_len >= 3:
                signals.append({
                    "code": "STREAK_EXTENDED_OR_BROKEN", "weight": 14, "entity_ids": [side_oid],
                    "summary_zh": f"{side_nm}豪取{entering_len + 1}连胜",
                    "details": {"organization_id": side_oid, "streak_kind": "WIN_STREAK_EXTENDED", "streak_length": entering_len + 1},
                })
            elif last_res is True and not side_won and entering_len >= 4:
                signals.append({
                    "code": "STREAK_EXTENDED_OR_BROKEN", "weight": 16, "entity_ids": [side_oid],
                    "summary_zh": f"{side_nm}此前{entering_len}连胜遭终结",
                    "details": {"organization_id": side_oid, "streak_kind": "WIN_STREAK_BROKEN", "prior_streak_length": entering_len},
                })
            elif last_res is False and not side_won and entering_len >= 3:
                signals.append({
                    "code": "STREAK_EXTENDED_OR_BROKEN", "weight": 14, "entity_ids": [side_oid],
                    "summary_zh": f"{side_nm}遭遇{entering_len + 1}连败",
                    "details": {"organization_id": side_oid, "streak_kind": "LOSS_STREAK_EXTENDED", "streak_length": entering_len + 1},
                })
            elif last_res is False and side_won and entering_len >= 4:
                signals.append({
                    "code": "STREAK_EXTENDED_OR_BROKEN", "weight": 15, "entity_ids": [side_oid],
                    "summary_zh": f"{side_nm}终结此前{entering_len}连败",
                    "details": {"organization_id": side_oid, "streak_kind": "LOSS_STREAK_BROKEN", "prior_streak_length": entering_len},
                })

    signals.sort(key=lambda s: int(s.get("weight") or 0), reverse=True)
    news_value_score = min(100, max(0, 15 + sum(int(s.get("weight") or 0) for s in signals)))
    return news_value_score, signals, q_inflections


__all__ = [
    "CORPORATE_NAME_BY_ORG",
    "SHORT_TAG_BY_ORG",
    "_compare_op",
    "_parse_target_number",
    "build_game_atomic_fact_units",
    "build_research_pack_atomic_fact_units",
    "build_team_names_context",
    "check_exact_career_milestone_eligibility",
    "compute_game_news_value_signals",
    "compute_quarter_inflections",
    "resolve_analytics_person_with_meta",
    "resolve_assertions_for_dataset",
]
