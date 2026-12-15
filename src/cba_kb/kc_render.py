"""PR-B (Issue #220) CANDIDATE renderings — offline/synthetic only.

No format in this module is described as readable by the Drive
connector. Readability is NOT_VERIFIED until separately authorized
Phase-2 measurement (see MEASUREMENT_PROTOCOL). A rendering without
its end marker is an explicit error, never a silent truncation: the
parser raises instead of returning partial content as complete.

Repair round 1 (Q2 FAIL response): the markdown/text check now
requires the marker as the LAST non-empty line (an embedded occurrence
no longer counts); render_catalog raises on incomplete input instead
of stamping it complete; render_passage_doc requires the caller to
assert evidence_verified=True, otherwise it raises.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .aliases import format_club_team_display
from .kc_projection import KcError
from .kc_visibility import validate_card_visibility, verify_public_safe_card_text
from .person_registry import CHRONICLER_ROLES, format_role_zh
from .stats import CORE_SEASON_STATS_COLUMNS

READABILITY_STATUS = "NOT_VERIFIED_PENDING_PHASE_2"


def _safe_filename_part(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"UNSAFE_FILENAME_PART:{label}")
    cleaned = value.strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or ".." in cleaned
    ):
        raise ValueError(f"UNSAFE_FILENAME_PART:{label}")
    return "_".join(cleaned.split())


def research_card_consumer_filename(player_name: str, player_id: str, season: str) -> str:
    """Build self-describing Chinese consumer filename for promoted research cards."""
    safe_name = _safe_filename_part(player_name, "player_name")
    safe_id = _safe_filename_part(player_id, "player_id")
    safe_season = _safe_filename_part(season, "season")
    return f"研究卡_{safe_name}_{safe_id}_{safe_season}_CURRENT.md"


def research_card_public_consumer_filename(player_name: str, player_id: str, season: str) -> str:
    """Build self-describing Chinese consumer filename for public_safe research cards."""
    safe_name = _safe_filename_part(player_name, "player_name")
    safe_id = _safe_filename_part(player_id, "player_id")
    safe_season = _safe_filename_part(season, "season")
    return f"研究卡_{safe_name}_{safe_id}_{safe_season}_PUBLIC_CURRENT.md"


def slice_consumer_filename(
    player_name: str, player_id: str, season: str, match_type: str = "REGULAR"
) -> str:
    """Build self-describing Chinese consumer filename for promoted stats slices."""
    safe_name = _safe_filename_part(player_name, "player_name")
    safe_id = _safe_filename_part(player_id, "player_id")
    safe_season = _safe_filename_part(season, "season")
    safe_mt = _safe_filename_part(match_type, "match_type")
    return f"研究切片_{safe_name}_{safe_id}_{safe_season}_{safe_mt}_CURRENT.md"


_SEASON_METRIC_SHORT_LABELS: Dict[str, str] = {
    "games_played": "GP",
    "games_started": "GS",
    "minutes_per_game": "MIN",
    "points_per_game": "PTS",
    "rebounds_per_game": "REB",
    "assists_per_game": "AST",
    "steals_per_game": "STL",
    "blocks_per_game": "BLK",
    "turnovers_per_game": "TOV",
    "field_goals_percentage": "FG%",
    "three_point_percentage": "3P%",
    "free_throws_percentage": "FT%",
}


def _match_type_sort_rank(match_type: Any) -> int:
    mt = str(match_type or "").strip().upper()
    if mt in ("REGULAR", "1", "常规赛"):
        return 0
    if mt in ("PLAYOFFS", "2", "季后赛"):
        return 1
    return 2


def _scope_sort_rank(scope: Any) -> int:
    sc = str(scope or "").strip().upper()
    if sc == "WHOLE_SEASON":
        return 0
    if sc == "TEAM_SPLIT":
        return 1
    return 2


def _fmt_season_metric(val: Any) -> str:
    if val is None:
        return "UNKNOWN"
    return str(val)


def _render_season_stats_table_lines(
    rows: List[Dict[str, Any]],
    *,
    is_public: bool = False,
) -> List[str]:
    valid_rows = [r for r in rows if isinstance(r, dict)]
    if not valid_rows:
        return []
    sorted_rows = sorted(
        valid_rows,
        key=lambda r: (
            _match_type_sort_rank(r.get("match_type")),
            _scope_sort_rank(r.get("scope")),
            str(r.get("team_name") or r.get("team_id") or ""),
            str(r.get("record_id") or ""),
        ),
    )
    metric_headers = [_SEASON_METRIC_SHORT_LABELS[col] for col in CORE_SEASON_STATS_COLUMNS]
    headers = ["Match Type", "Scope", "Team", *metric_headers, "Captured At"]
    if not is_public:
        headers.append("Locator")
    table_lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for row in sorted_rows:
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else row
        mt = str(row.get("match_type") or "-")
        sc = str(row.get("scope") or "-")
        team = str(row.get("team_name") or row.get("team_id") or "-")
        cap = str(row.get("captured_at") or "-")
        metric_vals = [_fmt_season_metric(metrics.get(col)) for col in CORE_SEASON_STATS_COLUMNS]
        cells = [mt, sc, team, *metric_vals, cap]
        if not is_public:
            loc = str(row.get("locator") or row.get("record_id") or "-")
            cells.append(loc)
        table_lines.append("| " + " | ".join(cells) + " |")
    return table_lines


_TEN_SOURCES_RE = re.compile(r"10[\s_-]+sources", re.IGNORECASE)
_FENCED_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
_TILDE_FENCED_BLOCK_RE = re.compile(r"~~~.*?~~~", re.DOTALL)
_INTERNAL_CLUE_MARKER_RE = re.compile(r"\[INTERNAL_CLUE_ONLY[^\]]*\]", re.IGNORECASE)
_INTERNAL_ID_TOKEN_RE = re.compile(
    r"(?:\bdoc:[A-Za-z0-9_.:-]+|\b(?:prior_doc_id|new_doc_id|prior_record_id|new_record_id|doc_id)\s*[:=]\s*[^\s,;)\]]+|\b(?:prior_doc_id|new_doc_id|prior_record_id|new_record_id)\b)",
    re.IGNORECASE,
)
_PRIVATE_URI_TOKEN_RE = re.compile(r"(?:r2|s3|file)://[^\s)\]<>\"']+", re.IGNORECASE)

CARD_STYLES = ("classic", "wiki_v240", "wiki_v241")
COACH_ENTITY_ROLES = frozenset({
    "COACH",
    "HEAD_COACH",
    "ASSISTANT_COACH",
    "ACTING_HEAD_COACH",
    "STAFF",
    "EXECUTIVE",
})
OFFICIAL_AUTHORITY_SCOPES = frozenset({
    "LEAGUE_OFFICIAL",
    "CLUB_OFFICIAL",
    "FEDERATION_OFFICIAL",
})
_REJECTED_CAUSE_STATUSES = frozenset({
    "UNSUBSTANTIATED",
    "RUMOR",
    "INFERRED_FROM_ABSENCE",
})
_DOC_HEX_ID_RE = re.compile(r"\bdoc_[0-9a-f]{16,64}\b", re.IGNORECASE)
_PID_HEX_ID_RE = re.compile(r"\bpid_[0-9a-f]{32}\b", re.IGNORECASE)
_UNASSIGNED_PAREN_RE = re.compile(r"\(unassigned\)", re.IGNORECASE)


def _resolve_team_name_zh(team_id_or_name: Any, fallback_name: Optional[str] = None) -> str:
    """Resolve numeric CBA team ID, club_id, or ORG-CBA-* ID to Chinese team name."""
    safe_fallback = (
        fallback_name.strip()
        if (
            isinstance(fallback_name, str)
            and fallback_name.strip()
            and not fallback_name.strip().isdigit()
            and not fallback_name.strip().upper().startswith("ORG-")
        )
        else None
    )
    raw = "" if team_id_or_name is None else str(team_id_or_name).strip()
    if raw.upper().startswith("ORG-"):
        from .club_registry import ClubRegistry

        creg = ClubRegistry.builtin().resolve_strict(raw)
        if creg.is_resolved and creg.canonical_name:
            return creg.canonical_name
    try:
        from .aliases import resolve_cba_team_name

        resolved = str(resolve_cba_team_name(team_id_or_name, fallback_name=safe_fallback) or "").strip()
    except ImportError:
        from .aliases import resolve_team_id_zh

        resolved = str(resolve_team_id_zh(team_id_or_name) or "").strip()
    if resolved and not resolved.isdigit() and not resolved.upper().startswith("ORG-"):
        return resolved
    if safe_fallback:
        return safe_fallback
    if raw and (raw.isdigit() or raw.upper().startswith("ORG-")):
        return "未知球队"
    return raw or "-"


_INTERNAL_SOURCE_LABEL_MAP: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bteam_staff_snapshots\b", re.IGNORECASE), "CBA官方球队教练组名单"),
    (re.compile(r"\bclub_announcement:[^\s]*", re.IGNORECASE), "俱乐部官方公告"),
    (re.compile(r"\bclub_season_roster_ledger(?:\.jsonl)?\b", re.IGNORECASE), "俱乐部跨赛季阵容变动台账"),
    (re.compile(r"\b(?:player_)?season_stats(?:\.jsonl?)?\b", re.IGNORECASE), "CBA官方赛季技术统计"),
    (re.compile(r"\bgame_(?:stats|logs)[^\s]*\.(?:jsonl?|csv)\b", re.IGNORECASE), "CBA官方单场技术统计"),
    (re.compile(r"\bmaster[^\s]*\.csv\b", re.IGNORECASE), "CBA官方国内球员注册名单"),
    (re.compile(r"\bforeign[^\s]*\.csv\b", re.IGNORECASE), "CBA官方外籍球员注册公示"),
    (re.compile(r"\bperson_bio_profiles\.json\b", re.IGNORECASE), "球员公开档案资料"),
    (re.compile(r"\bperson_registry\.json\b", re.IGNORECASE), "CBA人物主索引"),
    (re.compile(r"[^\s/\\]+\.(?:csv|jsonl)\b", re.IGNORECASE), "CBA官方公开数据记录"),
)


def _map_internal_source_label_to_public_zh(label: str) -> str:
    """Map internal table/snapshot/file keys to human-readable Chinese public source names."""
    cleaned = str(label or "").strip()
    if not cleaned:
        return ""
    for pattern, zh_name in _INTERNAL_SOURCE_LABEL_MAP:
        if pattern.fullmatch(cleaned):
            return zh_name
        if pattern.search(cleaned):
            cleaned = pattern.sub(zh_name, cleaned)
    return cleaned


class CitationRegistry:
    """Unified sentence-level citation registry with URL & URL-less deduplication (REQ-241 P0-3)."""

    def __init__(self, *, visibility: str = "public_safe") -> None:
        self.visibility = validate_card_visibility(visibility)
        self._is_public = self.visibility == "public_safe"
        self._entries: List[Dict[str, Any]] = []
        self._key_to_index: Dict[Any, int] = {}

    def register(
        self,
        *,
        label: str,
        url: Optional[str] = None,
        source_kind: Optional[str] = None,
        published_at: Optional[str] = None,
        captured_at: Optional[str] = None,
        publisher: Optional[str] = None,
        source_id: Optional[str] = None,
        evidence_sha256: Optional[str] = None,
        source_page: Optional[Any] = None,
    ) -> Optional[int]:
        raw_label = str(label or "").strip()
        raw_url = str(url or "").strip()
        raw_kind = str(source_kind or "").strip()
        kind_lower = raw_kind.lower()
        raw_pub = str(publisher or "").strip()
        raw_date = str(published_at or "").strip()
        raw_cap = str(captured_at or "").strip()
        raw_sid = str(source_id or "").strip()

        if self._is_public:
            if kind_lower == "unreferenced_encyclopedia":
                return None
            if raw_url:
                low_url = raw_url.lower()
                if not (low_url.startswith("https://") or low_url.startswith("http://")):
                    return None
                if any(
                    bad in low_url
                    for bad in ("drive.google.com", "docs.google.com", "r2://", "s3://", "file://")
                ):
                    return None
            mapped_label = _map_internal_source_label_to_public_zh(raw_label)
            mapped_pub = _map_internal_source_label_to_public_zh(raw_pub) if raw_pub else ""
            combined = f"{mapped_label}\n{raw_url}\n{mapped_pub}"
            if (
                _TEN_SOURCES_RE.search(combined)
                or _PRIVATE_URI_TOKEN_RE.search(combined)
                or _DOC_HEX_ID_RE.search(combined)
                or "[internal_clue_only" in combined.lower()
                or "web 剪藏" in combined.lower()
                or "doc:" in combined.lower()
                or "doc_id:" in combined.lower()
            ):
                return None
            clean_label = _sanitize_public_free_text(mapped_label, fallback="")
            clean_pub = _sanitize_public_free_text(mapped_pub, fallback="") if mapped_pub else ""
        else:
            clean_label = raw_label
            clean_pub = raw_pub

        if not clean_label and not raw_url:
            return None

        display_label = clean_label or raw_url
        norm_title_key = ("title_date", re.sub(r"\s+", " ", display_label).strip().casefold(), raw_date[:10].casefold()) if clean_label else None
        if raw_url:
            dedup_key: Any = ("url", raw_url.rstrip("/").casefold())
        else:
            dedup_key = (
                "urlless",
                display_label.casefold(),
                clean_pub.casefold(),
                raw_date.casefold(),
            )

        existing_idx = self._key_to_index.get(dedup_key)
        if existing_idx is None and norm_title_key is not None:
            existing_idx = self._key_to_index.get(norm_title_key)
        if existing_idx is not None:
            existing_entry = self._entries[existing_idx - 1]
            if raw_url and not existing_entry.get("url"):
                existing_entry["url"] = raw_url
                self._key_to_index[("url", raw_url.rstrip("/").casefold())] = existing_idx
            if evidence_sha256 and not existing_entry.get("evidence_sha256"):
                existing_entry["evidence_sha256"] = str(evidence_sha256).strip()
            if source_page is not None and not existing_entry.get("source_page"):
                existing_entry["source_page"] = source_page
            if raw_kind and not existing_entry.get("source_kind"):
                existing_entry["source_kind"] = raw_kind
            return existing_idx

        idx = len(self._entries) + 1
        self._entries.append(
            {
                "index": idx,
                "label": display_label,
                "url": raw_url or None,
                "source_kind": raw_kind or None,
                "published_at": raw_date or None,
                "captured_at": raw_cap or None,
                "publisher": clean_pub or None,
                "source_id": None if self._is_public else (raw_sid or None),
                "evidence_sha256": str(evidence_sha256).strip() if evidence_sha256 else None,
                "source_page": source_page,
            }
        )
        self._key_to_index[dedup_key] = idx
        if norm_title_key is not None:
            self._key_to_index[norm_title_key] = idx
        return idx

    def entries(self) -> List[Dict[str, Any]]:
        return [dict(item) for item in self._entries]

    def format_ref(self, index: int) -> str:
        return f"[{int(index)}]"

    def render_markdown_references(self, heading: str = "## 参考资料") -> str:
        if not self._entries:
            return ""
        lines: List[str] = [heading]
        for item in self._entries:
            idx = item["index"]
            label = str(item.get("label") or "").strip()
            publisher = str(item.get("publisher") or "").strip()
            published_at = str(item.get("published_at") or "").strip()
            captured_at = str(item.get("captured_at") or "").strip()
            url = str(item.get("url") or "").strip()

            parts: List[str] = [label] if label else []
            if publisher and publisher not in label:
                parts.append(publisher)
            if published_at:
                parts.append(f"发布于 {published_at[:10]}")
            elif captured_at:
                parts.append(f"检索于 {captured_at[:10]}")
            text = " · ".join(parts) if parts else (url or f"参考资料 {idx}")
            if url:
                lines.append(f"{idx}. [{text}]({url})")
            else:
                lines.append(f"{idx}. {text}")
        return "\n".join(lines)


def validate_card_style(card_style: str) -> str:
    """Validate research card rendering style; fail closed on any unknown value."""
    if not isinstance(card_style, str) or card_style not in CARD_STYLES:
        raise ValueError(f"INVALID_CARD_STYLE:{card_style!r}")
    return card_style


def enforce_authority_scope(
    records: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Editorial Iron Rule 1: bind every claim/fact/timeline record to its declared
    authority_scope and prevent non-official scopes from asserting official slots."""
    accepted_official: List[Dict[str, Any]] = []
    accepted_non_official: List[Dict[str, Any]] = []
    downgraded_or_rejected: List[Dict[str, Any]] = []

    for rec in records or ():
        if not isinstance(rec, Mapping):
            continue
        item = dict(rec)
        scope = str(item.get("authority_scope") or "").strip().upper()
        slot = str(item.get("target_slot") or "").strip().lower()

        if not scope:
            item["rejection_reason"] = "MISSING_AUTHORITY_SCOPE"
            downgraded_or_rejected.append(item)
            continue

        if slot in (
            "official_registration",
            "league_registration",
            "league_listed_role",
            "league_official_stats",
        ) or slot.startswith("league_"):
            if scope in ("LEAGUE_OFFICIAL", "FEDERATION_OFFICIAL"):
                accepted_official.append(item)
            else:
                item["rejection_reason"] = (
                    f"INSUFFICIENT_AUTHORITY_SCOPE:{scope}:slot={slot}"
                )
                downgraded_or_rejected.append(item)
        elif slot.startswith("club_"):
            if scope in ("CLUB_OFFICIAL", "LEAGUE_OFFICIAL"):
                accepted_official.append(item)
            else:
                item["rejection_reason"] = (
                    f"INSUFFICIENT_AUTHORITY_SCOPE:{scope}:slot={slot}"
                )
                downgraded_or_rejected.append(item)
        elif slot.startswith("official_"):
            if scope in OFFICIAL_AUTHORITY_SCOPES:
                accepted_official.append(item)
            else:
                item["rejection_reason"] = (
                    f"INSUFFICIENT_AUTHORITY_SCOPE:{scope}:slot={slot}"
                )
                downgraded_or_rejected.append(item)
        else:
            if scope in OFFICIAL_AUTHORITY_SCOPES:
                accepted_official.append(item)
            else:
                accepted_non_official.append(item)

    return {
        "accepted_official": accepted_official,
        "accepted_non_official": accepted_non_official,
        "downgraded_or_rejected": downgraded_or_rejected,
    }


