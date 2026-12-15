"""League-wide explainable identity candidate scorer & B1/B2 cluster exporter v2 (REQ-275 / REQ-280).

Read-only CLI helper:
- Track B1 (`B1_ACTIVE_BRIDGE`): scores UNDECIDED rows against known PERS-* records
  using name, exact YYYY-MM-DD birth_date (including entity-bounded player-clause
  extraction from whitepaper `evidence_chunks.jsonl`, `grassroots_registrations_2025.jsonl`,
  and `external_entity_ids.jsonl` with zero cross-player bleed and multi-date ambiguity veto),
  height_cm, and club timeline overlap.
- Track B2 (`B2_RETIRED_SINGLE_CLUB_CLUSTER` / `B2_RETIRED_CROSS_CLUB_REVIEW`): clusters
  remaining retired/historical UNDECIDED rows across the full league by normalized name
  before applying `--clubs` filtering, minting deterministic `PERS-HIST-<16hex>` seed proposals
  only for zero-conflict single-club clusters while routing cross-club homonyms or conflicting
  attributes to manual review.
Emits `.draft.jsonl` with `signed_by: ""` and `resolve_ten_year_master_row_bridges`-compatible
fields for manual human signing; NEVER auto-merges or mutates `person_registry.json`.

Human Signing & Revocation Protocol (B1 & B2):
1. Sign: populate `signed_by` (matching `[A-Za-z0-9_.@-]{2,64}`) and `signed_at` (UTC/offset ISO-8601 instant).
2. Attest evidence: populate `evidence_raw_sha256` with a 64-hex SHA-256 present in the batch's verified evidence manifest
   (B2 drafts default `evidence_raw_sha256` to `""` unless unambiguously present on member rows; evidence verification is never bypassed).
3. Apply: feed signed rows in `resolver_decisions.jsonl`; B2 `member_record_keys` expand while keeping stable parent `decision_id`.
4. Revoke: submit an unmerge entry with `decision_id` (`CAND-280-B2-xxxxx`) to revoke the entire cluster, or pass `record_key`
   (optionally paired with `decision_id`) to revoke an individual member row without order sensitivity.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .game_analytics import validate_calendar_birth_date

_ISO_DATE_RE = re.compile(r"\b((?:19[4-9]\d|20\d{2})-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))\b")
_CN_DATE_RE = re.compile(r"((?:19[4-9]\d|20\d{2}))年(0?[1-9]|1[0-2])月(0?[1-9]|[12]\d|3[01])日")
_CLAUSE_SPLIT_RE = re.compile(r"[;；。\r\n]+")
_NON_PERSON_TOKEN_PREFIX_RE = (
    r"(?:出生|生日|生于|身高|体重|司职|位置|号码|籍贯|民族|国籍|球衣|注册|合同|现效力|曾效力|选秀|年龄|赛季|"
    r"场均|出战|加盟|签约|转会|租借|体测|臂展|摸高|另载|又载|或载|一说|其中|备注|注|前锋|后卫|中锋|大前锋|"
    r"小前锋|控球后卫|得分后卫|组织后卫|内线|外线|球员|队长|主帅|主教练|助理教练|教练|外援|内援|新秀|青年队|"
    r"一队|男篮|中国|birth|dob|born|height|weight)"
)
_NEXT_PERSON_ENTRY_RE = re.compile(
    r"[，,、/|]\s*(?!" + _NON_PERSON_TOKEN_PREFIX_RE + r")"
    r"[^\s，,、：:（()）0-9]{2,12}"
    r"(?:[：:\s（(，,]{1,6})"
    r"(?:出生|生日|生于|身高|体重|司职|位置|号码|球衣|籍贯|dob|birth|born|(?:19|20)\d{2}[-年])",
    re.IGNORECASE,
)
_BIRTH_PRE_CUE_RE = re.compile(
    r"(?:出生日期|出生年月|出生|生日|生于|dob|born|birth(?:\s*date)?)\s*[：:为是于（(\s]{0,4}$",
    re.IGNORECASE,
)
_BIRTH_POST_CUE_RE = re.compile(r"^\s*[）)]?\s*(?:出生|生人|生(?![涯效活]))", re.IGNORECASE)
_NON_BIRTH_PRE_RE = re.compile(
    r"(?:加盟|签约|注册|转会|续约|租借|离队|退役|首秀|入选|受伤|手术|复出|公示|官宣|合同|到期|生效|解约|选秀|夺冠|开赛|完赛|比赛)\s*[：:于在为是]?\s*$"
)
_NON_BIRTH_POST_RE = re.compile(
    r"^\s*[）)]?\s*(?:正式|官宣|宣布|完成|起|开始)?\s*(?:加盟|签约|注册|转会|续约|租借|离队|退役|首秀|入选|受伤|手术|复出|公示|官宣|到期|生效|解约|选秀|夺冠|开赛|完赛)"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_AUTHORITATIVE_NAMES = frozenset({
    "person_registry.json",
    "organization_profiles.json",
    "identity_registry.json",
    "person_bio_profiles.json",
    "master_rows.jsonl",
    "foreign_rows.jsonl",
    "club_season_roster_ledger.jsonl",
    "external_entity_ids.jsonl",
    "roster_change_events.jsonl",
    "evidence_chunks.jsonl",
    "grassroots_registrations_2025.jsonl",
    "resolver_decisions.jsonl",
})


def _norm(val: Any) -> str:
    return str(val or "").strip().casefold()


def _valid_iso_bday(ymd: str, *, reference_date: Any = None) -> Optional[str]:
    return validate_calendar_birth_date(ymd, reference_date=reference_date)


def _parse_height(val: Any) -> Optional[float]:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
        return float(val)
    if isinstance(val, str):
        s = val.strip().replace("cm", "").strip()
        try:
            v = float(s)
            return v if v > 0 else None
        except ValueError:
            return None
    return None


def _person_orgs(person: Mapping[str, Any]) -> set[str]:
    orgs: set[str] = set()
    for k in ("organization_id", "primary_organization_id"):
        v = str(person.get(k) or "").strip()
        if v:
            orgs.add(v)
    for t in person.get("role_tenures") or ():
        if isinstance(t, Mapping) and t.get("organization_id"):
            orgs.add(str(t["organization_id"]).strip())
    return orgs


def _extract_birth_dates_with_spans(snippet: str, *, reference_date: Any = None) -> List[tuple[int, int, str]]:
    """Extract only dates explicitly anchored by birth-date cues and free of transaction/event verbs."""
    raw_candidates: List[tuple[int, int, str]] = []
    seen: set[tuple[int, str]] = set()
    for m in _ISO_DATE_RE.finditer(snippet):
        v = _valid_iso_bday(m.group(1), reference_date=reference_date)
        if v and (m.start(), v) not in seen:
            seen.add((m.start(), v))
            raw_candidates.append((m.start(), m.end(), v))
    for m in _CN_DATE_RE.finditer(snippet):
        cand = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        v = _valid_iso_bday(cand, reference_date=reference_date)
        if v and (m.start(), v) not in seen:
            seen.add((m.start(), v))
            raw_candidates.append((m.start(), m.end(), v))
    raw_candidates.sort(key=lambda item: item[0])

    verified: List[tuple[int, int, str]] = []
    for start, end, v in raw_candidates:
        pre = snippet[max(0, start - 18) : start]
        post = snippet[end : min(len(snippet), end + 14)]
        if _NON_BIRTH_PRE_RE.search(pre) or _NON_BIRTH_POST_RE.search(post):
            continue
        if _BIRTH_PRE_CUE_RE.search(pre) or _BIRTH_POST_CUE_RE.search(post):
            verified.append((start, end, v))
    return verified


def _truncate_at_next_entity_boundary(
    tail: str,
    *,
    current_name: str,
    known_entity_names: Sequence[str],
) -> str:
    """Truncate post-name snippet right before any subsequent player entity while keeping same-person conflict clauses."""
    cut = len(tail)
    tail_cf = tail.casefold()

    # 1. Cut at any known distinct player name appearing after current_name
    for other in known_entity_names:
        if other == current_name or len(other) < 2:
            continue
        idx_o = tail_cf.find(other)
        if idx_o >= 0 and idx_o < cut:
            cut = idx_o

    # 2. Cut at syntactic `<comma> <UnknownPersonName> <colon/space/paren> <bio-attribute/date>` boundary
    m_next = _NEXT_PERSON_ENTRY_RE.search(tail)
    if m_next and m_next.start() < cut:
        cut = m_next.start()

    return tail[:cut]


def extract_corroborated_birth_dates_by_name(
    *,
    target_names: Iterable[str],
    all_entity_names: Iterable[str] = (),
    evidence_chunks: Sequence[Mapping[str, Any]] = (),
    grassroots_rows: Sequence[Mapping[str, Any]] = (),
    external_id_rows: Sequence[Mapping[str, Any]] = (),
    reference_date: Any = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Extract traceable YYYY-MM-DD birth dates per normalized player name with strict entity-boundary isolation."""
    norm_targets = {_norm(n) for n in target_names if _norm(n)}
    by_name: Dict[str, List[Dict[str, Any]]] = {n: [] for n in norm_targets}
    if not norm_targets:
        return by_name

    known_names = sorted(
        norm_targets | {_norm(n) for n in (all_entity_names or ()) if len(_norm(n)) >= 2},
        key=len,
        reverse=True,
    )

    for chunk in evidence_chunks or ():
        if not isinstance(chunk, Mapping):
            continue
        text = str(chunk.get("text") or chunk.get("content") or "").strip()
        if not text:
            continue
        chunk_id = str(chunk.get("chunk_id") or "").strip()
        raw_sha = str(chunk.get("raw_sha256") or chunk.get("evidence_raw_sha256") or "").strip()
        source_page = chunk.get("source_page")
        source_url = str(chunk.get("source_url") or "").strip()

        for clause in _CLAUSE_SPLIT_RE.split(text):
            clause_stripped = clause.strip()
            if not clause_stripped:
                continue
            clause_cf = clause_stripped.casefold()
            for t_name in norm_targets:
                search_from = 0
                while True:
                    pos = clause_cf.find(t_name, search_from)
                    if pos < 0:
                        break
                    name_end = pos + len(t_name)
                    search_from = name_end
                    raw_tail = clause_stripped[name_end : name_end + 96]
                    window = _truncate_at_next_entity_boundary(
                        raw_tail,
                        current_name=t_name,
                        known_entity_names=known_names,
                    )
                    dates_in_window = [d for _, _, d in _extract_birth_dates_with_spans(window, reference_date=reference_date)]
                    if not dates_in_window:
                        continue
                    # Record every distinct birth-date claim in this person's bounded window so multi-date
                    # conflicts (e.g. '出生日期 X，另载出生日期 Y') trigger corroboration_ambiguous=True & 0 boost.
                    for bday in dict.fromkeys(dates_in_window):
                        rec = {
                            "birth_date": bday,
                            "source_kind": "EVIDENCE_CHUNK",
                            "chunk_id": chunk_id,
                            "evidence_raw_sha256": raw_sha,
                            "source_page": source_page,
                            "source_url": source_url,
                        }
                        if rec not in by_name[t_name]:
                            by_name[t_name].append(rec)

    for gr in grassroots_rows or ():
        if not isinstance(gr, Mapping):
            continue
        g_name = _norm(gr.get("canonical_name") or gr.get("player") or gr.get("player_name"))
        g_bday = _valid_iso_bday(str(gr.get("birth_date") or "").strip(), reference_date=reference_date)
        if g_name in by_name and g_bday:
            rec = {
                "birth_date": g_bday,
                "source_kind": "GRASSROOTS_REGISTRATION",
                "chunk_id": str(gr.get("record_key") or gr.get("person_uid") or ""),
                "evidence_raw_sha256": str(gr.get("evidence_raw_sha256") or ""),
                "source_page": None,
                "source_url": str(gr.get("source_url") or ""),
            }
            if rec not in by_name[g_name]:
                by_name[g_name].append(rec)

    for ex in external_id_rows or ():
        if not isinstance(ex, Mapping):
            continue
        e_name = _norm(ex.get("canonical_name") or ex.get("player") or ex.get("player_name"))
        e_bday = _valid_iso_bday(str(ex.get("birth_date") or "").strip(), reference_date=reference_date)
        if e_name in by_name and e_bday:
            rec = {
                "birth_date": e_bday,
                "source_kind": "EXTERNAL_ENTITY_ID",
                "chunk_id": str(ex.get("wikidata_qid") or ex.get("fiba_id") or ex.get("person_uid") or ""),
                "evidence_raw_sha256": str(ex.get("evidence_raw_sha256") or ""),
                "source_page": None,
                "source_url": str(ex.get("source_url") or ""),
            }
            if rec not in by_name[e_name]:
                by_name[e_name].append(rec)

    return by_name


