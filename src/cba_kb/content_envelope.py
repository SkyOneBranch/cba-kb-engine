"""ContentEnvelope v1/v3.4 normalization & deterministic Game Context Linker (REQ-268 M3 / REQ-282 ENG-282-E0,E2).

100% Python stdlib.
Strict invariants (Evidence != Fact):
- Public short_excerpt and attributed_quotes[].quote_zh are hard-truncated to <= 80 chars.
- Governance/rights metadata (visibility, visibility_policy, rights, public_export_allowed,
  public_rights_revoked, revoked_channels) are always preserved across normalization.
- Single-game envelope hygiene (ENG-282-E2):
  * League-wide registration bulletins (/news_register/ URLs or registration summary tables) are
    excluded from single-game linked_content (even when explicit_game_id is present).
  * Single-game mentioned-club cardinality lock (<= 2 clubs): multi-game roundups mentioning >= 3
    clubs are excluded from single-game linked_content (UNLINKED_MULTI_CLUB_ROUNDUP).
- O(N) pre-indexed club->match lookup (ENG-282-E0).
"""
from __future__ import annotations

from collections import defaultdict
import copy
from datetime import date, datetime, time, timedelta, timezone
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .game_stats import build_team_org_resolver, resolve_team_org_id
from .mcp_domains.tier_guardrails import PUBLIC_EXCERPT_MAX_CHARS

_PUBLIC_EXCERPT_MAX_CHARS = PUBLIC_EXCERPT_MAX_CHARS
_ATTRIBUTED_QUOTE_MAX_CHARS = 80
_SINGLE_GAME_ORG_CARDINALITY_LOCK = 2
_SINGLE_CLUB_ELIGIBLE_ACCOUNT_TYPES = frozenset({
    "official_club",
    "official_league",
    "accredited_media",
})
_RECAP_SCORE_RE = re.compile(r"\b\d{2,3}\s*[:：\-比]\s*\d{2,3}\b")
_RECAP_STRONG_OUTCOME_RE = re.compile(r"(赛后|战报|比分|战胜|击败|力克|惜败|逆转|加时|赛果)")
_RECAP_KEYWORDS_RE = re.compile(
    r"(赛后|战报|客场|主场|惜败|战胜|击败|力克|逆转|比分|得分|篮板|助攻|加时|常规赛|季后赛|青年赛|本场|复盘|赛果|比赛)"
)
_NON_MATCH_GENERIC_RE = re.compile(r"(公益|慈善|青训营|招募|招生|签名会|球迷日|周边|商城)")
_REG_BULLETIN_TITLE_RE = re.compile(r"(国内球员注册信息|外籍球员注册信息|注册信息公示表|自由球员名单公示)")
_VISIBILITY_STRICTNESS = {
    "internal_full": 4,
    "private": 4,
    "club_scout": 3,
    "club_media": 2,
    "public_safe": 1,
    "public": 1,
}