def filter_timeline_events_silence_not_cause(
    events: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Editorial Iron Rule 2 (Silence != Cause): reject unsubstantiated rumor/injury/
    absence causes from the main timeline while preserving multi-source factual
    discrepancies."""
    main_timeline: List[Dict[str, Any]] = []
    rejected_rumor_causes: List[Dict[str, Any]] = []

    for ev in events or ():
        if not isinstance(ev, Mapping):
            continue
        item = dict(ev)
        cause_status = str(item.get("cause_status") or "").strip().upper()
        event_kind = str(item.get("event_kind") or "").strip().upper()
        unverified_cause = item.get("unverified_cause") is True

        if (
            cause_status in _REJECTED_CAUSE_STATUSES
            or event_kind == "RUMOR_CAUSE"
            or unverified_cause
        ):
            item.setdefault("rejection_reason", "SILENCE_NOT_CAUSE_UNSUBSTANTIATED")
            rejected_rumor_causes.append(item)
        else:
            main_timeline.append(item)

    return {
        "main_timeline": main_timeline,
        "rejected_rumor_causes": rejected_rumor_causes,
    }


def _normalize_dedup_content(item: Mapping[str, Any]) -> str:
    parts = [
        str(item.get(k) or "").strip()
        for k in ("title", "claim", "summary", "public_perspective_summary")
        if str(item.get(k) or "").strip()
    ]
    if not parts:
        return ""
    return re.sub(r"\s+", " ", " | ".join(parts)).casefold()


def dedup_reprints_and_preserve_discrepancies(
    items: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Editorial Iron Rule 3: deduplicate same-source reprints into a single canonical
    entry with deduped_reprints while preserving distinct stories/events and
    independent conflicting sources side-by-side."""
    groups: List[Dict[str, Any]] = []

    for idx, raw in enumerate(items or ()):
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        reprint_of = str(item.get("reprint_of") or "").strip()
        src_id = str(item.get("canonical_source_id") or "").strip()
        item_identity = str(
            item.get("story_id") or item.get("item_id") or item.get("event_id") or ""
        ).strip()
        content_fp = _normalize_dedup_content(item)

        target_group: Optional[Dict[str, Any]] = None
        if reprint_of:
            # Explicit reprint link: attach to matching source/item group (prefer content match).
            for g in groups:
                if (
                    g["source_id"] == reprint_of or reprint_of in g["item_ids"]
                ) and (not content_fp or not g["content_fp"] or g["content_fp"] == content_fp):
                    target_group = g
                    break
            if target_group is None:
                for g in groups:
                    if g["source_id"] == reprint_of or reprint_of in g["item_ids"]:
                        target_group = g
                        break
        elif src_id:
            # Same canonical_source_id without reprint_of: merge ONLY if content matches,
            # or an existing group for src_id contains only out-of-order reprints, or
            # both lack content and share the same item/story identity.
            for g in groups:
                if g["source_id"] != src_id:
                    continue
                if content_fp and g["content_fp"]:
                    if g["content_fp"] == content_fp:
                        target_group = g
                        break
                elif g["reprint_only"]:
                    target_group = g
                    break
                elif not content_fp and not g["content_fp"] and (
                    not item_identity or item_identity in g["item_ids"]
                ):
                    target_group = g
                    break
        elif item_identity:
            for g in groups:
                if not g["source_id"] and item_identity in g["item_ids"]:
                    target_group = g
                    break

        if target_group is None:
            resolved_src = reprint_of or src_id or item_identity or f"anon-{idx}"
            target_group = {
                "source_id": resolved_src,
                "content_fp": content_fp,
                "item_ids": {item_identity} if item_identity else set(),
                "reprint_only": bool(reprint_of),
                "members": [item],
            }
            groups.append(target_group)
        else:
            target_group["members"].append(item)
            if item_identity:
                target_group["item_ids"].add(item_identity)
            if not reprint_of:
                target_group["reprint_only"] = False
            if content_fp and not target_group["content_fp"]:
                target_group["content_fp"] = content_fp

    canonical_items: List[Dict[str, Any]] = []
    for g in groups:
        members = g["members"]
        primary_idx = next(
            (i for i, m in enumerate(members) if not m.get("reprint_of")),
            0,
        )
        primary = dict(members[primary_idx])
        primary["canonical_source_id"] = g["source_id"]
        existing_reprints = list(primary.get("deduped_reprints") or [])
        for i, m in enumerate(members):
            if i == primary_idx:
                continue
            existing_reprints.append(dict(m))
        primary["deduped_reprints"] = existing_reprints
        canonical_items.append(primary)

    distinct_claims = {
        str(x.get("claim") or x.get("summary") or "").strip()
        for x in canonical_items
        if str(x.get("claim") or x.get("summary") or "").strip()
    }
    has_discrepancy = len(canonical_items) >= 2 and len(distinct_claims) >= 2

    return {
        "canonical_items": canonical_items,
        "has_multi_source_discrepancy": has_discrepancy,
    }


def quarantine_unreferenced_encyclopedia_clues(
    clues: Sequence[Mapping[str, Any]],
    *,
    visibility: str = "internal_full",
) -> List[str]:
    """Editorial Iron Rule 4: quarantine unreferenced encyclopedia entries as
    [INTERNAL_CLUE_ONLY: ...] in internal_full and strip 100% in public_safe."""
    vis = validate_card_visibility(visibility)
    if vis == "public_safe":
        return []
    lines: List[str] = []
    for clue in clues or ():
        if not isinstance(clue, Mapping):
            continue
        title = str(clue.get("title") or "无来源百科线索").strip()
        summary = str(clue.get("summary") or clue.get("text") or "").strip()
        url = str(clue.get("url") or "").strip()
        body = f"{title} — {summary}" if summary else title
        if url:
            body = f"{body} ({url})"
        lines.append(f"- [INTERNAL_CLUE_ONLY: {body}]")
    return lines


def _is_public_safe_citation(cite: Dict[str, Any]) -> bool:
    if not isinstance(cite, dict):
        return False
    tier = str(cite.get("source_tier") or "").strip().upper()
    if tier == "MANUAL":
        return False
    url = str(cite.get("canonical_url") or "").strip()
    if not (url.startswith("https://") or url.startswith("http://")):
        return False
    combined = f"{cite.get('title') or ''}\n{url}"
    if _TEN_SOURCES_RE.search(combined):
        return False
    for marker in ("web 剪藏", "r2://", "s3://", "file://"):
        if marker in combined.lower():
            return False
    return True


def _is_internal_locator(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    if _TEN_SOURCES_RE.search(value):
        return True
    low = value.lower()
    for marker in ("doc:", "doc_id:", "web 剪藏", "r2://", "s3://", "file://"):
        if marker in low:
            return True
    return False


def _public_locator(value: Any) -> Optional[str]:
    """Return locator only if it is a clean public https:// URL; else None."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or not cleaned.lower().startswith("https://"):
        return None
    if _is_internal_locator(cleaned):
        return None
    return cleaned


def _sanitize_public_free_text(value: Any, *, fallback: str = "-") -> str:
    """Strip verbatim blockquotes (including lazy continuations & inline `>`),
    fenced code blocks (``` and ~~~, fail-closed on unclosed fences), private URIs,
    internal clues, and internal IDs for public_safe."""
    if not isinstance(value, str) or not value.strip():
        return fallback
    cleaned = _FENCED_BLOCK_RE.sub("", value)
    cleaned = _TILDE_FENCED_BLOCK_RE.sub("", cleaned)
    unclosed_positions = [
        pos for marker in ("```", "~~~") if (pos := cleaned.find(marker)) != -1
    ]
    if unclosed_positions:
        cleaned = cleaned[: min(unclosed_positions)]
    kept_lines: List[str] = []
    in_blockquote = False
    for raw_line in cleaned.splitlines():
        s = raw_line.strip()
        if not s:
            in_blockquote = False
            continue
        if s.startswith(">"):
            in_blockquote = True
            continue
        if in_blockquote:
            continue
        if ">" in s:
            s = s.split(">", 1)[0].strip()
            if not s:
                continue
        kept_lines.append(s)
    joined = " ".join(kept_lines)
    joined = _INTERNAL_CLUE_MARKER_RE.sub("", joined)
    joined = _PRIVATE_URI_TOKEN_RE.sub("", joined)
    joined = _INTERNAL_ID_TOKEN_RE.sub("", joined)
    joined = _TEN_SOURCES_RE.sub("", joined)
    joined = re.sub(r"web\s*剪藏", "", joined, flags=re.IGNORECASE)
    joined = " ".join(joined.split())
    return joined or fallback


def _register_citation_obj(
    reg: CitationRegistry,
    item: Any,
    *,
    default_label: str = "参考资料",
) -> Optional[int]:
    if isinstance(item, str):
        s = item.strip()
        if not s:
            return None
        if s.startswith(("https://", "http://")):
            return reg.register(label=default_label, url=s)
        return reg.register(label=s)
    if not isinstance(item, Mapping):
        return None
    url = item.get("url") or item.get("canonical_url") or item.get("source_url")
    label = (
        item.get("label")
        or item.get("title")
        or item.get("source_name")
        or item.get("publisher")
        or default_label
    )
    return reg.register(
        label=str(label or default_label),
        url=str(url) if url else None,
        source_kind=str(item.get("source_kind") or item.get("source_tier") or "") or None,
        published_at=str(item.get("published_at") or item.get("publication_date") or "") or None,
        publisher=str(item.get("publisher") or item.get("source_name") or "") or None,
        source_id=str(item.get("source_id") or item.get("doc_id") or "") or None,
    )


def _fmt_wiki_metric(val: Any) -> str:
    if val is None:
        return "-"
    if isinstance(val, float):
        return f"{val:.1f}"
    return str(val)


def _extract_season_span_years(rows: Sequence[Mapping[str, Any]]) -> Optional[str]:
    start_years: List[int] = []
    end_years: List[int] = []
    for r in rows:
        if not isinstance(r, Mapping):
            continue
        s = str(r.get("season") or "").strip()
        m = re.match(r"(\d{4})\s*[-–—]\s*(\d{4})", s)
        if m:
            start_years.append(int(m.group(1)))
            end_years.append(int(m.group(2)))
        else:
            m1 = re.search(r"(\d{4})", s)
            if m1:
                y = int(m1.group(1))
                start_years.append(y)
                end_years.append(y)
    if not start_years:
        return None
    return f"{min(start_years)}–{max(end_years)}"


def _extract_latest_stats_date(
    rows: Sequence[Mapping[str, Any]],
    *,
    explicit_as_of: Optional[str] = None,
) -> Optional[str]:
    if isinstance(explicit_as_of, str) and explicit_as_of.strip():
        m = re.search(r"\d{4}-\d{2}-\d{2}", explicit_as_of.strip())
        if m:
            return m.group(0)
        return explicit_as_of.strip()[:10]
    dates: List[str] = []
    for r in rows:
        if not isinstance(r, Mapping):
            continue
        cap = str(r.get("captured_at") or "").strip()
        if not cap and isinstance(r.get("provenance"), Mapping):
            cap = str(r["provenance"].get("captured_at") or "").strip()
        m = re.search(r"\d{4}-\d{2}-\d{2}", cap)
        if m:
            dates.append(m.group(0))
    return max(dates) if dates else None


def _format_career_summary_label(
    rows: Sequence[Mapping[str, Any]],
    *,
    coverage_mode: Optional[str] = None,
    as_of_date: Optional[str] = None,
    seasons_count: Optional[int] = None,
) -> str:
    mode = str(coverage_mode or "").strip().upper()
    cutoff = _extract_latest_stats_date(rows, explicit_as_of=as_of_date)
    if mode == "FULL_CBA_CAREER":
        if cutoff:
            return f"CBA生涯总计 / 场均（截至 {cutoff}）"
        return "CBA生涯总计 / 场均"
    distinct_seasons = {
        str(r.get("season") or "").strip()
        for r in rows
        if isinstance(r, Mapping) and str(r.get("season") or "").strip()
    }
    n_seasons = len(distinct_seasons) if distinct_seasons else (
        int(seasons_count) if isinstance(seasons_count, int) and seasons_count > 0 else 0
    )
    span = _extract_season_span_years(rows)
    details: List[str] = []
    if span:
        details.append(span)
    if n_seasons > 0:
        details.append(f"共 {n_seasons} 季")
    if cutoff:
        details.append(f"截至 {cutoff}")
    if details:
        return f"已收录赛季合计（{'，'.join(details)}）"
    return "已收录赛季合计"


def _render_wiki_career_table_lines(
    rows: Sequence[Mapping[str, Any]],
    summary: Optional[Mapping[str, Any]] = None,
    *,
    coverage_mode: Optional[str] = None,
    as_of_date: Optional[str] = None,
    seasons_count: Optional[int] = None,
) -> List[str]:
    if not rows:
        return []
    headers = [
        "赛季", "球队", "场次", "首发", "时间", "得分",
        "篮板", "助攻", "抢断", "盖帽", "失误", "投篮%", "三分%", "罚球%",
    ]
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for r in rows:
        if not isinstance(r, Mapping):
            continue
        metrics = r.get("metrics") if isinstance(r.get("metrics"), Mapping) else r
        s_val = str(r.get("season") or "-")
        raw_tname = str(r.get("team_name") or "").strip()
        raw_tid = r.get("team_id")
        if raw_tname and not raw_tname.isdigit() and not raw_tname.upper().startswith("ORG-"):
            team_disp = raw_tname
        elif raw_tid is not None and str(raw_tid).strip():
            team_disp = _resolve_team_name_zh(raw_tid, fallback_name=raw_tname or None)
        elif raw_tname:
            team_disp = _resolve_team_name_zh(raw_tname, fallback_name=raw_tname)
        else:
            team_disp = "-"
        cells = [
            s_val,
            team_disp,
            *(_fmt_wiki_metric(metrics.get(col)) for col in CORE_SEASON_STATS_COLUMNS),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    if isinstance(summary, Mapping) and summary.get("games_played") is not None:
        summary_label = _format_career_summary_label(
            rows,
            coverage_mode=coverage_mode or summary.get("career_coverage_mode") or summary.get("career_stats_completeness"),
            as_of_date=as_of_date or summary.get("observed_until") or summary.get("career_stats_as_of"),
            seasons_count=seasons_count,
        )
        sum_cells = [
            summary_label,
            "-",
            *(_fmt_wiki_metric(summary.get(col)) for col in CORE_SEASON_STATS_COLUMNS),
        ]
        lines.append("| " + " | ".join(sum_cells) + " |")
    return lines


def _compute_overall_verification_status(
    domain_horizons: Any,
    *,
    has_career_stats: bool = False,
    has_coach_facets: bool = False,
    has_bio: bool = False,
) -> str:
    if isinstance(domain_horizons, Mapping) and domain_horizons:
        statuses = [
            str(v.get("status") or "").strip().upper()
            for v in domain_horizons.values()
            if isinstance(v, Mapping)
        ]
        applicable = [s for s in statuses if s and s != "NOT_APPLICABLE"]
        if any(s == "VERIFIED_PRESENT" for s in statuses):
            if applicable and all(s == "VERIFIED_PRESENT" for s in applicable):
                return "VERIFIED_DOMAIN_PRESENT"
            return "PARTIALLY_VERIFIED"
    if has_career_stats or has_coach_facets or has_bio:
        return "PARTIALLY_VERIFIED"
    return "UNKNOWN"


def _render_wiki_v241_card(
    payload: Dict[str, Any],
    *,
    vis: str,
    max_external_citations_per_card: int = 10,
) -> str:
    """Render Wikipedia 2.0 Chinese person card (`card_style='wiki_v241'`)."""
    is_public = vis == "public_safe"
    grains = payload.get("grains", {})
    stats_layer = grains.get("STATS", {})
    doc_layer = grains.get("DOCUMENT", {})
    transparency = payload.get("evidence_transparency", {})
    scope_meta = transparency.get("scope_meta") or {}
    reg_profile = payload.get("registration_profile") if isinstance(payload.get("registration_profile"), Mapping) else {}
    unified_prof = payload.get("unified_profile") if isinstance(payload.get("unified_profile"), Mapping) else {}
    bio_profile = payload.get("bio_profile")
    if hasattr(bio_profile, "to_dict") and callable(bio_profile.to_dict):
        bio_profile = bio_profile.to_dict()
    if not isinstance(bio_profile, Mapping):
        bio_profile = {}

    posture = transparency.get("posture") or (
        stats_layer.get("posture") if isinstance(stats_layer, dict) else None
    ) or "UNKNOWN"
    season = scope_meta.get("season") or stats_layer.get("season", "-")

    person_name = (
        str(bio_profile.get("canonical_name") or "").strip()
        or str(unified_prof.get("canonical_name") or "").strip()
        or str(scope_meta.get("player_name") or "").strip()
        or str(reg_profile.get("player_name") or "").strip()
        or "未知人物"
    )
    person_name = _UNASSIGNED_PAREN_RE.sub("", _PID_HEX_ID_RE.sub("", person_name)).strip() or "未知人物"

    raw_reg = payload.get("citation_registry")
    cit_reg = raw_reg if isinstance(raw_reg, CitationRegistry) else CitationRegistry(visibility=vis)

    lines: List[str] = [f"# {person_name}"]

    # Lead paragraph (inverted pyramid with inline [1][2] superscripts)
    lead_raw = payload.get("lead_paragraph")
    lead_md = ""
    if isinstance(lead_raw, Mapping):
        lead_md = str(lead_raw.get("lead_markdown") or "").strip()
    elif isinstance(lead_raw, str):
        lead_md = lead_raw.strip()
    if lead_md:
        lines.extend(["", lead_md])

    # Register bio evidence_refs (if not already registered by lead)
    for ref in bio_profile.get("evidence_refs") or ():
        _register_citation_obj(cit_reg, ref, default_label=f"{person_name}个人档案")

    # 1. Career Season Stats (Regular Season + Playoffs) — omitted gracefully for pure coaches
    entity_role_norm = str(payload.get("entity_role") or "").strip().upper()
    career_stats = payload.get("career_season_stats") if isinstance(payload.get("career_season_stats"), Mapping) else {}
    reg_rows = list(career_stats.get("regular_season_rows") or [])
    po_rows = list(career_stats.get("playoffs_rows") or [])
    unclassified_rows = list(career_stats.get("unclassified_phase_rows") or [])
    reg_summary = career_stats.get("regular_career_summary")
    po_summary = career_stats.get("playoffs_career_summary")

    if not reg_rows and not po_rows and not unclassified_rows:
        fallback_table = payload.get("season_stats_table")
        if isinstance(fallback_table, list) and fallback_table:
            for r in fallback_table:
                if not isinstance(r, Mapping):
                    continue
                if _match_type_sort_rank(r.get("match_type")) == 1:
                    po_rows.append(dict(r))
                else:
                    reg_rows.append(dict(r))

    recent_games = payload.get("recent_games_summary")
    has_career_stats = bool(reg_rows or po_rows or unclassified_rows)
    has_game_stats = isinstance(recent_games, Mapping) and bool(recent_games.get("games"))
    is_chronicler = entity_role_norm in CHRONICLER_ROLES
    is_pure_coach = (
        entity_role_norm in COACH_ENTITY_ROLES
        and not has_career_stats
        and not has_game_stats
    )

    if has_career_stats and not is_pure_coach and not is_chronicler:
        stats_ref_indices: List[int] = []
        for r in [*reg_rows, *po_rows, *unclassified_rows]:
            loc = r.get("locator")
            if isinstance(loc, str) and loc.strip().startswith(("https://", "http://")):
                idx = cit_reg.register(
                    label=f"CBA官方技术统计（{r.get('season') or season}）",
                    url=loc.strip(),
                    source_kind="league_official",
                    published_at=str(r.get("captured_at") or "")[:10] or None,
                )
                if idx is not None and idx not in stats_ref_indices:
                    stats_ref_indices.append(idx)
        stats_ref_suffix = "".join(cit_reg.format_ref(i) for i in stats_ref_indices[:2])
        lines.extend(["", f"## 球员生涯数据{stats_ref_suffix}"])
        obs_h_map = payload.get("observation_horizon") if isinstance(payload.get("observation_horizon"), Mapping) else {}
        coverage_mode = (
            career_stats.get("career_coverage_mode")
            or career_stats.get("career_stats_completeness")
            or bio_profile.get("career_coverage_mode")
            or bio_profile.get("career_stats_completeness")
        )
        stats_as_of = (
            career_stats.get("observed_until")
            or career_stats.get("career_stats_as_of")
            or career_stats.get("as_of_date")
            or obs_h_map.get("observed_until")
        )
        seasons_count_val = career_stats.get("seasons_count")
        if reg_rows:
            reg_tbl = _render_wiki_career_table_lines(
                reg_rows,
                summary=reg_summary,
                coverage_mode=coverage_mode,
                as_of_date=stats_as_of,
                seasons_count=seasons_count_val,
            )
            if reg_tbl:
                lines.extend(["", "### 常规赛", *reg_tbl])
        if po_rows:
            po_tbl = _render_wiki_career_table_lines(
                po_rows,
                summary=po_summary,
                coverage_mode=coverage_mode,
                as_of_date=stats_as_of,
                seasons_count=seasons_count_val,
            )
            if po_tbl:
                lines.extend(["", "### 季后赛", *po_tbl])
        if unclassified_rows:
            unk_tbl = _render_wiki_career_table_lines(
                unclassified_rows,
                summary=None,
                coverage_mode=coverage_mode,
                as_of_date=stats_as_of,
                seasons_count=None,
            )
            if unk_tbl:
                lines.extend(["", "### 未标注阶段", *unk_tbl])

        sz_rows_to_render = [
            (r, "常规赛") for r in reg_rows if isinstance(r.get("shot_zone_profile"), Mapping) and r["shot_zone_profile"].get("zone_breakdown_available")
        ] + [
            (r, "季后赛") for r in po_rows if isinstance(r.get("shot_zone_profile"), Mapping) and r["shot_zone_profile"].get("zone_breakdown_available")
        ]
        if sz_rows_to_render:
            def _fmt_sz_cell(z: Mapping[str, Any]) -> str:
                fgm, fga = z.get("fgm"), z.get("fga")
                if fgm is None or fga is None:
                    return "-"
                pct_s = f"{float(z['fg_pct']) * 100:.1f}%" if z.get("fg_pct") is not None else "—"
                sh_s = f"{float(z['fga_share']) * 100:.1f}%" if z.get("fga_share") is not None else "—"
                return f"{fgm}/{fga} ({pct_s} · 占比{sh_s})"

            sz_lines = [
                "| 赛季 | 阶段 | 篮下 | 中距离 | 三分 |",
                "| --- | --- | --- | --- | --- |",
            ]
            for r_sz, phase_zh in sz_rows_to_render:
                szp = r_sz["shot_zone_profile"]
                sz_lines.append(
                    f"| {r_sz.get('season') or '-'} | {phase_zh} | {_fmt_sz_cell(szp.get('rim') or {})} | {_fmt_sz_cell(szp.get('mid_range') or {})} | {_fmt_sz_cell(szp.get('three_point') or {})} |"
                )
            lines.extend(["", "### 投篮空间构成", *sz_lines])

    # 2. Recent Single-Game Log (default-collapsed <details class="gamelog-drawer">)
    if has_game_stats and not is_pure_coach and not is_chronicler:
        games_list = recent_games.get("games") or []
        played_n = recent_games.get("played_games_in_window", len(games_list))
        avgs = recent_games.get("averages") or {}

        def _fmt_g(v: Any) -> str:
            if v is None:
                return "-"
            if isinstance(v, float):
                return f"{v:.1f}"
            return str(v)

        game_dates = [
            str(g.get("game_date") or "").strip()
            for g in games_list
            if isinstance(g, Mapping) and str(g.get("game_date") or "").strip()
        ]
        latest_game_date = max(game_dates) if game_dates else str(
            recent_games.get("latest_game_date") or ""
        ).strip()
        display_season = str(recent_games.get("display_season") or "").strip()
        season_prefix = f"{display_season} 赛季｜" if display_season else ""
        date_prefix = f"最新比赛日：{latest_game_date}｜" if latest_game_date else ""

        lines.extend([
            "",
            "## 近期单场数据",
            '<details class="gamelog-drawer">',
            f"<summary>展开查看近 {played_n} 场已记录单场数据（{season_prefix}{date_prefix}场均 {_fmt_g(avgs.get('points'))} 分 {_fmt_g(avgs.get('rebounds'))} 篮板 {_fmt_g(avgs.get('assists'))} 助攻）</summary>",
            "",
            "| 日期 | 轮次 | 对手 | 时间 | 得分-篮板-助攻 | 投篮 / 三分 / 罚球 |",
            "| --- | --- | --- | --- | --- | --- |",
        ])
        for g in games_list:
            if not isinstance(g, Mapping):
                continue
            m = g.get("metrics") or {}
            g_date = str(g.get("game_date") or "-")
            rnd = str(g.get("round_label") or "-")
            from .game_stats import resolve_team_org_id

            raw_opp_name = str(g.get("opponent_team_name") or "").strip()
            raw_opp_text = str(g.get("opponent") or "").strip()
            raw_opp_id = g.get("opponent_team_id")
            if raw_opp_name and not raw_opp_name.isdigit():
                opp = raw_opp_name
            elif raw_opp_text and not raw_opp_text.isdigit():
                opp = raw_opp_text
            elif raw_opp_id is not None and str(raw_opp_id).strip():
                opp = _resolve_team_name_zh(raw_opp_id, fallback_name=raw_opp_name or raw_opp_text or None)
            else:
                opp = raw_opp_name or raw_opp_text or "-"
            resolved_opp_oid = resolve_team_org_id(raw_opp_id, raw_opp_name, raw_opp_text, opp)
            opp_slug = (resolved_opp_oid or str(raw_opp_id or "")).strip().lower().replace("_", "-")
            if opp != "-" and opp_slug.startswith("org-cba-"):
                opp = f"[{opp}](../clubs/{opp_slug}.html)"
            score_s = str(g.get("match_score") or "").strip()
            opp_disp = f"{opp} ({score_s})" if score_s else opp
            mins = _fmt_g(m.get("minutes_played"))
            pts = "-" if m.get("points") is None else str(m.get("points"))
            reb = "-" if m.get("rebounds") is None else str(m.get("rebounds"))
            ast = "-" if m.get("assists") is None else str(m.get("assists"))
            fg_s = (
                f"{m.get('field_goals_made')}-{m.get('field_goals_attempted')}"
                if m.get("field_goals_made") is not None and m.get("field_goals_attempted") is not None
                else "-"
            )
            tp_s = (
                f"{m.get('three_point_made')}-{m.get('three_point_attempted')}"
                if m.get("three_point_made") is not None and m.get("three_point_attempted") is not None
                else "-"
            )
            ft_s = (
                f"{m.get('free_throws_made')}-{m.get('free_throws_attempted')}"
                if m.get("free_throws_made") is not None and m.get("free_throws_attempted") is not None
                else "-"
            )
            lines.append(f"| {g_date} | {rnd} | {opp_disp} | {mins} | {pts}-{reb}-{ast} | {fg_s} / {tp_s} / {ft_s} |")
        lines.extend(["", "</details>"])

    # 2b. Physical Combine Metrics (only non-None fields; Unknown != 0)
    combine_list = payload.get("combine_metrics") or []
    if isinstance(combine_list, list) and combine_list:
        c_lines: List[str] = []
        for cm in combine_list:
            if not isinstance(cm, Mapping):
                continue
            parts_c: List[str] = []
            for ck, clabel, cunit in (
                ("height_cm", "身高", "cm"),
                ("wingspan_cm", "臂展", "cm"),
                ("standing_reach_cm", "站立摸高", "cm"),
                ("body_fat_pct", "体脂率", "%"),
            ):
                cval = cm.get(ck)
                if cval is not None:
                    parts_c.append(f"{clabel} {cval}{cunit}")
            if parts_c:
                c_ss = str(cm.get("season") or "-").strip()
                c_lines.append(f"- {c_ss} 赛季体测：{'｜'.join(parts_c)}")
        if c_lines:
            lines.extend(["", "## 体测数据", *c_lines])

    # 3. Coaching Role Facets
    raw_facets = payload.get("coach_role_facets")
    facet_dicts: List[Dict[str, Any]] = []
    if raw_facets is not None:
        facets_seq = list(raw_facets) if isinstance(raw_facets, (list, tuple)) else [raw_facets]
        for f_item in facets_seq:
            if hasattr(f_item, "to_dict") and callable(f_item.to_dict):
                facet_dicts.append(dict(f_item.to_dict()))
            elif isinstance(f_item, Mapping):
                facet_dicts.append(dict(f_item))
    if facet_dicts:
        lines.extend(["", "## 执教履历与角色"])
        for fd in facet_dicts:
            f_season = str(fd.get("season") or season or "-")
            l_role = str(fd.get("league_listed_role") or "OBSERVED_EMPTY")
            c_role = str(fd.get("club_appointed_role") or "OBSERVED_EMPTY")
            g_role = str(fd.get("gameday_acting_role") or "OBSERVED_EMPTY")
            ref_marks: List[str] = []
            for ev_ref in fd.get("evidence_refs") or ():
                idx = _register_citation_obj(cit_reg, ev_ref, default_label=f"{f_season}教练组注册/任命来源")
                if idx is not None:
                    mark = cit_reg.format_ref(idx)
                    if mark not in ref_marks:
                        ref_marks.append(mark)
            ref_s = "".join(ref_marks)
            lines.append(
                f"- {f_season} 赛季：联赛注册角色 `{l_role}`｜俱乐部任命角色 `{c_role}`｜临场执教角色 `{g_role}`{ref_s}"
            )
            if fd.get("has_institutional_discrepancy"):
                d_code = str(fd.get("discrepancy_code") or "LEAGUE_VS_CLUB_ROLE_DISCREPANCY")
                raw_expl = str(fd.get("discrepancy_explanation") or "").strip()
                if is_public and raw_expl.startswith("League registration lists role as"):
                    raw_expl = (
                        f"联赛官方注册职务为「{format_role_zh(l_role)}」，"
                        f"俱乐部公开任命职务为「{format_role_zh(c_role)}」"
                        f"（反映联赛注册资格槽位与俱乐部实际执教分工的制度口径差异）。"
                    )
                expl = _sanitize_public_free_text(raw_expl, fallback="-") if is_public else raw_expl
                if expl and expl != "-":
                    lines.append(f"  * 制度口径差异（{d_code}）：{expl}")

    # 4. Career Role Tenures (## 职业履历)
    tenures_raw = payload.get("role_tenures")
    if tenures_raw is None and unified_prof:
        tenures_raw = unified_prof.get("role_tenures")
    if isinstance(tenures_raw, (list, tuple)) and tenures_raw:
        tenure_dicts: List[Dict[str, Any]] = []
        for t in tenures_raw:
            td = t.to_dict() if hasattr(t, "to_dict") and callable(t.to_dict) else (
                dict(t) if isinstance(t, Mapping) else None
            )
            if td:
                tenure_dicts.append(td)
        scoped_tenures = enforce_authority_scope(tenure_dicts)
        accepted_tenures = [
            *scoped_tenures["accepted_official"],
            *scoped_tenures["accepted_non_official"],
        ]
        if accepted_tenures:
            lines.extend(["", "## 职业履历"])
            if unified_prof.get("is_player_to_coach_transition"):
                lines.append("- 职业轨迹：由球员转型教练（统一生涯档案）")
            for td in accepted_tenures:
                t_role_raw = str(td.get("role") or "-")
                t_role = format_role_zh(t_role_raw) if t_role_raw != "-" else "-"
                t_oid = str(td.get("organization_id") or "").strip().upper()
                t_start = str(td.get("season_start") or td.get("start_date") or "-")
                t_end = str(td.get("season_end") or td.get("end_date") or "至今")
                raw_t_org = str(td.get("organization_name") or td.get("club") or td.get("organization_id") or "-")
                if t_oid.startswith("ORG-CBA-"):
                    from .club_registry import ClubRegistry
                    era_name = ClubRegistry.builtin().resolve_era_name(t_oid, t_start, t_end)
                    if era_name and era_name != t_oid:
                        raw_t_org = era_name
                elif raw_t_org.upper().startswith("ORG-CBA-"):
                    from .canonical_projection import ORG_ID_TO_HISTORICAL_NAMES
                    raw_t_org = (ORG_ID_TO_HISTORICAL_NAMES.get(raw_t_org.upper()) or (raw_t_org,))[-1]
                t_org = raw_t_org
                end_yr_match = re.match(r"^(\d{4})", t_end)
                is_pre_2017 = bool(end_yr_match and int(end_yr_match.group(1)) < 2017)
                ref_marks = []
                for ev_ref in td.get("evidence_refs") or ():
                    if is_pre_2017 and isinstance(ev_ref, Mapping):
                        lbl_s = str(ev_ref.get("label") or ev_ref.get("source_title") or "")
                        if "2017" in lbl_s and "注册" in lbl_s:
                            continue
                    idx = _register_citation_obj(cit_reg, ev_ref, default_label=f"{t_org}履历来源")
                    if idx is not None:
                        mark = cit_reg.format_ref(idx)
                        if mark not in ref_marks:
                            ref_marks.append(mark)
                lines.append(f"- {t_start}–{t_end}：{t_org}（{t_role}）{''.join(ref_marks)}")

    # 4b. Overseas & International Tenures (## 海外及旅外经历（D-01 事实索引）)
    raw_overseas = payload.get("overseas_tenures")
    if isinstance(raw_overseas, (list, tuple)) and raw_overseas:
        overseas_lines: List[str] = []
        for ot in raw_overseas:
            if not isinstance(ot, Mapping):
                continue
            ov_span = str(ot.get("season_span") or "-").strip()
            ov_org = str(ot.get("organization_name") or "-").strip()
            ov_league = str(ot.get("league_name") or "-").strip()
            ov_type = str(ot.get("tenure_type") or "").strip()
            ov_honors = [
                str(h).strip()
                for h in (ot.get("official_honors") or ())
                if str(h).strip()
            ]
            if is_public:
                from .canonical_projection import null_state_display

                _unk_zh = null_state_display("UNKNOWN")
                ov_span = re.sub(r"\bUNKNOWN\b", _unk_zh, _sanitize_public_free_text(ov_span, fallback="-"), flags=re.IGNORECASE)
                ov_org = re.sub(r"\bUNKNOWN\b", _unk_zh, _sanitize_public_free_text(ov_org, fallback="-"), flags=re.IGNORECASE)
                ov_league = re.sub(r"\bUNKNOWN\b", _unk_zh, _sanitize_public_free_text(ov_league, fallback="-"), flags=re.IGNORECASE)
                ov_honors = [
                    h for h in (_sanitize_public_free_text(x, fallback="") for x in ov_honors) if h
                ]
            ref_marks = []
            for ev_ref in ot.get("evidence_refs") or ():
                if isinstance(ev_ref, Mapping):
                    pub_d = str(ev_ref.get("published_at") or "").strip()[:10] or None
                    cap_d = str(ev_ref.get("captured_at") or "").strip()[:10] or None
                    idx = cit_reg.register(
                        label=str(ev_ref.get("source_title") or f"{ov_org}海外经历来源"),
                        url=str(ev_ref.get("source_url") or "") or None,
                        source_kind="overseas_factual_index",
                        published_at=pub_d,
                        captured_at=cap_d,
                    )
                else:
                    idx = _register_citation_obj(cit_reg, ev_ref, default_label=f"{ov_org}海外经历来源")
                if idx is not None:
                    mark = cit_reg.format_ref(idx)
                    if mark not in ref_marks:
                        ref_marks.append(mark)
            from .overseas_tenure import OVERSEAS_TENURE_TYPE_ZH
            ov_type_zh = OVERSEAS_TENURE_TYPE_ZH.get(ov_type.upper(), ov_type) if ov_type else ""
            honors_part = f"；官方荣誉：{'、'.join(ov_honors)}" if ov_honors else ""
            type_part = f"｜{ov_type_zh}" if ov_type_zh else ""
            overseas_lines.append(
                f"- {ov_span}：{ov_org}（{ov_league}{type_part}）{honors_part}{''.join(ref_marks)}"
            )
        if overseas_lines:
            lines.extend(["", "## 海外及旅外经历（D-01 事实索引）", *overseas_lines])

    # 4c. Youth National Tenures (## 国字号及青年赛事经历)
    raw_youth = payload.get("youth_national_tenures")
    if isinstance(raw_youth, (list, tuple)) and raw_youth:
        from .youth_tenure import (
            YOUTH_ORGANIZER_TIER_LABELS_ZH,
            YOUTH_STAGE_LABELS_ZH,
            infer_organizer_tier,
        )

        youth_lines: List[str] = []
        for yt in raw_youth:
            if not isinstance(yt, Mapping):
                continue
            yt_year = str(yt.get("season_or_year") or "-").strip()
            yt_comp = str(yt.get("competition_or_program") or "-").strip()
            yt_tier_code = str(yt.get("organizer_tier") or "").strip().upper() or infer_organizer_tier(yt_comp)
            yt_tier_zh = (
                str(yt.get("organizer_tier_label_zh") or "").strip()
                or YOUTH_ORGANIZER_TIER_LABELS_ZH.get(yt_tier_code, "全国")
            )
            yt_team = str(yt.get("team_or_unit") or "-").strip()
            if yt_team in ("俱乐部青训参赛/集训单位", "青训参赛/集训单位"):
                yt_team = "待核实代表队"
            yt_stage_code = str(yt.get("participation_stage") or "").strip()
            yt_stage_zh = (
                YOUTH_STAGE_LABELS_ZH.get(yt_stage_code)
                or str(yt.get("participation_stage_label_zh") or yt_stage_code or "-").strip()
            )
            yt_stats = str(yt.get("stats_summary") or "").strip()
            if is_public:
                yt_year = _sanitize_public_free_text(yt_year, fallback="-")
                yt_comp = _sanitize_public_free_text(yt_comp, fallback="-")
                yt_team = _sanitize_public_free_text(yt_team, fallback="-")
                yt_stats = _sanitize_public_free_text(yt_stats, fallback="") if yt_stats else ""
            ref_marks = []
            for ev_ref in yt.get("evidence_refs") or ():
                if isinstance(ev_ref, Mapping):
                    pub_d = str(ev_ref.get("published_at") or "").strip()[:10] or None
                    cap_d = str(ev_ref.get("captured_at") or "").strip()[:10] or None
                    idx = cit_reg.register(
                        label=str(ev_ref.get("source_title") or f"{yt_comp}官方来源"),
                        url=str(ev_ref.get("source_url") or "") or None,
                        source_kind="federation_official",
                        published_at=pub_d,
                        captured_at=cap_d,
                    )
                else:
                    idx = _register_citation_obj(cit_reg, ev_ref, default_label=f"{yt_comp}官方来源")
                if idx is not None:
                    mark = cit_reg.format_ref(idx)
                    if mark not in ref_marks:
                        ref_marks.append(mark)
            stats_part = f"｜{yt_stats}" if yt_stats else ""
            youth_lines.append(
                f"- {yt_year} {yt_comp}｜主办层级：{yt_tier_zh}｜代表队：{yt_team}｜参赛阶段：{yt_stage_zh}{stats_part}{''.join(ref_marks)}"
            )
        if youth_lines:
            lines.extend(["", "## 国字号及青年赛事经历", *youth_lines])

    # 5. Registration & Contract Information (## 注册与合同信息 & ## CBA 历年注册与合同记录) — omitted for CHRONICLER
    reg_history = payload.get("registration_history") if isinstance(payload.get("registration_history"), list) else []
    dom_cur = reg_profile.get("domestic_current") if isinstance(reg_profile.get("domestic_current"), Mapping) else None
    dom_hist = reg_profile.get("domestic_history") if isinstance(reg_profile.get("domestic_history"), list) else []
    for_reg = reg_profile.get("foreign_registration") if isinstance(reg_profile.get("foreign_registration"), Mapping) else None
    if not is_chronicler and (reg_history or dom_cur or for_reg or reg_profile.get("current_club")):
        reg_lines: List[str] = []
        club_disp = str(
            (dom_cur or {}).get("club_official")
            or (for_reg or {}).get("club")
            or reg_profile.get("current_club")
            or ""
        ).strip()
        if club_disp:
            reg_lines.append(f"- 现效力俱乐部：{club_disp}")
        if dom_cur:
            cat = str(dom_cur.get("contract_category") or "").strip()
            term = str(dom_cur.get("contract_term_official") or "").strip()
            reg_st = str(dom_cur.get("registration_status") or "").strip()
            if cat:
                reg_lines.append(f"- 合同类别：{cat}")
            if term:
                reg_lines.append(f"- 官方合同期限：{term}")
            if reg_st:
                reg_lines.append(f"- 注册状态：{reg_st}")
            reg_lines.append("- 薪资说明：官方仅公示合同类别与期限，个人实领薪资未公开")
        if for_reg:
            if for_reg.get("nationality"):
                reg_lines.append(f"- 国籍：{for_reg['nationality']}")
            if for_reg.get("published_at"):
                reg_lines.append(f"- 外援注册公示时间：{for_reg['published_at']}")
        if dom_hist and not reg_history:
            for h in dom_hist[:3]:
                if not isinstance(h, Mapping):
                    continue
                h_s = str(h.get("season") or "-")
                h_c = str(h.get("club_official") or "-")
                h_cat = str(h.get("contract_category") or "").strip() or "未公示"
                reg_lines.append(f"- 历史注册（{h_s}）：{h_c}｜{h_cat}")
        if reg_lines:
            lines.extend(["", "## 注册与合同信息", *reg_lines])
        if reg_history:
            lines.extend([
                "",
                "## CBA 历年注册与合同记录",
                "",
                "| 赛季 | 俱乐部 | 注册方式 | 合同类别 | 合同期限 | 原俱乐部 | 注册状态 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
            ])
            for hr in reg_history:
                if not isinstance(hr, Mapping):
                    continue
                h_season = str(hr.get("season") or "-").strip()
                h_club = str(hr.get("club") or "-").strip()
                h_method = str(hr.get("registration_method") or "-").strip()
                h_cat = str(hr.get("contract_category") or "-").strip()
                h_term = str(hr.get("contract_term") or "-").strip()
                h_former = str(hr.get("former_club") or "—").strip()
                h_status = str(hr.get("status") or "-").strip()
                lines.append(
                    f"| {h_season} | {h_club} | {h_method} | {h_cat} | {h_term} | {h_former} | {h_status} |"
                )
            lines.append("")
            lines.append("- 薪资说明：官方仅公示合同类别与期限，个人实领薪资未公开")

    # 6. Narrative & Key Stories (## 人物故事与关键事件)
    proj_stories = payload.get("projected_stories")
    if proj_stories is None:
        proj_stories = payload.get("story_records")
    if isinstance(proj_stories, (list, tuple)) and proj_stories:
        from .story_record import cluster_and_merge_stories

        normalized_stories: List[Dict[str, Any]] = []
        for st_raw in proj_stories:
            if not isinstance(st_raw, Mapping):
                continue
            st_copy = dict(st_raw)
            if not st_copy.get("canonical_source_id") and isinstance(st_copy.get("canonical_source"), Mapping):
                c_src_id = str(st_copy["canonical_source"].get("source_id") or "").strip()
                if c_src_id:
                    st_copy["canonical_source_id"] = c_src_id
            normalized_stories.append(st_copy)
        clustered_stories = cluster_and_merge_stories(normalized_stories)
        deduped_stories = dedup_reprints_and_preserve_discrepancies(clustered_stories)
        story_lines: List[str] = []
        for st_item in deduped_stories["canonical_items"]:
            c_src = st_item.get("canonical_source")
            src_kind = str(
                st_item.get("source_kind")
                or (c_src.get("source_kind") if isinstance(c_src, Mapping) else "")
                or ""
            ).strip().lower()
            if is_public and src_kind == "unreferenced_encyclopedia":
                continue
            vis_pol = st_item.get("visibility_policy")
            if is_public and isinstance(vis_pol, Mapping) and vis_pol.get("public_export_allowed") is False:
                continue
            st_season = str(st_item.get("occurred_season") or "-")
            st_title = str(st_item.get("title") or "-")
            raw_sum = str(
                st_item.get("summary")
                or st_item.get("public_perspective_summary")
                or st_item.get("claim")
                or ""
            ).strip()
            if is_public:
                st_title = _sanitize_public_free_text(st_title, fallback="-")
                st_sum = _sanitize_public_free_text(raw_sum, fallback="-")
            else:
                st_sum = raw_sum or "-"
            ref_marks: List[str] = []
            sup_srcs = st_item.get("supporting_sources") or ([c_src] if c_src else [])
            for src_obj in sup_srcs:
                ref_idx = _register_citation_obj(cit_reg, src_obj, default_label=st_title)
                if ref_idx is not None:
                    mark = cit_reg.format_ref(ref_idx)
                    if mark not in ref_marks:
                        ref_marks.append(mark)
            ref_s = "".join(ref_marks)
            story_lines.append(f"- [{st_season}] {st_title}：{st_sum}{ref_s}")
            if not is_public and st_item.get("internal_verbatim_or_note"):
                story_lines.append(f"  * 内部摘录：{st_item['internal_verbatim_or_note']}")
        if story_lines:
            lines.extend(["", "## 人物故事与关键事件", *story_lines])

    # 6b. Social Media & Daily Updates (## 社交媒体与日常动态)
    social_sec = payload.get("social_section")
    if isinstance(social_sec, Mapping):
        s_accounts = social_sec.get("accounts") or []
        s_posts = social_sec.get("posts") or []
        if s_accounts or s_posts:
            social_lines: List[str] = []
            if s_accounts:
                social_lines.append("### 已核验社媒账号名片")
                for acc in s_accounts:
                    if not isinstance(acc, Mapping):
                        continue
                    plat = "抖音" if str(acc.get("platform") or "").upper() == "DOUYIN" else "小红书"
                    handle = str(acc.get("account_handle_or_id") or "-").strip()
                    badge = str(acc.get("verification_badge") or "人工核验").strip()
                    url = str(acc.get("clean_profile_url") or "").strip()
                    focus = str(acc.get("content_focus_summary") or "").strip()
                    link_part = f"[{handle}]({url})" if url else handle
                    focus_part = f"｜内容看点：{focus}" if focus else ""
                    social_lines.append(f"- {plat}：{link_part}（{badge}）{focus_part}")
            if s_posts:
                social_lines.append("### 精选职业动态时间线")
                for sp in s_posts:
                    if not isinstance(sp, Mapping):
                        continue
                    p_date = str(sp.get("published_at") or "-")[:10]
                    cat_zh = str(sp.get("topic_category_zh") or sp.get("topic_category") or "动态")
                    tag = str(sp.get("epistemic_tag") or "[本人社媒动态 · SELF_STATEMENT]")
                    quote = str(sp.get("summary_or_quote") or "").strip()
                    p_url = str(sp.get("clean_post_url") or "").strip()
                    if is_public:
                        quote = _sanitize_public_free_text(quote, fallback="-")
                    ref_s = ""
                    if p_url:
                        idx = cit_reg.register(
                            label=f"社媒动态（{cat_zh}）",
                            url=p_url,
                            source_kind="social_post",
                            published_at=p_date if p_date != "-" else None,
                        )
                        if idx is not None:
                            ref_s = cit_reg.format_ref(idx)
                    social_lines.append(f"- [{p_date}] {tag}（{cat_zh}）：{quote}{ref_s}")
            if social_lines:
                lines.extend(["", "## 社交媒体与日常动态", *social_lines])

    # 7. Timeline & Multi-Source Observations (## 动态时间线)
    raw_timeline = payload.get("timeline_events")
    if isinstance(raw_timeline, (list, tuple)) and raw_timeline:
        filtered_tl = filter_timeline_events_silence_not_cause(raw_timeline)
        deduped_tl = dedup_reprints_and_preserve_discrepancies(filtered_tl["main_timeline"])
        tl_lines: List[str] = []
        for ev in deduped_tl["canonical_items"]:
            ev_src_kind = str(ev.get("source_kind") or "").strip().lower()
            if is_public and ev_src_kind == "unreferenced_encyclopedia":
                continue
            ev_kind = str(ev.get("event_kind") or "EVENT")
            raw_ev_sum = str(ev.get("summary") or ev.get("claim") or "-")
            ev_sum = _sanitize_public_free_text(raw_ev_sum, fallback="-") if is_public else raw_ev_sum
            ref_marks = []
            for src_obj in (ev.get("sources") or ()):
                idx = _register_citation_obj(cit_reg, src_obj, default_label=ev_kind)
                if idx is not None:
                    mark = cit_reg.format_ref(idx)
                    if mark not in ref_marks:
                        ref_marks.append(mark)
            if not ref_marks and (ev.get("source_url") or ev.get("source_name") or ev.get("publisher")):
                idx = _register_citation_obj(cit_reg, ev, default_label=ev_kind)
                if idx is not None:
                    ref_marks.append(cit_reg.format_ref(idx))
            tl_lines.append(f"- [{ev_kind}] {ev_sum}{''.join(ref_marks)}")
        if tl_lines:
            lines.extend(["", "## 动态时间线", *tl_lines])

    # 8. Internal clues quarantine (stripped 100% in public_safe)
    raw_clues = payload.get("encyclopedia_clues")
    if isinstance(raw_clues, (list, tuple)) and raw_clues:
        clue_lines = quarantine_unreferenced_encyclopedia_clues(raw_clues, visibility=vis)
        if clue_lines:
            lines.extend(["", "## 内部线索（隔离区）", *clue_lines])

    # Register external_citations into unified CitationRegistry (NO duplicate ## External Citations)
    raw_external_citations = payload.get("external_citations")
    if isinstance(raw_external_citations, (list, tuple)) and raw_external_citations:
        effective_citations = (
            [c for c in raw_external_citations if _is_public_safe_citation(c)]
            if is_public
            else list(raw_external_citations)
        )
        if effective_citations:
            from .consumer_surface import select_external_citations

            selection = select_external_citations(
                effective_citations,
                max_external_citations_per_card=max_external_citations_per_card,
            )
            for cite in selection["selected"]:
                raw_cite_title = str(cite.get("title") or "").strip()
                raw_cite_doc_id = str(cite.get("doc_id") or "").strip()
                if is_public and raw_cite_doc_id and raw_cite_title.casefold() == raw_cite_doc_id.casefold():
                    raw_cite_title = ""
                cit_reg.register(
                    label=raw_cite_title or str(cite.get("canonical_url") or "官方公告"),
                    url=str(cite.get("canonical_url") or "") or None,
                    source_kind=str(cite.get("source_tier") or "official_announcement"),
                    published_at=str(cite.get("published_at") or "") or None,
                    source_id=raw_cite_doc_id or None,
                )

    # 9. Single Unified References Section (## 参考资料)
    ref_md = cit_reg.render_markdown_references(heading="## 参考资料")
    if ref_md:
        lines.extend(["", ref_md])

    # 10. Default-Collapsed Audit Drawer (<details class="audit-drawer">)
    obs_horizon = payload.get("observation_horizon")
    has_obs_horizon = isinstance(obs_horizon, dict) and bool(obs_horizon)
    domain_horizons = payload.get("domain_horizons")
    has_domain_horizons = isinstance(domain_horizons, dict) and bool(domain_horizons)
    computed_status = _compute_overall_verification_status(
        domain_horizons,
        has_career_stats=has_career_stats,
        has_coach_facets=bool(facet_dicts),
        has_bio=bool(bio_profile),
    )
    caller_status = str(payload.get("overall_verification_status") or "").strip().upper()
    if computed_status != "UNKNOWN" and (not caller_status or caller_status == "UNKNOWN"):
        overall_status = computed_status
    else:
        overall_status = caller_status or computed_status
    def _pub_unk(val: Any) -> str:
        s = str(val or "").strip()
        if is_public and (not s or s.upper() == "UNKNOWN"):
            return "待核实"
        return s or "UNKNOWN"

    disp_overall = _pub_unk(overall_status)
    disp_posture = _pub_unk(posture)
    audit_lines: List[str] = [
        "",
        '<details class="audit-drawer">',
        f"<summary>数据审计与观测边界（状态：{disp_overall}）</summary>",
        "",
        f"- overall_verification_status: {disp_overall}",
        f"- 证据姿态：{disp_posture}" if is_public else f"- Posture: {posture}",
    ]
    if is_public:
        audit_lines.append("- Visibility: PUBLIC_SAFE")
    p_uid_audit = str(unified_prof.get("person_uid") or bio_profile.get("person_uid") or "").strip()
    if p_uid_audit and not is_public:
        audit_lines.append(f"- Person UID: {p_uid_audit}")
    if has_obs_horizon:
        obs_until = _pub_unk(obs_horizon.get("observed_until"))
        cov_status = _pub_unk(obs_horizon.get("overall_status") or obs_horizon.get("coverage_status"))
        audit_lines.append(f"- observed_until: {obs_until}")
        audit_lines.append(f"- coverage_status: {cov_status}")
    if has_domain_horizons:
        ordered_doms = ["registration", "statistics", "official_announcements"]
        extra_doms = sorted(k for k in domain_horizons if k not in ordered_doms)
        for dom_key in [*ordered_doms, *extra_doms]:
            dom_val = domain_horizons.get(dom_key)
            if not isinstance(dom_val, dict):
                continue
            d_status = dom_val.get("status") or "SOURCE_GAP_UNKNOWN"
            d_obs = _pub_unk(dom_val.get("observed_until"))
            audit_lines.append(f"- domain[{dom_key}]: status={d_status}, observed_until={d_obs}")
    locator = scope_meta.get("locator") or (doc_layer.get("locator") if isinstance(doc_layer, dict) else None)
    if locator and not (is_public and _is_internal_locator(locator)):
        if not is_public or _public_locator(locator):
            audit_lines.append(f"- Locator: {locator}")
    w_anom = payload.get("withheld_anomalies") or []
    dq_flags = payload.get("data_quality_flags") or []
    if w_anom or dq_flags:
        audit_lines.append(f"- 异常数字扣留说明：已扣留并置空 {len(w_anom) or len(dq_flags)} 项官方原始数据中的异常或冲突数值（严守未知不填零）。")
    audit_lines.extend(["", "</details>"])
    lines.extend(audit_lines)

    from .consumer_surface import scrub_raw_drive_ids_for_consumer

    body_text = scrub_raw_drive_ids_for_consumer("\n".join(lines))
    final_text = body_text + "\n\nend_marker: true\n"

    if has_obs_horizon:
        from .consumer_surface import assert_no_exaggerated_coverage_claims

        assert_no_exaggerated_coverage_claims(final_text, obs_horizon)

    if is_public:
        verify_public_safe_card_text(final_text)

    return final_text


def render_research_card(
    payload: Dict[str, Any],
    *,
    evidence_verified: bool = False,
    max_external_citations_per_card: int = 10,
    visibility: str = "internal_full",
    card_style: str = "classic",
) -> str:
    """Render compact exception-aware research card.

    Enforces evidence_verified=True guard. Renders grains and evidence posture.
    Ends strictly with 'end_marker: true'.
    """
    vis = validate_card_visibility(visibility)
    style = validate_card_style(card_style)
    is_public = vis == "public_safe"
    is_wiki = style == "wiki_v240"
    if evidence_verified is not True:
        raise KcRenderError("RESEARCH_CARD_NOT_VERIFIED")
    if style == "wiki_v241":
        return _render_wiki_v241_card(
            payload,
            vis=vis,
            max_external_citations_per_card=max_external_citations_per_card,
        )

    grains = payload.get("grains", {})
    stats_layer = grains.get("STATS", {})
    fact_layer = grains.get("CANONICAL_FACT", {})
    doc_layer = grains.get("DOCUMENT", {})
    claim_layer = payload.get("claim_layer", {})
    transparency = payload.get("evidence_transparency", {})

    posture = transparency.get("posture") or (
        stats_layer.get("posture") if isinstance(stats_layer, dict) else None
    ) or "UNKNOWN"

    scope_meta = transparency.get("scope_meta") or {}
    season = scope_meta.get("season") or stats_layer.get("season", "-")
    player_name = scope_meta.get("player_name")
    player_id = scope_meta.get("player_id") or transparency.get("subject_player_uid")

    if posture != "UNKNOWN" and player_name and player_id and season and season != "-":
        title = (
            f"# 人物研究卡｜{player_name}（{player_id}）｜{season}｜CURRENT "
            "— Research Card (Serving Projection)"
        )
    elif posture != "UNKNOWN" and (player_name or player_id) and season and season != "-":
        entity_label = player_name or player_id
        title = f"# 人物研究卡｜{entity_label}｜{season}｜CURRENT — Research Card (Serving Projection)"
    else:
        title = "# Research Card (Serving Projection)"

    lines: List[str] = [title]
    if is_public:
        lines.append("- Visibility: PUBLIC_SAFE")
    lines.append("")

    # 0. Observation Horizon Section (REQ-230 P0-1 / REQ-232 P0-2: optional, 0-byte diff when absent)
    obs_horizon = payload.get("observation_horizon")
    has_obs_horizon = isinstance(obs_horizon, dict) and bool(obs_horizon)
    domain_horizons = payload.get("domain_horizons")
    has_domain_horizons = isinstance(domain_horizons, dict) and bool(domain_horizons)
    if has_obs_horizon or has_domain_horizons:
        lines.append("## Observation Horizon")
        if has_obs_horizon:
            obs_until = obs_horizon.get("observed_until") or "UNKNOWN"
            cov_status = (
                obs_horizon.get("overall_status")
                or obs_horizon.get("coverage_status")
                or "UNKNOWN"
            )
            missing_items = obs_horizon.get("missing_items") or []
            honest_disclosure = str(obs_horizon.get("honest_disclosure") or "").strip()
            lines.append(f"- observed_until: {obs_until}")
            lines.append(f"- coverage_status: {cov_status}")
            if missing_items:
                lines.append(f"- missing_items: {', '.join(str(x) for x in missing_items)}")
            else:
                lines.append("- missing_items: []")
            if honest_disclosure:
                lines.append(f"- honest_disclosure: {honest_disclosure}")
        if has_domain_horizons:
            ordered_doms = ["registration", "statistics", "official_announcements"]
            extra_doms = sorted(k for k in domain_horizons if k not in ordered_doms)
            for dom_key in [*ordered_doms, *extra_doms]:
                dom_val = domain_horizons.get(dom_key)
                if not isinstance(dom_val, dict):
                    continue
                d_status = dom_val.get("status") or "SOURCE_GAP_UNKNOWN"
                d_obs = dom_val.get("observed_until") or "UNKNOWN"
                d_note = str(dom_val.get("note") or "").strip()
                note_part = f" — {d_note}" if d_note else ""
                lines.append(
                    f"- domain[{dom_key}]: status={d_status}, observed_until={d_obs}{note_part}"
                )
        lines.append("")

    # 1. Stats & Scope Section (omitted for pure coach in wiki_v240 when no player stats exist)
    entity_role_norm = str(payload.get("entity_role") or "").strip().upper()
    season_stats_table = payload.get("season_stats_table")
    recent_games_payload = payload.get("recent_games_summary")
    has_player_season_stats = isinstance(season_stats_table, list) and bool(season_stats_table)
    has_player_game_stats = isinstance(recent_games_payload, dict) and bool(
        recent_games_payload.get("games")
    )
    is_pure_coach_wiki = (
        is_wiki
        and entity_role_norm in COACH_ENTITY_ROLES
        and not has_player_season_stats
        and not has_player_game_stats
    )

    if not is_pure_coach_wiki:
        lines.append("## Statistical Evidence")
        match_type = scope_meta.get("match_type") or stats_layer.get("match_type", "-")
        scope = scope_meta.get("scope") or stats_layer.get("scope", "-")
        games_played = scope_meta.get("games_played")
        captured_at = scope_meta.get("captured_at")
        locator = scope_meta.get("locator") or (
            doc_layer.get("locator") if isinstance(doc_layer, dict) else "-"
        )
        metric = payload.get("metric") or stats_layer.get("metric", "-")
        val = transparency.get("adopted_value")
        if val is None and isinstance(stats_layer, dict) and posture in ("CLEAN_OFFICIAL", "IDENTICAL_DUPLICATE"):
            val = stats_layer.get("value")

        club_display = format_club_team_display(scope_meta.get("team_id"), scope_meta.get("club_name_zh") or scope_meta.get("team_name"))

        lines.append(f"- Posture: {posture}")
        if posture != "UNKNOWN" and player_id:
            if player_name:
                lines.append(f"- Player: {player_name} ({player_id})")
            else:
                lines.append(f"- Player ID: {player_id}")
        if club_display and posture != "UNKNOWN":
            lines.append(f"- Club / Team: {club_display}")
        lines.append(f"- Season: {season}")
        lines.append(f"- Match Type: {match_type}")
        lines.append(f"- Scope: {scope}")
        if games_played is not None:
            lines.append(f"- Games Played: {games_played}")
        if captured_at:
            lines.append(f"- Cutoff / Captured At: {captured_at}")
        if locator and not (is_public and _is_internal_locator(locator)):
            lines.append(f"- Locator: {locator}")

        if posture in ("CLEAN_OFFICIAL", "IDENTICAL_DUPLICATE"):
            lines.append(f"- Metric: {metric} = {val}")
            lines.append(f"- Authority: {transparency.get('authority_note', 'PRIMARY_OFFICIAL_RECORD')}")
        elif posture == "SCOPE_OR_CUTOFF_DIFF":
            if val is not None:
                lines.append(f"- Metric: {metric} = {val} (latest cutoff)")
            for cr in transparency.get("cutoff_records", []):
                if is_public:
                    pub_loc = _public_locator(cr.get("locator"))
                    loc_part = f" [Locator: {pub_loc}]" if pub_loc else ""
                    lines.append(
                        f"  * Cutoff {cr.get('games_played')} games ({cr.get('captured_at') or '-'}): "
                        f"{cr.get('value')}{loc_part}"
                    )
                else:
                    lines.append(
                        f"  * Cutoff {cr.get('games_played')} games ({cr.get('captured_at') or '-'}): "
                        f"{cr.get('value')} [Locator: {cr.get('locator')}]"
                    )
            for sp in transparency.get("scope_splits", []):
                lines.append(
                    f"  * Team Split {sp.get('team_name') or sp.get('team_id')}: "
                    f"{sp.get('value')} ({sp.get('games_played')} games)"
                )
        elif posture == "REVISION_SUPERSEDED":
            lines.append(f"- Metric: {metric} = {val} (REVISION_SUPERSEDED)")
            for rev in transparency.get("revision_history", []):
                prior_val = rev.get("prior_value")
                new_val = rev.get("new_value")
                if is_public:
                    safe_reason = _sanitize_public_free_text(rev.get("reason"), fallback="-")
                    lines.append(
                        f"  * Prior Value: {prior_val} -> New Value: {new_val} "
                        f"(Reason: {safe_reason})"
                    )
                else:
                    lines.append(
                        f"  * Prior Value: {prior_val} -> New Value: {new_val} "
                        f"(Supersedes: {rev.get('supersedes_record_id')}, Reason: {rev.get('reason')})"
                    )
        elif posture == "DATA_DISCREPANCY":
            delta = transparency.get("delta")
            delta_note = f" (Delta: {delta})" if delta is not None else ""
            lines.append(f"- Discrepancy Detected for Metric: {metric}{delta_note}")
            for d in transparency.get("discrepancies", []):
                if is_public:
                    pub_loc = _public_locator(d.get("locator"))
                    loc_part = f", Locator: {pub_loc}" if pub_loc else ""
                    lines.append(
                        f"  * Observed Value: {d.get('value')} "
                        f"(Kind: {d.get('record_kind')}, Games: {d.get('games_played')}{loc_part})"
                    )
                else:
                    lines.append(
                        f"  * Record {d.get('record_id')}: {d.get('value')} "
                        f"(Kind: {d.get('record_kind')}, Games: {d.get('games_played')}, Locator: {d.get('locator')})"
                    )
        elif posture == "TRUE_CONFLICT":
            lines.append(f"- Irreconcilable Conflict for Metric: {metric}")
            for d in transparency.get("discrepancies", []):
                if is_public:
                    pub_loc = _public_locator(d.get("locator"))
                    loc_part = f" (Locator: {pub_loc})" if pub_loc else ""
                    lines.append(f"  * Observed Value: {d.get('value')}{loc_part}")
                else:
                    lines.append(f"  * Record {d.get('record_id')}: {d.get('value')} (Locator: {d.get('locator')})")
        elif posture == "SINGLE_SOURCE_UNCORROBORATED":
            lines.append(f"- Metric: {metric} = {val}")
            lines.append("- Note: Single source uncorroborated")
        elif posture == "UNKNOWN":
            subkind = transparency.get("unknown_subkind", "NO_RELIABLE_EVIDENCE_IN_KB")
            lines.append(f"- Unknown: {subkind}")

        # 1b. 12-Metric Season Averages Table (REQ-232 P0-1: optional, 0-byte diff when absent)
        if has_player_season_stats:
            table_lines = _render_season_stats_table_lines(season_stats_table, is_public=is_public)
            if table_lines:
                lines.extend([
                    "",
                    "### Season Averages (Player-Season Grain)",
                    *table_lines,
                ])

        # 1c. Prior Full-Season Baseline (REQ-232 P0-1: historical reference only, 0-byte diff when absent)
        prior_baseline = payload.get("prior_season_baseline")
        if isinstance(prior_baseline, dict) and isinstance(prior_baseline.get("rows"), list) and prior_baseline["rows"]:
            prior_s = str(prior_baseline.get("season") or "UNKNOWN")
            target_s = str(prior_baseline.get("target_season") or season)
            prior_table = _render_season_stats_table_lines(prior_baseline["rows"], is_public=is_public)
            if prior_table:
                lines.extend([
                    "",
                    f"### Prior Full-Season Baseline ({prior_s} — Historical Reference Only, Not {target_s})",
                ])
                if prior_baseline.get("captured_at"):
                    lines.append(f"- Captured At: {prior_baseline['captured_at']}")
                if prior_baseline.get("locator") and not is_public:
                    lines.append(f"- Locator: {prior_baseline['locator']}")
                lines.extend(prior_table)

    # 2. Claim Layer Section (when claims exist)
    claim_trans = transparency.get("claim_transparency") or {}
    claims_list = claim_layer.get("claims") if isinstance(claim_layer, dict) else None
    if claims_list:
        c_posture = claim_trans.get("posture", claim_layer.get("status", "UNKNOWN"))
        lines.extend([
            "",
            "## Claim Evidence",
            f"- Claim Posture: {c_posture}",
        ])
        for rev in claim_trans.get("revision_history", []):
            if is_public:
                safe_stmt = _sanitize_public_free_text(rev.get("statement"))
                lines.append(
                    f"  * Claim ({rev.get('status')}): {safe_stmt}"
                )
            else:
                lines.append(
                    f"  * Claim {rev.get('claim_id')} ({rev.get('status')}): "
                    f"{rev.get('statement')} [prior: {rev.get('prior_claim_id')}]"
                )

    # 3. Document Passage Section (strictly stripped under visibility="public_safe")
    if not is_public and isinstance(doc_layer, dict) and doc_layer.get("verbatim"):
        lines.extend([
            "",
            "## Document Passage",
            f"- Source: {doc_layer.get('source_id')}",
            f"- Locator: {doc_layer.get('locator')}",
            f"> {doc_layer.get('verbatim')}",
        ])

    # 4. External Citations Section (REQ-220 P0-3: ranked & capped with honest disclosure)
    raw_external_citations = payload.get("external_citations")
    if isinstance(raw_external_citations, (list, tuple)) and raw_external_citations:
        effective_citations = (
            [c for c in raw_external_citations if _is_public_safe_citation(c)]
            if is_public
            else list(raw_external_citations)
        )
        if effective_citations:
            from .consumer_surface import select_external_citations

            selection = select_external_citations(
                effective_citations,
                max_external_citations_per_card=max_external_citations_per_card,
            )
            total_linked = selection["total_linked_count"]
            displayed = selection["displayed_count"]
            cap = selection["max_external_citations_per_card"]
            lines.extend([
                "",
                "## External Citations",
                f"- Archive External Evidence: {total_linked} linked, {displayed} displayed (cap={cap})",
            ])
            if selection["truncated"]:
                omitted = total_linked - displayed
                lines.append(
                    f"- Truncated: {omitted} additional linked archive document(s) omitted from card surface"
                )
            for cite in selection["selected"]:
                tier = cite.get("source_tier") or "UNKNOWN"
                comp = cite.get("completeness") or "unknown"
                pub = cite.get("published_at") or "-"
                doc_id = cite.get("doc_id") or "-"
                url = cite.get("canonical_url") or ""
                rev_note = ""
                if cite.get("disclosure_posture") == "LOUD_REVISION" or cite.get("revision_summary"):
                    rev_note = " [LOUD_REVISION]"
                url_part = f" ({url})" if url else ""
                if is_public:
                    raw_cite_title = str(cite.get("title") or "").strip()
                    raw_cite_doc_id = str(cite.get("doc_id") or "").strip()
                    if raw_cite_doc_id and raw_cite_title.casefold() == raw_cite_doc_id.casefold():
                        raw_cite_title = ""
                    pub_title = _sanitize_public_free_text(raw_cite_title, fallback="-")
                    lines.append(
                        f"  * [{tier}] ({comp}, {pub}) {pub_title}{url_part}{rev_note}"
                    )
                else:
                    title_str = cite.get("title") or cite.get("doc_id") or "-"
                    lines.append(
                        f"  * [{tier}] ({comp}, {pub}) {title_str} — {doc_id}{url_part}{rev_note}"
                    )

    # 5. Revision Disclosures Section (REQ-220 P0-2 / P0-3: LOUD_REVISION disclosure)
    rev_disclosures = payload.get("revision_disclosures")
    if not rev_disclosures and isinstance(payload.get("revision_summary"), dict):
        rev_disclosures = [payload["revision_summary"]]
    if isinstance(rev_disclosures, (list, tuple)) and rev_disclosures:
        lines.extend([
            "",
            "## Revision Disclosures",
        ])
        for rev in rev_disclosures:
            if not isinstance(rev, dict):
                continue
            posture_label = rev.get("disclosure_posture") or "LOUD_REVISION"
            seq = rev.get("revision_seq") or "-"
            if is_public:
                safe_notice = _sanitize_public_free_text(
                    rev.get("disclosure_notice"),
                    fallback=f"Document revision {seq} recorded",
                )
                lines.append(f"- [{posture_label}] {safe_notice}")
            else:
                prior_id = rev.get("prior_doc_id") or rev.get("prior_record_id") or "-"
                new_id = rev.get("new_doc_id") or rev.get("new_record_id") or "-"
                notice = rev.get("disclosure_notice") or (
                    f"Document revision {seq}: {new_id} supersedes {prior_id}"
                )
                lines.append(f"- [{posture_label}] {notice}")

    # 6. Registration & Identity Profile Section (REQ-223 P0-3/P0-4: optional, lossless)
    reg_profile = payload.get("registration_profile")
    has_v223_extension = False
    if isinstance(reg_profile, dict) and reg_profile:
        has_v223_extension = True
        lines.extend([
            "",
            "## Registration & Identity Profile",
        ])
        if reg_profile.get("player_name"):
            lines.append(f"- Player Name: {reg_profile['player_name']}")
        if reg_profile.get("player_name_en"):
            lines.append(f"- English Name: {reg_profile['player_name_en']}")
        if reg_profile.get("player_uid"):
            lines.append(f"- Player UID: {reg_profile['player_uid']}")
        if reg_profile.get("player_id"):
            lines.append(f"- Official Player ID: {reg_profile['player_id']}")
        if reg_profile.get("current_club"):
            lines.append(f"- Current Club: {reg_profile['current_club']}")
        clubs_hist = reg_profile.get("clubs_history")
        if isinstance(clubs_hist, list) and clubs_hist:
            lines.append(f"- Clubs History: {', '.join(str(c) for c in clubs_hist)}")
        if reg_profile.get("registration_type"):
            lines.append(f"- Registration Type: {reg_profile['registration_type']}")
        if reg_profile.get("position"):
            lines.append(f"- Position: {reg_profile['position']}")
        if reg_profile.get("jersey_number"):
            lines.append(f"- Jersey Number: {reg_profile['jersey_number']}")

        # REQ-231 P0-2: Rich domestic contract & cross-season history block (optional, 0-byte diff when absent)
        dom_cur = reg_profile.get("domestic_current")
        if isinstance(dom_cur, dict) and dom_cur:
            if dom_cur.get("club_official") and not reg_profile.get("current_club"):
                lines.append(f"- Current Club: {dom_cur['club_official']}")
            if dom_cur.get("registration_stage"):
                lines.append(f"- Registration Stage: {dom_cur['registration_stage']}")
            if dom_cur.get("registration_method"):
                lines.append(f"- Registration Method: {dom_cur['registration_method']}")
            contract_cat = str(dom_cur.get("contract_category") or "").strip() or "未公示 (UNKNOWN)"
            contract_term = str(dom_cur.get("contract_term_official") or "").strip() or "未公示 (UNKNOWN)"
            lines.append(f"- Contract Category: {contract_cat}")
            lines.append(f"- Official Contract Term / Expiry: {contract_term}")
            if dom_cur.get("former_club"):
                lines.append(f"- Former Club: {dom_cur['former_club']}")
            if dom_cur.get("registration_status"):
                lines.append(f"- Registration Status: {dom_cur['registration_status']}")
            if dom_cur.get("remarks"):
                lines.append(f"- Remarks: {dom_cur['remarks']}")
            lines.append(
                "- Official Salary Disclosure: 官方仅公示合同类别与期限，个人实领薪资未公开 (Unknown != 0)"
            )

        dom_hist = reg_profile.get("domestic_history")
        if isinstance(dom_hist, list) and dom_hist:
            sorted_hist = sorted(
                (h for h in dom_hist if isinstance(h, dict)),
                key=lambda h: str(h.get("season") or ""),
                reverse=True,
            )[:3]
            if sorted_hist:
                lines.extend([
                    "",
                    "### Cross-Season Registration History",
                ])
                for h in sorted_hist:
                    h_season = str(h.get("season") or "-")
                    h_club = str(h.get("club_official") or "-")
                    h_cat = str(h.get("contract_category") or "").strip() or "未公示 (UNKNOWN)"
                    h_term = str(h.get("contract_term_official") or "").strip() or "未公示 (UNKNOWN)"
                    h_method = str(h.get("registration_method") or "").strip() or "-"
                    h_former = str(h.get("former_club") or "").strip() or "-"
                    lines.append(
                        f"- {h_season} | {h_club} | {h_cat} | {h_term} | {h_method} | {h_former}"
                    )

        # REQ-231 P0-2: Rich foreign registration block (optional, 0-byte diff when absent)
        for_reg = reg_profile.get("foreign_registration")
        if isinstance(for_reg, dict) and for_reg:
            if for_reg.get("club") and not reg_profile.get("current_club"):
                lines.append(f"- Current Club: {for_reg['club']}")
            if for_reg.get("player_en") and not reg_profile.get("player_name_en"):
                lines.append(f"- English Name: {for_reg['player_en']}")
            if for_reg.get("player_zh"):
                lines.append(f"- Chinese Name: {for_reg['player_zh']}")
            if for_reg.get("nationality"):
                lines.append(f"- Nationality: {for_reg['nationality']}")
            if for_reg.get("position") and not reg_profile.get("position"):
                lines.append(f"- Position: {for_reg['position']}")
            if for_reg.get("jersey_number") and not reg_profile.get("jersey_number"):
                lines.append(f"- Jersey Number: {for_reg['jersey_number']}")
            if for_reg.get("published_at"):
                lines.append(f"- Official Snapshot Published At: {for_reg['published_at']}")
            if not is_public:
                if for_reg.get("doc_id"):
                    lines.append(f"- Snapshot doc_id: {for_reg['doc_id']}")
                if for_reg.get("raw_sha256"):
                    lines.append(f"- Snapshot raw_sha256: {for_reg['raw_sha256']}")
            lines.append(
                "- Data Layer: evidence / candidate_observation (Statement != Fact)"
            )

    # 7. Recent Single-Game Log Section (REQ-223 P0-4: PLAYER_GAME_STATS grain, lossless;
    # omitted for pure coach in wiki_v240 when no player game stats exist)
    recent_games = payload.get("recent_games_summary")
    if isinstance(recent_games, dict) and not is_pure_coach_wiki:
        has_v223_extension = True

        def _fmt_num(v: Any) -> str:
            if v is None:
                return "UNKNOWN"
            if isinstance(v, float):
                return f"{v:.1f}" if not v.is_integer() else f"{v:.1f}"
            return str(v)

        def _fmt_pct(made: Any, att: Any, pct: Any) -> str:
            if made is None or att is None:
                return "UNKNOWN"
            if pct is None:
                return f"{made}/{att} (N/A)"
            return f"{made}/{att} ({float(pct) * 100:.1f}%)"

        avgs = recent_games.get("averages") or {}
        st = recent_games.get("shooting_totals") or {}
        win_n = recent_games.get("window", 5)
        games_list = recent_games.get("games") or []
        played_n = recent_games.get("played_games_in_window", len(games_list))
        dnp_n = recent_games.get("dnp_games_count", 0)
        lines.extend([
            "",
            "## Recent Single-Game Log (Player-Game Grain)",
            "- Grain: PLAYER_GAME_STATS (separate from PLAYER_SEASON_STATS; never merged into season totals)",
            f"- Window Summary (Last {win_n} Played Games): played={played_n}, dnp_excluded={dnp_n}",
            (
                f"- Averages: PTS={_fmt_num(avgs.get('points'))}, REB={_fmt_num(avgs.get('rebounds'))}, "
                f"AST={_fmt_num(avgs.get('assists'))}, STL={_fmt_num(avgs.get('steals'))}, "
                f"BLK={_fmt_num(avgs.get('blocks'))}, MIN={_fmt_num(avgs.get('minutes_played'))}"
            ),
            (
                f"- Shooting Totals: FG={_fmt_pct(st.get('fg_made'), st.get('fg_attempted'), st.get('fg_pct'))}, "
                f"3P={_fmt_pct(st.get('tp_made'), st.get('tp_attempted'), st.get('tp_pct'))}, "
                f"FT={_fmt_pct(st.get('ft_made'), st.get('ft_attempted'), st.get('ft_pct'))}"
            ),
            (
                f"- Latest Game Date: {recent_games.get('latest_game_date') or '-'} | "
                f"Latest Captured At: {recent_games.get('latest_captured_at') or '-'}"
            ),
        ])
        if games_list:
            lines.extend([
                "",
                "| Date | Round | Opponent | MIN | PTS-REB-AST | FG / 3P / FT | Locator | Revision |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ])
            for g in games_list:
                if not isinstance(g, dict):
                    continue
                m = g.get("metrics") or {}
                prov = g.get("provenance") or {}
                g_date = g.get("game_date") or "-"
                rnd = g.get("round_label") or "-"
                raw_opp_name = str(g.get("opponent_team_name") or "").strip()
                raw_opp_text = str(g.get("opponent") or "").strip()
                raw_opp_id = g.get("opponent_team_id")
                if raw_opp_name and not raw_opp_name.isdigit():
                    opp = raw_opp_name
                elif raw_opp_text and not raw_opp_text.isdigit():
                    opp = raw_opp_text
                elif raw_opp_id is not None and str(raw_opp_id).strip():
                    opp = _resolve_team_name_zh(
                        raw_opp_id,
                        fallback_name=(
                            raw_opp_name
                            if raw_opp_name and not raw_opp_name.isdigit()
                            else (raw_opp_text if raw_opp_text and not raw_opp_text.isdigit() else None)
                        ),
                    )
                elif raw_opp_name:
                    opp = _resolve_team_name_zh(raw_opp_name, fallback_name=None)
                elif raw_opp_text:
                    opp = _resolve_team_name_zh(raw_opp_text, fallback_name=None)
                else:
                    opp = "-"
                mins = _fmt_num(m.get("minutes_played"))
                pts = "UNKNOWN" if m.get("points") is None else str(m.get("points"))
                reb = "UNKNOWN" if m.get("rebounds") is None else str(m.get("rebounds"))
                ast = "UNKNOWN" if m.get("assists") is None else str(m.get("assists"))
                fg_s = (
                    f"{m.get('field_goals_made')}-{m.get('field_goals_attempted')}"
                    if m.get("field_goals_made") is not None and m.get("field_goals_attempted") is not None
                    else "UNKNOWN"
                )
                tp_s = (
                    f"{m.get('three_point_made')}-{m.get('three_point_attempted')}"
                    if m.get("three_point_made") is not None and m.get("three_point_attempted") is not None
                    else "UNKNOWN"
                )
                ft_s = (
                    f"{m.get('free_throws_made')}-{m.get('free_throws_attempted')}"
                    if m.get("free_throws_made") is not None and m.get("free_throws_attempted") is not None
                    else "UNKNOWN"
                )
                loc = "-" if is_public else (
                    prov.get("doc_id") or (
                        str(prov.get("raw_sha256") or "")[:12] if prov.get("raw_sha256") else "-"
                    )
                )
                rev_mark = "[LOUD_REVISION]" if g.get("is_revised") else "-"
                lines.append(
                    f"| {g_date} | {rnd} | {opp} | {mins} | {pts}-{reb}-{ast} | {fg_s} / {tp_s} / {ft_s} | {loc} | {rev_mark} |"
                )
        else:
            lines.append(
                f"- Played Games in Window: 0 (no played appearances recorded in window; dnp_excluded={dnp_n})"
            )

        game_revs = recent_games.get("revision_summaries") or []
        if game_revs:
            lines.append("")
            for grev in game_revs:
                if not isinstance(grev, dict):
                    continue
                g_posture = grev.get("disclosure_posture") or "LOUD_REVISION"
                if is_public:
                    g_notice = _sanitize_public_free_text(
                        grev.get("disclosure_notice"),
                        fallback="Single-game record revised",
                    )
                else:
                    g_notice = grev.get("disclosure_notice") or (
                        f"{grev.get('new_record_id')} supersedes {grev.get('prior_record_id')}"
                    )
                lines.append(f"- [{g_posture}] {g_notice}")
    elif (
        not is_pure_coach_wiki
        and isinstance(payload.get("single_game_stats_gap"), dict)
        and payload["single_game_stats_gap"].get("available") is False
    ):
        has_v223_extension = True
        degraded = bool(payload["single_game_stats_gap"].get("degraded"))
        gap_line = (
            "- Recent Single-Game Stats: NOT_AVAILABLE_IN_CURRENT_SNAPSHOT "
            "(Unknown != 0; 严禁凭外部记忆编造单场得分)"
        )
        if degraded:
            gap_line += " [云端单场数据源降级 / cloud single-game source degraded]"
        lines.extend([
            "",
            "## Recent Single-Game Log (Player-Game Grain)",
            gap_line,
        ])

    # 8. Wiki v2.4.0 Elastic Sections (strictly gated on card_style == "wiki_v240")
    if is_wiki:
        has_v223_extension = True

        # 8a. Coaching Role Facets (3-facet institutional governance)
        raw_facets = payload.get("coach_role_facets")
        if raw_facets is not None:
            facets_seq = (
                list(raw_facets)
                if isinstance(raw_facets, (list, tuple))
                else [raw_facets]
            )
            facet_dicts: List[Dict[str, Any]] = []
            for f_item in facets_seq:
                if hasattr(f_item, "to_dict") and callable(f_item.to_dict):
                    facet_dicts.append(dict(f_item.to_dict()))
                elif isinstance(f_item, Mapping):
                    facet_dicts.append(dict(f_item))
            if facet_dicts:
                lines.extend([
                    "",
                    "## Coaching Role Facets",
                ])
                for fd in facet_dicts:
                    f_season = str(fd.get("season") or season or "-")
                    f_org = str(fd.get("organization_id") or "").strip()
                    l_role = str(fd.get("league_listed_role") or "OBSERVED_EMPTY")
                    c_role = str(fd.get("club_appointed_role") or "OBSERVED_EMPTY")
                    g_role = str(fd.get("gameday_acting_role") or "OBSERVED_EMPTY")
                    org_part = f" ({f_org})" if f_org else ""
                    lines.append(
                        f"- Season {f_season}{org_part}: "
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

        # 8b. Career Role Tenures (Player-to-Coach unified PERS-* profile; Editorial Iron Rule 1)
        unified_prof = payload.get("unified_profile")
        tenures_raw = payload.get("role_tenures")
        if tenures_raw is None and isinstance(unified_prof, Mapping):
            tenures_raw = unified_prof.get("role_tenures")
        if isinstance(tenures_raw, (list, tuple)) and tenures_raw:
            tenure_dicts: List[Dict[str, Any]] = []
            for t in tenures_raw:
                td = t.to_dict() if hasattr(t, "to_dict") and callable(t.to_dict) else (
                    dict(t) if isinstance(t, Mapping) else None
                )
                if td:
                    tenure_dicts.append(td)
            scoped_tenures = enforce_authority_scope(tenure_dicts)
            accepted_tenures = [
                *scoped_tenures["accepted_official"],
                *scoped_tenures["accepted_non_official"],
            ]
            if accepted_tenures:
                lines.extend([
                    "",
                    "## Career Role Tenures",
                ])
                if isinstance(unified_prof, Mapping):
                    p_uid = str(unified_prof.get("person_uid") or "").strip()
                    if p_uid:
                        lines.append(f"- Person UID: {p_uid}")
                    linked_uids = unified_prof.get("linked_player_uids") or ()
                    if linked_uids:
                        lines.append(
                            f"- Linked Player UIDs: {', '.join(str(x) for x in linked_uids)}"
                        )
                    if unified_prof.get("is_player_to_coach_transition"):
                        lines.append("- Career Transition: PLAYER -> COACH (unified lifetime profile)")
                for td in accepted_tenures:
                    t_role = str(td.get("role") or "-")
                    raw_t_org = str(td.get("organization_name") or td.get("club") or td.get("organization_id") or "-")
                    if raw_t_org.upper().startswith("ORG-CBA-"):
                        from .canonical_projection import ORG_ID_TO_HISTORICAL_NAMES
                        raw_t_org = (ORG_ID_TO_HISTORICAL_NAMES.get(raw_t_org.upper()) or (raw_t_org,))[-1]
                    t_org = raw_t_org
                    t_start = str(td.get("season_start") or td.get("start_date") or "-")
                    t_end = str(td.get("season_end") or td.get("end_date") or "PRESENT")
                    t_scope = str(td.get("authority_scope") or "").strip().upper()
                    lines.append(f"- {t_start}..{t_end} | {t_role} | {t_org} [{t_scope}]")

        # 8c. Narrative & Key Stories (1-to-3 projected StoryRecords; Editorial Iron Rule 3)
        proj_stories = payload.get("projected_stories")
        if proj_stories is None:
            proj_stories = payload.get("story_records")
        if isinstance(proj_stories, (list, tuple)) and proj_stories:
            normalized_stories: List[Dict[str, Any]] = []
            for st_raw in proj_stories:
                if not isinstance(st_raw, Mapping):
                    continue
                st_copy = dict(st_raw)
                if not st_copy.get("canonical_source_id") and isinstance(st_copy.get("canonical_source"), Mapping):
                    c_src_id = str(st_copy["canonical_source"].get("source_id") or "").strip()
                    if c_src_id:
                        st_copy["canonical_source_id"] = c_src_id
                normalized_stories.append(st_copy)
            deduped_stories = dedup_reprints_and_preserve_discrepancies(normalized_stories)
            story_lines: List[str] = []
            for st_item in deduped_stories["canonical_items"]:
                src_kind = str(
                    st_item.get("source_kind")
                    or (
                        st_item.get("canonical_source", {}).get("source_kind")
                        if isinstance(st_item.get("canonical_source"), Mapping)
                        else ""
                    )
                    or ""
                ).strip().lower()
                if is_public and src_kind == "unreferenced_encyclopedia":
                    continue
                vis_pol = st_item.get("visibility_policy")
                if is_public and isinstance(vis_pol, Mapping) and vis_pol.get("public_export_allowed") is False:
                    continue
                st_season = str(st_item.get("occurred_season") or "-")
                st_title = str(st_item.get("title") or "-")
                st_role = str(st_item.get("participant_role") or "").strip()
                raw_sum = str(
                    st_item.get("summary")
                    or st_item.get("public_perspective_summary")
                    or st_item.get("claim")
                    or ""
                ).strip()
                if is_public:
                    st_title = _sanitize_public_free_text(st_title, fallback="-")
                    st_sum = _sanitize_public_free_text(raw_sum, fallback="-")
                else:
                    st_sum = raw_sum or "-"
                role_part = f" ({st_role})" if st_role else ""
                story_lines.append(f"- [{st_season}]{role_part} {st_title}: {st_sum}")
                if not is_public and st_item.get("internal_verbatim_or_note"):
                    story_lines.append(
                        f"  * Internal Note: {st_item['internal_verbatim_or_note']}"
                    )
            if story_lines:
                lines.extend([
                    "",
                    "## Narrative & Key Stories",
                    *story_lines,
                ])

        # 8d. Timeline & Multi-Source Observations (Editorial Iron Rules 2 & 3)
        raw_timeline = payload.get("timeline_events")
        if isinstance(raw_timeline, (list, tuple)) and raw_timeline:
            filtered_tl = filter_timeline_events_silence_not_cause(raw_timeline)
            deduped_tl = dedup_reprints_and_preserve_discrepancies(
                filtered_tl["main_timeline"]
            )
            tl_lines: List[str] = []
            for ev in deduped_tl["canonical_items"]:
                ev_src_kind = str(ev.get("source_kind") or "").strip().lower()
                if is_public and ev_src_kind == "unreferenced_encyclopedia":
                    continue
                ev_kind = str(ev.get("event_kind") or "EVENT")
                raw_ev_sum = str(ev.get("summary") or ev.get("claim") or "-")
                ev_sum = (
                    _sanitize_public_free_text(raw_ev_sum, fallback="-")
                    if is_public
                    else raw_ev_sum
                )
                tl_lines.append(f"- [{ev_kind}] {ev_sum}")
            if tl_lines:
                lines.extend([
                    "",
                    "## Timeline & Multi-Source Observations",
                    *tl_lines,
                ])

        # 8e. Unreferenced Encyclopedia Quarantine (Editorial Iron Rule 4)
        raw_clues = payload.get("encyclopedia_clues")
        if isinstance(raw_clues, (list, tuple)) and raw_clues:
            clue_lines = quarantine_unreferenced_encyclopedia_clues(
                raw_clues, visibility=vis
            )
            if clue_lines:
                lines.extend([
                    "",
                    "## Internal Clues (Quarantined)",
                    *clue_lines,
                ])

    if has_v223_extension:
        from .consumer_surface import scrub_raw_drive_ids_for_consumer

        body_text = scrub_raw_drive_ids_for_consumer("\n".join(lines))
        final_text = body_text + "\n\nend_marker: true\n"
    else:
        lines.extend([
            "",
            "end_marker: true",
        ])
        final_text = "\n".join(lines) + "\n"

    if has_obs_horizon:
        from .consumer_surface import assert_no_exaggerated_coverage_claims

        assert_no_exaggerated_coverage_claims(final_text, obs_horizon)

    if is_public:
        verify_public_safe_card_text(final_text)

    return final_text


MEASUREMENT_PROTOCOL = (
    {"check": "pagination",
     "what_to_measure": "Whether paged reads return every page and "
                         "the consumer can detect a missing page.",
     "pass_criterion": "All pages retrieved; a missing page is detected, "
                        "never silently treated as complete.",
     "phase": "PHASE_2_SEPARATELY_AUTHORIZED", "status": "NOT_VERIFIED"},
    {"check": "folder_children_limits",
     "what_to_measure": "Maximum directly readable children per folder "
                         "and the behaviour past that limit.",
     "pass_criterion": "The limit is measured; exceeding it is detected, "
                        "never silently truncated.",
     "phase": "PHASE_2_SEPARATELY_AUTHORIZED", "status": "NOT_VERIFIED"},
    {"check": "sheets_ranges",
     "what_to_measure": "Whether native range reads return exact rows "
                         "for a routed slice key.",
     "pass_criterion": "Range reads match the routed key exactly.",
     "phase": "PHASE_2_SEPARATELY_AUTHORIZED", "status": "NOT_VERIFIED"},
    {"check": "sheets_cell_limits",
     "what_to_measure": "Maximum cells per scan and the behaviour past "
                         "that limit.",
     "pass_criterion": "The limit is measured; exceeding it is detected, "
                        "never silently truncated.",
     "phase": "PHASE_2_SEPARATELY_AUTHORIZED", "status": "NOT_VERIFIED"},
    {"check": "json_mime_searchability",
     "what_to_measure": "Whether JSON MIME content is searchable and "
                         "fully readable through the connector.",
     "pass_criterion": "JSON content is fully readable with types "
                        "preserved, or the format is rejected.",
     "phase": "PHASE_2_SEPARATELY_AUTHORIZED", "status": "NOT_VERIFIED"},
    {"check": "docs_revision_export_stability",
     "what_to_measure": "Whether a Docs revision and locator survive "
                         "rendering/export unchanged.",
     "pass_criterion": "Revision and locator bind to the same text on "
                        "re-read, or the binding is reported broken.",
     "phase": "PHASE_2_SEPARATELY_AUTHORIZED", "status": "NOT_VERIFIED"},
)


class KcRenderError(KcError):
    """Fail-closed rendering contract violation."""


def _marker_line(end_marker: bool) -> str:
    return "end_marker: true" if end_marker else "end_marker: false"


def render_json_slice(slice_dict: Dict[str, Any]) -> str:
    """JSON candidate rendering. The slice's own end_marker is carried
    verbatim; this function never upgrades an incomplete slice."""
    rendered = dict(slice_dict)
    rendered["rendering_kind"] = "json_slice"
    rendered["readability"] = READABILITY_STATUS
    return json.dumps(rendered, ensure_ascii=False, sort_keys=True,
                      indent=2)


def render_markdown_table(slice_dict: Dict[str, Any]) -> str:
    """Markdown field-table candidate rendering, with an explicit end
    marker line the consumer can verify."""
    lines = [
        "# Slice: %s / %s / %s / %s"
        % (slice_dict["player_uid"], slice_dict["season"],
           slice_dict["match_type"], slice_dict["scope"]),
        "",
        "| metric | value | unit |",
        "| --- | --- | --- |",
    ]
    for metric in slice_dict.get("supported_metrics", []):
        entry = slice_dict["metrics"][metric]
        lines.append("| %s | %s | %s |"
                     % (metric, entry["value"], entry["unit"]))
    lines.append("")
    lines.append(_marker_line(bool(slice_dict.get("end_marker"))))
    return "\n".join(lines) + "\n"


def render_passage_doc(passage: Dict[str, Any], *,
                       evidence_verified: bool = False) -> str:
    """INTERNAL primitive: passage text-doc candidate rendering:
    title, excerpt, revision, locator, digest, and an explicit end
    marker line. The caller must assert evidence_verified=True —
    otherwise this raises instead of stamping an unverified passage as
    complete. The flag is trusted ONLY when set by
    kc_consume.ConsumeSession.render_verified() after its own
    verification; a caller-set True is not a consumer trust signal.
    Consumer rendering must go through kc_consume.render_verified()."""
    if evidence_verified is not True:
        raise KcRenderError("PASSAGE_EVIDENCE_NOT_VERIFIED")
    lines = [
        "# %s" % passage.get("title", passage["source_id"]),
        "",
        passage["text"],
        "",
        "source_id: %s" % passage["source_id"],
        "revision: %s" % passage["revision"],
        "locator: %s" % passage["locator"],
        "digest: %s" % passage["digest"],
        "",
        "end_marker: true",
    ]
    return "\n".join(lines) + "\n"


def render_catalog(catalog: Dict[str, Any]) -> str:
    """Catalog candidate rendering. The input must already be complete
    (complete True AND end_marker True); anything else raises instead
    of being stamped complete. Slice-level completeness remains the
    slices' own end markers."""
    if catalog.get("complete") is not True \
            or catalog.get("end_marker") is not True:
        raise KcRenderError("CATALOG_NOT_COMPLETE")
    rendered = dict(catalog)
    rendered["rendering_kind"] = "json_catalog"
    rendered["readability"] = READABILITY_STATUS
    rendered["end_marker"] = True
    return json.dumps(rendered, ensure_ascii=False, sort_keys=True,
                      indent=2)


def parse_rendered(text: str, *, kind: str) -> Dict[str, Any]:
    """Parse a rendering and enforce its end marker. A missing or
    false end marker raises KcRenderError — partial content is never
    returned as complete. For markdown/text, the marker must be the
    LAST non-empty line, exactly "end_marker: true": an occurrence
    embedded in body text does not count."""
    if kind == "json":
        parsed = json.loads(text)
        if parsed.get("end_marker") is not True:
            raise KcRenderError("RENDERING_END_MARKER_MISSING")
        return parsed
    if kind in ("markdown", "text"):
        nonempty = [line.strip() for line in text.splitlines()
                    if line.strip()]
        if not nonempty or nonempty[-1] != "end_marker: true":
            raise KcRenderError("RENDERING_END_MARKER_MISSING")
        return {"end_marker": True}
    raise KcRenderError(f"UNKNOWN_RENDERING_KIND:{kind}")


def check_completeness(text: str, *, kind: str) -> bool:
    """True only if the rendering parses with a true end marker."""
    try:
        parse_rendered(text, kind=kind)
    except (KcRenderError, ValueError):
        return False
    return True


def measurement_protocol() -> List[Dict[str, Any]]:
    """A copy of the Phase-2 measurement protocol as data. Every check
    is NOT_VERIFIED until separately authorized measurement runs."""
    return [dict(check) for check in MEASUREMENT_PROTOCOL]