def score_unresolved_identity_candidates(
    *,
    undecided_rows: Sequence[Mapping[str, Any]],
    persons: Sequence[Mapping[str, Any]],
    bio_profiles: Mapping[str, Mapping[str, Any]],
    external_entity_ids: Mapping[str, Mapping[str, Any]] = (),  # type: ignore[assignment]
    corroborated_birth_dates_by_name: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
    min_score: float = 0.25,
    reference_date: Any = None,
) -> List[Dict[str, Any]]:
    """Score unresolved rows against known persons (Track B1) with explainable feature breakdown."""
    ext_map: Mapping[str, Mapping[str, Any]] = external_entity_ids if isinstance(external_entity_ids, Mapping) else {}
    corroborated_map = corroborated_birth_dates_by_name or {}
    results: List[Dict[str, Any]] = []
    cand_seq = 0

    for idx, row in enumerate(undecided_rows or ()):
        if not isinstance(row, Mapping):
            continue
        r_name = _norm(row.get("player") or row.get("player_name") or row.get("canonical_name"))
        if not r_name:
            continue
        r_bday = _valid_iso_bday(str(row.get("birth_date") or "").strip(), reference_date=reference_date) or ""
        r_height = _parse_height(row.get("height_cm"))
        r_org = str(row.get("organization_id") or "").strip()
        r_key = str(row.get("record_key") or f"UNDECIDED-{idx:04d}").strip()
        corroborated_list = [dict(c) for c in (corroborated_map.get(r_name) or ())]
        corroborated_dates = {
            str(c.get("birth_date") or "").strip()
            for c in corroborated_list
            if _valid_iso_bday(str(c.get("birth_date") or "").strip(), reference_date=reference_date)
        }
        ambiguous_corroboration = len(corroborated_dates) > 1

        scored_for_row: List[Dict[str, Any]] = []
        for p in persons or ():
            if not isinstance(p, Mapping):
                continue
            uid = str(p.get("person_uid") or "").strip()
            if not uid or uid.upper().startswith("PERS-GRASS-"):
                continue
            p_names = {_norm(p.get("canonical_name"))} | {_norm(a) for a in (p.get("aliases") or ()) if a}
            name_score = 0.40 if r_name in p_names else 0.0
            if name_score == 0.0:
                continue

            bio = bio_profiles.get(uid) or {}
            ext = ext_map.get(uid) or {}
            p_bday = _valid_iso_bday(str(bio.get("birth_date") or ext.get("birth_date") or p.get("birth_date") or "").strip(), reference_date=reference_date) or ""
            effective_bday = r_bday
            matched_ev_sha = ""
            if r_bday and p_bday:
                bday_score = 0.35 if r_bday == p_bday else -0.25
            elif not r_bday and p_bday and corroborated_dates:
                if ambiguous_corroboration:
                    # Conflicting multi-date corroboration is held for human review with 0 boost
                    bday_score = 0.0
                    effective_bday = ""
                elif p_bday in corroborated_dates:
                    bday_score = 0.35
                    effective_bday = p_bday
                    matched_ev_sha = next(
                        (
                            str(c.get("evidence_raw_sha256") or "").strip()
                            for c in corroborated_list
                            if str(c.get("birth_date") or "").strip() == p_bday
                            and str(c.get("evidence_raw_sha256") or "").strip()
                        ),
                        "",
                    )
                else:
                    bday_score = -0.25
            else:
                bday_score = 0.0

            p_height = _parse_height(bio.get("height_cm") or p.get("height_cm"))
            if r_height is not None and p_height is not None:
                diff = abs(r_height - p_height)
                height_score = 0.10 if diff <= 2.0 else (0.04 if diff <= 5.0 else -0.10)
            else:
                height_score = 0.0

            p_orgs = _person_orgs(p)
            club_score = 0.15 if (r_org and r_org in p_orgs) else 0.0

            total = round(max(0.0, min(1.0, name_score + bday_score + height_score + club_score)), 4)
            if total >= min_score:
                cand_seq += 1
                cid = f"CAND-280-B1-{hashlib.sha256(f'B1|{r_key}|{uid}'.encode('utf-8')).hexdigest()[:10]}"
                src_pname = str(row.get("player") or row.get("player_name") or "")
                scored_for_row.append(
                    {
                        "candidate_id": cid,
                        "decision_id": cid,
                        "track": "B1_ACTIVE_BRIDGE",
                        "decision": "BRIDGE_EXISTING_PERS",
                        "bridge_scope": "TEN_YEAR_MASTER_ROW",
                        "source_row_key": r_key,
                        "record_key": r_key,
                        "source_player_name": src_pname,
                        "player_name": src_pname,
                        "source_season": row.get("season"),
                        "season": row.get("season"),
                        "source_organization_id": r_org or None,
                        "organization_id": r_org or None,
                        "effective_birth_date": effective_bday or None,
                        "corroborated_birth_dates": corroborated_list,
                        "corroboration_ambiguous": ambiguous_corroboration,
                        "target_person_uid": uid,
                        "target_uid": uid,
                        "target_canonical_name": str(p.get("canonical_name") or ""),
                        "evidence_raw_sha256": matched_ev_sha,
                        "score": total,
                        "score_breakdown": {
                            "name_match": name_score,
                            "birth_date_match": bday_score,
                            "height_match": height_score,
                            "club_timeline_match": club_score,
                        },
                        "signed_by": "",
                        "signed_at": "",
                        "requires_human_signature": True,
                        "auto_merged": False,
                    }
                )
        scored_for_row.sort(key=lambda item: (-item["score"], item["target_person_uid"]))
        results.extend(scored_for_row[:3])
    return results