def _parse_published_dt(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            d = date.fromisoformat(s[:10])
            dt = datetime.combine(d, time(12, 0), tzinfo=timezone.utc)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return dt.astimezone(timezone.utc)


def _parse_match_window(match_row: Mapping[str, Any]) -> Optional[Tuple[datetime, datetime, date]]:
    gdate_s = str(match_row.get("game_date") or "").strip()
    if not gdate_s:
        return None
    try:
        gdate = date.fromisoformat(gdate_s[:10])
    except ValueError:
        return None
    tz_cst = timezone(timedelta(hours=8))
    start_dt = datetime.combine(gdate, time(0, 0), tzinfo=tz_cst).astimezone(timezone.utc) - timedelta(hours=6)
    end_dt = datetime.combine(gdate + timedelta(days=1), time(23, 59, 59), tzinfo=tz_cst).astimezone(timezone.utc)
    return start_dt, end_dt, gdate


def truncate_public_excerpt(text: Any, max_chars: int = _PUBLIC_EXCERPT_MAX_CHARS) -> str:
    s = str(text or "").strip()
    limit = min(max(0, int(max_chars)), PUBLIC_EXCERPT_MAX_CHARS)
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _normalize_attributed_quotes(raw_quotes: Any) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(raw_quotes, (list, tuple)):
        return None
    out: List[Dict[str, Any]] = []
    for q in raw_quotes:
        if not isinstance(q, Mapping):
            continue
        q_txt = str(q.get("quote_zh") or q.get("quote") or q.get("text") or "").strip()
        if not q_txt:
            continue
        item: Dict[str, Any] = {
            "speaker": str(q.get("speaker") or "").strip() or None,
            "quote_zh": truncate_public_excerpt(q_txt, _ATTRIBUTED_QUOTE_MAX_CHARS),
        }
        for opt_k in ("speaker_role", "source_name", "publisher_name", "source_url"):
            if q.get(opt_k):
                item[opt_k] = str(q[opt_k]).strip()
        out.append(item)
    return out


def _canonical_source_sig(src_url: str, pub_raw: Any) -> Optional[Tuple[str, str]]:
    u = src_url.strip().rstrip("/").casefold()
    if not u:
        return None
    dt = _parse_published_dt(pub_raw)
    t_key = dt.strftime("%Y-%m-%dT%H:%M") if dt is not None else str(pub_raw or "").strip()
    return (u, t_key)


def _has_match_recap_evidence(env: Mapping[str, Any]) -> bool:
    excerpt_text = env.get("_linking_excerpt") or env.get("short_excerpt") or ""
    text = f"{env.get('title') or ''} {excerpt_text}".strip()
    if not text:
        return False
    has_score = bool(_RECAP_SCORE_RE.search(text))
    if _NON_MATCH_GENERIC_RE.search(text):
        return has_score or bool(_RECAP_STRONG_OUTCOME_RE.search(text))
    return has_score or bool(_RECAP_KEYWORDS_RE.search(text))


def _is_registration_bulletin(env: Mapping[str, Any]) -> bool:
    url_low = str(env.get("source_url") or "").strip().lower()
    if "/news_register/" in url_low:
        return True
    for k in ("content_kind", "envelope_kind", "source_kind"):
        kv = str(env.get(k) or "").strip().lower()
        if kv in ("registration_bulletin", "news_register", "registration_table"):
            return True
    title = str(env.get("title") or "").strip()
    if title and _REG_BULLETIN_TITLE_RE.search(title):
        return True
    return False


def normalize_content_envelopes(
    envelopes: Sequence[Mapping[str, Any]],
    *,
    social_posts: Sequence[Mapping[str, Any]] = (),
    news_articles: Sequence[Mapping[str, Any]] = (),
) -> List[Dict[str, Any]]:
    """Normalize ContentEnvelope v1/v3.4 rows and backwards-compatible social/news items."""
    by_id: Dict[str, Dict[str, Any]] = {}
    by_sig: Dict[Tuple[str, str], Dict[str, Any]] = {}
    out: List[Dict[str, Any]] = []

    def _ingest(raw: Mapping[str, Any], *, default_channel: str) -> None:
        if not isinstance(raw, Mapping):
            return
        env_id = str(raw.get("envelope_id") or raw.get("post_id") or raw.get("record_id") or "").strip()
        if not env_id:
            return
        src_url = str(raw.get("source_url") or raw.get("canonical_url") or raw.get("url") or "").strip()
        pub_at = raw.get("published_at")
        pub_s = str(pub_at).strip() if pub_at is not None else ""
        title = str(raw.get("title") or "").strip()
        excerpt = str(
            raw.get("short_excerpt")
            or raw.get("excerpt")
            or raw.get("summary")
            or raw.get("text")
            or raw.get("content")
            or ""
        ).strip()
        raw_linking = str(raw.get("_linking_excerpt") or "").strip()
        is_trusted_continuation = (
            bool(raw_linking)
            and len(excerpt) == PUBLIC_EXCERPT_MAX_CHARS
            and excerpt.endswith("…")
            and raw_linking.startswith(excerpt[:-1])
        )
        linking_val = raw_linking if is_trusted_continuation else (excerpt if len(excerpt) > PUBLIC_EXCERPT_MAX_CHARS else "")
        norm_quotes = _normalize_attributed_quotes(raw.get("attributed_quotes"))

        sig = _canonical_source_sig(src_url, pub_s)
        existing = by_id.get(env_id) or (by_sig.get(sig) if sig is not None else None)
        if existing is not None:
            raw_domain = str(raw.get("sensitivity_domain") or "public").strip().lower()
            if raw_domain and raw_domain != "public":
                existing["sensitivity_domain"] = raw_domain
            raw_vis = str(raw.get("visibility") or "").strip().lower()
            cur_vis = str(existing.get("visibility") or "").strip().lower()
            if _VISIBILITY_STRICTNESS.get(raw_vis, 0) > _VISIBILITY_STRICTNESS.get(cur_vis, 0):
                existing["visibility"] = raw_vis
            if raw.get("public_export_allowed") is False:
                existing["public_export_allowed"] = False
            if raw.get("public_rights_revoked") is True:
                existing["public_rights_revoked"] = True
            raw_vp = raw.get("visibility_policy")
            if isinstance(raw_vp, Mapping) and raw_vp.get("public_export_allowed") is False:
                cur_vp = existing.get("visibility_policy")
                existing["visibility_policy"] = {**(dict(cur_vp) if isinstance(cur_vp, Mapping) else {}), "public_export_allowed": False}
            raw_rights = raw.get("rights")
            if isinstance(raw_rights, Mapping) and raw_rights.get("public_export_allowed") is False:
                cur_rights = existing.get("rights")
                existing["rights"] = {**(dict(cur_rights) if isinstance(cur_rights, Mapping) else {}), "public_export_allowed": False}
            if raw.get("revoked_channels"):
                merged_ch = list(dict.fromkeys([
                    *(str(c).strip() for c in (existing.get("revoked_channels") or ()) if str(c).strip()),
                    *(str(c).strip() for c in (raw.get("revoked_channels") or ()) if str(c).strip()),
                ]))
                existing["revoked_channels"] = merged_ch
            if raw.get("capture_channels"):
                existing["capture_channels"] = list(dict.fromkeys([
                    *(str(c).strip() for c in (existing.get("capture_channels") or ()) if str(c).strip()),
                    *(str(c).strip() for c in (raw.get("capture_channels") or ()) if str(c).strip()),
                ]))
            if "independent_witness_count" in raw and "independent_witness_count" not in existing:
                existing["independent_witness_count"] = copy.deepcopy(raw["independent_witness_count"])
            if "raw_full_text" in raw and "raw_full_text" not in existing:
                existing["raw_full_text"] = copy.deepcopy(raw["raw_full_text"])
            if norm_quotes and not existing.get("attributed_quotes"):
                existing["attributed_quotes"] = norm_quotes

            if not existing.get("title") and title:
                existing["title"] = title
            if not existing.get("short_excerpt") and excerpt:
                existing["short_excerpt"] = truncate_public_excerpt(excerpt)
                if linking_val:
                    existing["_linking_excerpt"] = linking_val
            if not existing.get("explicit_game_id") and raw.get("explicit_game_id"):
                existing["explicit_game_id"] = str(raw.get("explicit_game_id")).strip()
            return

        item: Dict[str, Any] = {
            "envelope_id": env_id,
            "source_channel": str(raw.get("source_channel") or default_channel).strip(),
            "account_type": str(raw.get("account_type") or "other").strip(),
            "author_name": str(raw.get("author_name") or raw.get("author") or "").strip(),
            "published_at": pub_s or None,
            "title": title,
            "short_excerpt": truncate_public_excerpt(excerpt),
            "source_url": src_url,
            "mentioned_clubs": list(raw.get("mentioned_clubs") or ()),
            "mentioned_persons": list(raw.get("mentioned_persons") or ()),
            "explicit_game_id": str(raw.get("explicit_game_id") or "").strip() or None,
            "sensitivity_domain": str(raw.get("sensitivity_domain") or "public").strip() or "public",
        }
        if linking_val:
            item["_linking_excerpt"] = linking_val
        if norm_quotes is not None:
            item["attributed_quotes"] = norm_quotes
        for gov_key in (
            "visibility",
            "visibility_policy",
            "rights",
            "public_export_allowed",
            "public_rights_revoked",
            "revoked_channels",
            "raw_full_text",
            "origin_source_key",
            "independent_witness_count",
            "corroborating_repost_count",
            "capture_channels",
            "repost_urls",
            "usage_rights_stage",
            "person_uids",
            "organization_ids",
            "club_ids",
            "source_id",
            "source_name",
            "publisher_name",
            "epistemic_status",
            "evidence_grade",
            "authority_tier",
            "content_kind",
            "envelope_kind",
            "source_kind",
        ):
            if gov_key in raw:
                item[gov_key] = copy.deepcopy(raw[gov_key])

        by_id[env_id] = item
        if sig is not None:
            by_sig[sig] = item
        out.append(item)

    for r in envelopes or ():
        _ingest(r, default_channel="curated_workbench")
    for r in social_posts or ():
        _ingest(r, default_channel="official_social")
    for r in news_articles or ():
        _ingest(r, default_channel="news_feed")
    return out


def _extract_mentioned_orgs(
    env: Mapping[str, Any],
    *,
    team_lookup: Mapping[str, str],
    scan_tokens: Sequence[Tuple[str, str]],
) -> Set[str]:
    orgs: Set[str] = set()
    for field_k in ("mentioned_clubs", "organization_ids", "club_ids"):
        for c in env.get(field_k) or ():
            oid = resolve_team_org_id(c, resolver=team_lookup)
            if oid:
                orgs.add(oid)
    excerpt_text = env.get("_linking_excerpt") or env.get("short_excerpt") or ""
    hay = f"{env.get('title') or ''} {excerpt_text}".casefold()
    if hay.strip():
        for tok, oid in scan_tokens:
            if tok in hay:
                orgs.add(oid)
    return orgs


def link_envelopes_to_games(
    envelopes: Sequence[Mapping[str, Any]],
    match_results: Sequence[Mapping[str, Any]],
    *,
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]]]:
    """Deterministically link ContentEnvelopes to match_results in O(N) with single-game cardinality lock."""
    team_lookup = build_team_org_resolver(organizations)
    scan_tokens: List[Tuple[str, str]] = [
        (tok, oid)
        for tok, oid in team_lookup.items()
        if len(tok) >= 2 and not tok.isdigit() and not tok.startswith("org-cba-")
    ]

    matches_by_gid: Dict[str, Dict[str, Any]] = {}
    matches_by_org: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    matches_by_pair: Dict[frozenset[str], List[Dict[str, Any]]] = defaultdict(list)
    club_dates: Dict[str, List[date]] = defaultdict(list)

    for mr in match_results or ():
        if not isinstance(mr, Mapping):
            continue
        gid = str(mr.get("game_id") or "").strip()
        if not gid:
            continue
        h_oid = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), mr.get("home_team_name"), resolver=team_lookup)
        a_oid = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), mr.get("away_team_name"), resolver=team_lookup)
        win = _parse_match_window(mr)
        info = {
            "game_id": gid,
            "home_oid": h_oid,
            "away_oid": a_oid,
            "window": win,
        }
        matches_by_gid[gid] = info
        if h_oid:
            matches_by_org[h_oid].append(info)
        if a_oid and a_oid != h_oid:
            matches_by_org[a_oid].append(info)
        if h_oid and a_oid:
            matches_by_pair[frozenset((h_oid, a_oid))].append(info)
        if win is not None:
            gdate = win[2]
            if h_oid:
                club_dates[h_oid].append(gdate)
            if a_oid:
                club_dates[a_oid].append(gdate)

    linked_by_gid: Dict[str, List[Dict[str, Any]]] = {}
    annotated: List[Dict[str, Any]] = []

    for raw in envelopes or ():
        if not isinstance(raw, Mapping):
            continue
        env = dict(raw)
        linking_excerpt = env.pop("_linking_excerpt", None)
        eval_env = dict(env)
        if linking_excerpt:
            eval_env["_linking_excerpt"] = linking_excerpt

        pub_dt = _parse_published_dt(env.get("published_at"))
        if pub_dt is None:
            env["link_status"] = "UNLINKED_MISSING_TIME"
            env["linked_game_id"] = None
            env["link_rule"] = None
            env["link_confidence"] = 0.0
            annotated.append(env)
            continue

        # ENG-282-E2: Exclude /news_register/ & registration summary bulletins from single-game dossiers
        if _is_registration_bulletin(eval_env):
            env["link_status"] = "UNLINKED_REGISTRATION_BULLETIN"
            env["linked_game_id"] = None
            env["link_rule"] = None
            env["link_confidence"] = 0.0
            annotated.append(env)
            continue

        mentioned_orgs = _extract_mentioned_orgs(eval_env, team_lookup=team_lookup, scan_tokens=scan_tokens)

        # ENG-282-E2: Enforce single_game_envelope_org_cardinality_lock == 2
        if len(mentioned_orgs) > _SINGLE_GAME_ORG_CARDINALITY_LOCK:
            env["link_status"] = "UNLINKED_MULTI_CLUB_ROUNDUP"
            env["linked_game_id"] = None
            env["link_rule"] = None
            env["link_confidence"] = 0.0
            annotated.append(env)
            continue

        explicit_gid = str(env.get("explicit_game_id") or "").strip()
        if explicit_gid and explicit_gid in matches_by_gid:
            ex_info = matches_by_gid[explicit_gid]
            ex_orgs = {o for o in (ex_info.get("home_oid"), ex_info.get("away_oid")) if o}
            if mentioned_orgs and ex_orgs and not mentioned_orgs.issubset(ex_orgs):
                env["link_status"] = "UNLINKED_CLUB_MISMATCH"
                env["linked_game_id"] = None
                env["link_rule"] = None
                env["link_confidence"] = 0.0
                annotated.append(env)
                continue
            env["link_status"] = "LINKED"
            env["linked_game_id"] = explicit_gid
            env["link_rule"] = "EXACT_EXPLICIT"
            env["link_confidence"] = 1.0
            linked_by_gid.setdefault(explicit_gid, []).append(env)
            annotated.append(env)
            continue

        # Tier 2: DETERMINISTIC_DUAL_CLUB_WINDOW (strictly == 2 mentioned clubs)
        if len(mentioned_orgs) == 2:
            pair_key = frozenset(mentioned_orgs)
            dual_hits = [
                info["game_id"]
                for info in matches_by_pair.get(pair_key, ())
                if info["window"] is not None and info["window"][0] <= pub_dt <= info["window"][1]
            ]
            if len(dual_hits) == 1:
                gid = dual_hits[0]
                env["link_status"] = "LINKED"
                env["linked_game_id"] = gid
                env["link_rule"] = "DETERMINISTIC_DUAL_CLUB_WINDOW"
                env["link_confidence"] = 0.95
                linked_by_gid.setdefault(gid, []).append(env)
                annotated.append(env)
                continue
            if len(dual_hits) >= 2:
                env["link_status"] = "UNLINKED_AMBIGUOUS"
                env["linked_game_id"] = None
                env["link_rule"] = None
                env["link_confidence"] = 0.0
                annotated.append(env)
                continue

        # Tier 3: DETERMINISTIC_SINGLE_CLUB_RECAP_WINDOW (strictly == 1 mentioned club)
        acct_type = str(env.get("account_type") or "").strip()
        if (
            acct_type in _SINGLE_CLUB_ELIGIBLE_ACCOUNT_TYPES
            and len(mentioned_orgs) == 1
            and _has_match_recap_evidence(eval_env)
        ):
            sole_org = next(iter(mentioned_orgs))
            org_matches = matches_by_org.get(sole_org, ())
            single_hits = []
            in_any_window = False
            for info in org_matches:
                if info["window"] is None:
                    continue
                start_dt, end_dt, gdate = info["window"]
                if not (start_dt <= pub_dt <= end_dt):
                    continue
                in_any_window = True
                nearby = [
                    d for d in club_dates.get(sole_org, ())
                    if abs((d - gdate).days) <= 1
                ]
                if len(nearby) == 1:
                    single_hits.append(info["game_id"])
            if len(single_hits) == 1:
                gid = single_hits[0]
                env["link_status"] = "LINKED"
                env["linked_game_id"] = gid
                env["link_rule"] = "DETERMINISTIC_SINGLE_CLUB_RECAP_WINDOW"
                env["link_confidence"] = 0.85
                linked_by_gid.setdefault(gid, []).append(env)
                annotated.append(env)
                continue
            if len(single_hits) >= 2 or in_any_window:
                env["link_status"] = "UNLINKED_AMBIGUOUS"
                env["linked_game_id"] = None
                env["link_rule"] = None
                env["link_confidence"] = 0.0
                annotated.append(env)
                continue

        env["link_status"] = "UNLINKED_NO_MATCH"
        env["linked_game_id"] = None
        env["link_rule"] = None
        env["link_confidence"] = 0.0
        annotated.append(env)

    return linked_by_gid, annotated