def build_retired_identity_clusters(
    *,
    undecided_rows: Sequence[Mapping[str, Any]],
    b1_candidates: Sequence[Mapping[str, Any]],
    b1_exclude_threshold: float = 0.75,
) -> List[Dict[str, Any]]:
    """Cluster non-active UNDECIDED historical rows into single-club seeds vs cross-club review."""
    bridged_row_keys = {
        str(c.get("source_row_key") or "").strip()
        for c in (b1_candidates or ())
        if isinstance(c, Mapping) and float(c.get("score") or 0.0) >= b1_exclude_threshold
    }

    by_name: Dict[str, List[tuple[str, Mapping[str, Any]]]] = {}
    for idx, row in enumerate(undecided_rows or ()):
        if not isinstance(row, Mapping):
            continue
        r_key = str(row.get("record_key") or f"UNDECIDED-{idx:04d}").strip()
        if r_key in bridged_row_keys:
            continue
        r_name = _norm(row.get("player") or row.get("player_name") or row.get("canonical_name"))
        if not r_name:
            continue
        by_name.setdefault(r_name, []).append((r_key, row))

    clusters: List[Dict[str, Any]] = []
    seq = 0
    for r_name in sorted(by_name.keys()):
        entries = by_name[r_name]
        display_name = str(
            entries[0][1].get("player")
            or entries[0][1].get("player_name")
            or entries[0][1].get("canonical_name")
            or r_name
        ).strip()
        member_keys = [rk for rk, _ in sorted(entries, key=lambda pair: (str(pair[1].get("season") or ""), pair[0]))]
        orgs = sorted({str(r.get("organization_id") or "").strip() for _, r in entries if str(r.get("organization_id") or "").strip()})
        seasons = sorted({str(r.get("season") or "").strip() for _, r in entries if str(r.get("season") or "").strip()})
        bdays = sorted({str(r.get("birth_date") or "").strip() for _, r in entries if str(r.get("birth_date") or "").strip()})
        heights = [h for h in (_parse_height(r.get("height_cm")) for _, r in entries) if h is not None]

        has_bday_conflict = len(bdays) > 1
        has_height_conflict = (max(heights) - min(heights) > 5.0) if len(heights) >= 2 else False
        seq += 1
        cid_seed = f"B2|{r_name}|{'|'.join(orgs)}|{'|'.join(member_keys)}"
        cid = f"CAND-280-B2-{hashlib.sha256(cid_seed.encode('utf-8')).hexdigest()[:10]}"

        if len(orgs) == 1 and not has_bday_conflict and not has_height_conflict:
            org_id = orgs[0]
            first_season = seasons[0] if seasons else ""
            seed_hex = hashlib.sha256(f"{r_name}|{org_id}|{first_season}".encode("utf-8")).hexdigest()[:16]
            hist_uid = f"PERS-HIST-{seed_hex}"
            member_shas = sorted({
                str(r.get("evidence_raw_sha256") or r.get("raw_sha256") or r.get("evidence_sha256") or "").strip().lower()
                for _, r in entries
                if _SHA256_HEX_RE.fullmatch(str(r.get("evidence_raw_sha256") or r.get("raw_sha256") or r.get("evidence_sha256") or "").strip().lower())
            })
            clusters.append(
                {
                    "candidate_id": cid,
                    "decision_id": cid,
                    "track": "B2_RETIRED_SINGLE_CLUB_CLUSTER",
                    "decision": "MINT_HISTORICAL_SEED_AND_BRIDGE",
                    "bridge_scope": "TEN_YEAR_MASTER_ROW",
                    "source_player_name": display_name,
                    "player_name": display_name,
                    "source_organization_id": org_id,
                    "organization_id": org_id,
                    "organizations": orgs,
                    "seasons": seasons,
                    "member_record_keys": member_keys,
                    "member_count": len(member_keys),
                    "target_person_uid": hist_uid,
                    "target_uid": hist_uid,
                    "target_canonical_name": display_name,
                    "evidence_raw_sha256": member_shas[0] if len(member_shas) == 1 else "",
                    "requires_verified_evidence_sha256": True,
                    "signing_requirements": ["signed_by", "signed_at", "evidence_raw_sha256"],
                    "revocation_semantics": {
                        "cluster_revoke_by": "decision_id",
                        "member_revoke_by": "record_key",
                    },
                    "score": 0.85 if len(member_keys) >= 2 else 0.75,
                    "signed_by": "",
                    "signed_at": "",
                    "requires_human_signature": True,
                    "auto_merged": False,
                }
            )
        else:
            reason = "CROSS_CLUB_HOMONYM" if len(orgs) > 1 else ("MISSING_ORGANIZATION" if not orgs else "ATTRIBUTE_CONFLICT")
            clusters.append(
                {
                    "candidate_id": cid,
                    "decision_id": cid,
                    "track": "B2_RETIRED_CROSS_CLUB_REVIEW",
                    "decision": "MANUAL_SPLIT_REVIEW_REQUIRED",
                    "bridge_scope": "TEN_YEAR_MASTER_ROW",
                    "review_reason": reason,
                    "source_player_name": display_name,
                    "player_name": display_name,
                    "source_organization_id": orgs[0] if len(orgs) == 1 else None,
                    "organization_id": orgs[0] if len(orgs) == 1 else None,
                    "organizations": orgs,
                    "seasons": seasons,
                    "member_record_keys": member_keys,
                    "member_count": len(member_keys),
                    "target_person_uid": None,
                    "target_uid": None,
                    "target_canonical_name": display_name,
                    "score": 0.40,
                    "signed_by": "",
                    "signed_at": "",
                    "requires_human_signature": True,
                    "auto_merged": False,
                }
            )
    return clusters


def _read_jsonl_if_exists(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if path.is_file():
        for ln in path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                if isinstance(obj, Mapping):
                    rows.append(dict(obj))
    return rows


def export_scored_identity_candidates_file(
    input_dir: Path | str,
    output_path: Path | str,
    *,
    min_score: float = 0.25,
    include_retired_clusters: bool = False,
    clubs: Optional[Sequence[str]] = None,
    history_dirs: Sequence[Path | str] = (),
) -> Dict[str, Any]:
    """Read-only export of B1 active bridges and optional B2 retired clusters to a .draft.jsonl file."""
    in_dir = Path(input_dir).resolve()
    out_file = Path(output_path)
    resolved_out = out_file.resolve()

    if resolved_out.name.lower() in _AUTHORITATIVE_NAMES or (
        resolved_out.parent == in_dir and resolved_out.exists()
    ):
        raise ValueError(f"REFUSE_OVERWRITE_AUTHORITATIVE_FILE: {out_file}")
    if out_file.exists() or out_file.is_symlink():
        raise ValueError(f"REFUSE_OVERWRITE_EXISTING_FILE: {out_file}")
    if not out_file.name.lower().endswith(".draft.jsonl"):
        raise ValueError(f"INVALID_CANDIDATE_DRAFT_OUTPUT_SUFFIX: must end with .draft.jsonl ({out_file.name})")

    search_roots = [in_dir, *(Path(h).resolve() for h in (history_dirs or ()))]

    persons: List[Dict[str, Any]] = []
    seen_uids: set[str] = set()
    all_known_names: set[str] = set()
    for root in search_roots:
        reg_path = root / "person_registry.json"
        if reg_path.is_file():
            reg_doc = json.loads(reg_path.read_text(encoding="utf-8"))
            for p in reg_doc.get("persons") or []:
                if isinstance(p, Mapping):
                    uid = str(p.get("person_uid") or "").strip()
                    if p.get("canonical_name"):
                        all_known_names.add(_norm(p.get("canonical_name")))
                    for al in p.get("aliases") or ():
                        if al:
                            all_known_names.add(_norm(al))
                    if uid and uid not in seen_uids:
                        seen_uids.add(uid)
                        persons.append(dict(p))

    bio_profiles: Dict[str, Dict[str, Any]] = {}
    for root in reversed(search_roots):
        bio_path = root / "person_bio_profiles.json"
        if bio_path.is_file():
            bio_doc = json.loads(bio_path.read_text(encoding="utf-8"))
            profs = bio_doc.get("profiles")
            if isinstance(profs, list):
                for pr in profs:
                    if isinstance(pr, Mapping) and pr.get("person_uid"):
                        bio_profiles[str(pr["person_uid"]).strip()] = dict(pr)
                        if pr.get("canonical_name"):
                            all_known_names.add(_norm(pr.get("canonical_name")))
            elif isinstance(profs, Mapping):
                for k, pr in profs.items():
                    if isinstance(pr, Mapping):
                        bio_profiles[str(k).strip()] = dict(pr)
                        if pr.get("canonical_name"):
                            all_known_names.add(_norm(pr.get("canonical_name")))

    ext_ids: Dict[str, Dict[str, Any]] = {}
    ext_rows_all: List[Dict[str, Any]] = []
    evidence_chunks_all: List[Dict[str, Any]] = []
    grassroots_all: List[Dict[str, Any]] = []
    for root in search_roots:
        for obj in _read_jsonl_if_exists(root / "external_entity_ids.jsonl"):
            ext_rows_all.append(obj)
            if obj.get("person_uid"):
                ext_ids.setdefault(str(obj["person_uid"]).strip(), obj)
        evidence_chunks_all.extend(_read_jsonl_if_exists(root / "evidence_chunks.jsonl"))
        for gr in _read_jsonl_if_exists(root / "grassroots_registrations_2025.jsonl"):
            grassroots_all.append(gr)
            gn = _norm(gr.get("canonical_name") or gr.get("player") or gr.get("player_name"))
            if gn:
                all_known_names.add(gn)

    undecided: List[Dict[str, Any]] = []
    seen_rkeys: set[str] = set()
    for root in search_roots:
        for obj in _read_jsonl_if_exists(root / "master_rows.jsonl"):
            mn = _norm(obj.get("player") or obj.get("player_name") or obj.get("canonical_name"))
            if mn:
                all_known_names.add(mn)
            if str(obj.get("identity_track") or "").strip().upper() == "UNDECIDED":
                rk = str(obj.get("record_key") or "").strip()
                if rk and rk in seen_rkeys:
                    continue
                if rk:
                    seen_rkeys.add(rk)
                undecided.append(obj)

    undecided_names = {
        _norm(r.get("player") or r.get("player_name") or r.get("canonical_name"))
        for r in undecided
    }
    ref_horizon: Any = None
    for root in search_roots:
        cp_path = root / "operational_checkpoint.json"
        if cp_path.is_file():
            try:
                cp_doc = json.loads(cp_path.read_text(encoding="utf-8"))
                if isinstance(cp_doc, Mapping) and cp_doc.get("observed_until"):
                    ref_horizon = cp_doc.get("observed_until")
                    break
            except ValueError:
                pass

    corroborated_by_name = extract_corroborated_birth_dates_by_name(
        target_names=undecided_names,
        all_entity_names=all_known_names,
        evidence_chunks=evidence_chunks_all,
        grassroots_rows=grassroots_all,
        external_id_rows=ext_rows_all,
        reference_date=ref_horizon,
    )

    b1_candidates = score_unresolved_identity_candidates(
        undecided_rows=undecided,
        persons=persons,
        bio_profiles=bio_profiles,
        external_entity_ids=ext_ids,
        corroborated_birth_dates_by_name=corroborated_by_name,
        min_score=min_score,
        reference_date=ref_horizon,
    )

    b2_clusters: List[Dict[str, Any]] = []
    if include_retired_clusters:
        b2_clusters = build_retired_identity_clusters(
            undecided_rows=undecided,
            b1_candidates=b1_candidates,
        )

    club_filter = {str(c).strip() for c in (clubs or ()) if str(c).strip()}
    if club_filter:
        b1_candidates = [
            c for c in b1_candidates
            if str(c.get("source_organization_id") or "").strip() in club_filter
        ]
        b2_clusters = [
            c for c in b2_clusters
            if club_filter.intersection(set(c.get("organizations") or ()))
            or str(c.get("source_organization_id") or "").strip() in club_filter
        ]

    exported_rows = [*b1_candidates, *b2_clusters]
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in exported_rows),
        encoding="utf-8",
    )
    return {
        "undecided_rows_scanned": len(undecided),
        "b1_candidates_exported": len(b1_candidates),
        "b2_clusters_exported": len(b2_clusters),
        "candidates_exported": len(exported_rows),
        "output_filename": out_file.name,
        "auto_merged": False,
    }
