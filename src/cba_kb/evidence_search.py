"""REQ-265 Dual-Channel MCP 2.0: Stdlib FTS5/BM25 Evidence Search, Paragraph Reader & Four-Time Change Ledger.

100% Python stdlib (`sqlite3` FTS5 + deterministic BM25 fallback, zero third-party dependencies).
Enforces pre-scoring tier gate: unauthorized documents (`club_media` / `internal_full` /
`NEEDS_SOURCE` / `INTERNAL_CLUE`) are physically excluded BEFORE indexing/scoring/counting.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from .club_registry import _CLUB_SPECS, ClubRegistry
from .identity_links import evidence_row_fingerprint, evidence_verified
from .mcp_auth import TIER_RANK

_CJK_SEQ_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOK_RE = re.compile(r"[a-z0-9_]+")
_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_BLOCKED_PUBLIC_EPISTEMIC = frozenset({
    "NEEDS_SOURCE",
    "INTERNAL_CLUE",
    "UNVERIFIED",
    "UNVERIFIED_EXTERNAL_CONFLICT",
})
_BLOCKED_PUBLIC_KINDS = frozenset({
    "unreferenced_encyclopedia",
    "internal_memo",
    "internal_note",
    "archived_raw",
})
_VISIBLE_TIERS_MAP: Dict[str, Tuple[str, ...]] = {
    "public": ("public_safe",),
    "club_media": ("public_safe", "club_media"),
    "club_scout": ("public_safe", "club_media", "internal_full"),
    "owner": ("public_safe", "club_media", "internal_full"),
}

_FTS5_AVAILABLE: Optional[bool] = None


_STATE_MEDIA_NAMES = (
    "新华社",
    "新华网",
    "央视",
    "cctv",
    "人民日报",
    "中新社",
    "中国新闻社",
    "光明日报",
    "中国体育报",
)
_OFFICIAL_URL_DOMAINS = (
    "cbaleague.com",
    "cba.net.cn",
    "fiba.basketball",
    "sport.gov.cn",
)


def _first_not_none(*vals: Any) -> Any:
    for v in vals:
        if v is not None:
            return v
    return None


def _parse_nonneg_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    return iv if iv >= 0 else None


def extract_standing_fields(
    row: Optional[Mapping[str, Any]],
) -> Tuple[Optional[int], Optional[int], Optional[int], bool]:
    """Normalize standings fields across reg_wins/wins/regular_season.* shapes."""
    if not isinstance(row, Mapping):
        return (None, None, None, False)
    reg_nested = row.get("regular_season") if isinstance(row.get("regular_season"), Mapping) else {}
    wins = _parse_nonneg_int(
        _first_not_none(row.get("reg_wins"), row.get("wins"), reg_nested.get("wins"))
    )
    losses = _parse_nonneg_int(
        _first_not_none(row.get("reg_losses"), row.get("losses"), reg_nested.get("losses"))
    )
    rank_raw = _first_not_none(row.get("reg_rank"), row.get("rank"), reg_nested.get("rank"))
    is_tied = bool(
        row.get("reg_rank_is_tied")
        or row.get("rank_is_tied")
        or reg_nested.get("rank_is_tied")
        or reg_nested.get("is_tied")
    )
    rank: Optional[int] = None
    if isinstance(rank_raw, bool):
        rank = None
    elif isinstance(rank_raw, (int, float)):
        rv = int(rank_raw)
        if rv > 0:
            rank = rv
    elif isinstance(rank_raw, str):
        rs = rank_raw.strip()
        if rs:
            if "并列" in rs or rs.upper().startswith("T"):
                is_tied = True
            m = re.search(r"(\d+)", rs)
            if m:
                rv = int(m.group(1))
                if rv > 0:
                    rank = rv
    rank_end = _parse_nonneg_int(
        _first_not_none(row.get("reg_rank_end"), row.get("rank_end"), reg_nested.get("rank_end"))
    )
    if rank is not None and rank_end is not None and rank_end > rank:
        is_tied = True
    rank_disp = str(
        _first_not_none(
            row.get("reg_rank_display"), row.get("rank_display"), reg_nested.get("rank_display")
        )
        or ""
    ).strip()
    if "并列" in rank_disp or rank_disp.upper().startswith("T"):
        is_tied = True
    return (wins, losses, rank, is_tied)


def format_standing_brief(row: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Format compact Chinese standing brief without inventing 0 for unknown values."""
    wins, losses, rank, is_tied = extract_standing_fields(row)
    if wins is None or losses is None:
        return None
    if rank is not None:
        return (
            f"{wins}胜{losses}负（并列第{rank}名）"
            if is_tied
            else f"{wins}胜{losses}负（第{rank}名）"
        )
    return f"{wins}胜{losses}负"


def _is_official_host(url_raw: Any) -> bool:
    """Validate URL host strictly against official domain boundaries (prevents evil.example/cbaleague.com)."""
    s = str(url_raw or "").strip()
    if not s:
        return False
    try:
        parsed = urlsplit(s)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("https", "http"):
        return False
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in _OFFICIAL_URL_DOMAINS)


def classify_evidence_grade_and_badge(
    record: Mapping[str, Any], *, domain: Optional[str] = None
) -> Tuple[str, str, str]:
    """Deterministically classify a record into (evidence_grade A/B/C/D, source_badge, epistemic_status)."""
    dom = str(domain or record.get("domain") or "").strip().lower()
    if dom in ("social_posts", "social_post") or (
        record.get("post_id") and not record.get("story_id") and not record.get("event_id")
    ):
        acc_type = str(record.get("account_type") or "").strip().upper()
        has_org = bool(str(record.get("organization_id") or "").strip())
        has_person = bool(str(record.get("person_uid") or "").strip())
        if acc_type in ("CLUB_OFFICIAL", "TEAM_OFFICIAL", "CLUB") or (has_org and not has_person):
            return ("C", "[C·俱乐部官方]", "SELF_STATEMENT")
        return ("D", "[D·当事人自述]", "SELF_STATEMENT")

    if dom in (
        "match_results",
        "game_logs",
        "game_stat_revisions",
        "season_stats",
        "physical_combine_metrics",
    ):
        return ("A", "[A·CBA官方数据]", "CANONICAL_FACT")

    if dom in ("domestic_registrations", "foreign_registrations"):
        return ("A", "[A·CBA注册公示]", "CANONICAL_FACT")

    if dom in ("official_events", "official_event") or record.get("event_id"):
        ev_dom = str(record.get("event_domain") or "").strip().upper()
        title_s = str(record.get("title") or "")
        if ev_dom == "REGISTRATION_NOTICE" or "注册" in title_s:
            return ("A", "[A·CBA注册公示]", "CANONICAL_FACT")
        return ("A", "[A·官方公告]", "CANONICAL_FACT")

    c_src = record.get("canonical_source") if isinstance(record.get("canonical_source"), Mapping) else {}
    publisher = str(c_src.get("publisher") or record.get("publisher") or "").strip()
    source_kind = str(c_src.get("source_kind") or record.get("source_kind") or "").strip().lower()
    src_url = str(c_src.get("url") or record.get("source_url") or "").strip()
    title = str(c_src.get("title") or record.get("title") or "").strip()
    auth_tier = str(record.get("authority_tier") or c_src.get("authority_tier") or "").strip().upper()
    c_kind = str(record.get("content_kind") or "").strip().upper()
    e_kind = str(record.get("envelope_kind") or "").strip().upper()
    ep_stat = str(record.get("epistemic_status") or "").strip().upper()

    if c_kind == "PREGAME_CONSENSUS_SNAPSHOT" or e_kind == "PREGAME_CONSENSUS_SNAPSHOT" or ep_stat == "REFERENCE_BENCHMARK":
        return ("C", "[C·赛前一致预期]", "REFERENCE_BENCHMARK")

    if auth_tier == "OFFICIAL_CBA" or (not auth_tier and ep_stat == "OFFICIAL_FACT" and source_kind == "evidence_chunk"):
        if c_kind in ("CBA_REGISTRATION", "DOMESTIC_REGISTRATION", "FOREIGN_REGISTRATION") or (
            "CBA" in title.upper() and "注册" in title
        ):
            return ("A", "[A·CBA注册公示]", "OFFICIAL_FACT")
        _non_reg_notice_kw = ("处罚", "纪律", "停赛", "罚款", "通报批评", "违规", "追罚", "禁赛", "裁决", "赛程", "赛果")
        if (
            "注册" in title
            or c_kind in ("REGISTRATION_NOTICE", "OFFICIAL_REGISTRATION", "GRASSROOTS_REGISTRATION")
            or (
                "公示" in title
                and ("名单" in title or "运动员" in title)
                and not any(kw in title for kw in _non_reg_notice_kw)
            )
        ):
            return ("A", "[A·官方注册公示]", "OFFICIAL_FACT")
        return ("A", "[A·官方文献]", "OFFICIAL_FACT")

    if auth_tier == "STATE_MEDIA":
        return ("B", "[B·权威央媒]", "AUTHORITATIVE_MEDIA_REPORT")

    if auth_tier == "CLUB_OFFICIAL":
        return ("C", "[C·俱乐部官方]", "ATTRIBUTED_REPORT")

    if auth_tier == "MEDIA_CHRONICLER":
        return ("C", "[C·专业媒体]", "ATTRIBUTED_REPORT")

    if _is_official_host(src_url) or (
        source_kind in ("league_official", "official_notice", "official_stats", "cba_official")
        and not src_url
    ):
        if "注册" in title:
            return ("A", "[A·CBA注册公示]", "CANONICAL_FACT")
        return ("A", "[A·官方公告]", "CANONICAL_FACT")

    pub_low = publisher.lower()
    if (
        source_kind in ("authoritative_media", "state_media")
        or any(m in pub_low for m in _STATE_MEDIA_NAMES)
    ):
        return ("B", "[B·权威央媒]", "AUTHORITATIVE_MEDIA_REPORT")

    if source_kind in ("club_official", "official_press_release") or "俱乐部官方" in publisher:
        return ("C", "[C·俱乐部官方]", "ATTRIBUTED_REPORT")

    if (
        source_kind in ("professional_media", "sports_media", "chronicler", "news_article", "interview")
        or bool(publisher)
    ):
        return ("C", "[C·专业媒体]", "ATTRIBUTED_REPORT")

    return ("D", "[D·当事人自述]", "SELF_STATEMENT")


def _has_sqlite_fts5() -> bool:
    global _FTS5_AVAILABLE
    if _FTS5_AVAILABLE is None:
        try:
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE VIRTUAL TABLE _probe USING fts5(body)")
            conn.close()
            _FTS5_AVAILABLE = True
        except sqlite3.Error:
            _FTS5_AVAILABLE = False
    return bool(_FTS5_AVAILABLE)


def _split_paragraphs(text: str) -> List[str]:
    if not text or not text.strip():
        return []
    blocks = [p.strip() for p in re.split(r"\n\s*\n+", text.strip()) if p.strip()]
    if len(blocks) <= 1 and "\n" in text.strip():
        lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
        if len(lines) > 1:
            return lines
    return blocks


def _explicit_public_export_flag(row: Mapping[str, Any]) -> Optional[bool]:
    vals: List[Optional[bool]] = []
    if "public_export_allowed" in row:
        vals.append(row.get("public_export_allowed") if isinstance(row.get("public_export_allowed"), bool) else False)
    for k in ("visibility_policy", "rights"):
        sub = row.get(k)
        if isinstance(sub, Mapping) and "public_export_allowed" in sub:
            vals.append(sub.get("public_export_allowed") if isinstance(sub.get("public_export_allowed"), bool) else False)
    if False in vals:
        return False
    if True in vals:
        return True
    return None


def _doc_visibility(row: Mapping[str, Any]) -> str:
    raw_vis = str(row.get("visibility") or "").strip().lower()
    explicit_allowed = _explicit_public_export_flag(row)
    if explicit_allowed is False:
        return "club_media" if raw_vis == "club_media" else "internal_full"
    if raw_vis == "internal_full":
        return "internal_full"
    if raw_vis == "club_media":
        return "club_media"
    if raw_vis == "public_safe":
        return "public_safe" if explicit_allowed is True else "internal_full"
    if explicit_allowed is True:
        return "public_safe"
    return "internal_full"


def _stat_visibility(row: Mapping[str, Any]) -> str:
    raw_vis = str(row.get("visibility") or "").strip().lower()
    if raw_vis == "internal_full" or row.get("public_rights_revoked") is True:
        return "internal_full"
    if raw_vis == "club_media":
        return "club_media"
    rights = row.get("rights")
    if isinstance(rights, Mapping):
        cls = str(rights.get("classification") or "").strip().upper()
        if cls in ("RESTRICTED", "REVOKED"):
            return "internal_full"
        if rights.get("public_export_allowed") is True or cls == "UNKNOWN_FOR_REDISTRIBUTION":
            return "public_safe"
        return "internal_full"
    return "public_safe" if raw_vis in ("", "public_safe") else "internal_full"


def _standings_visibility(row: Mapping[str, Any]) -> str:
    """Standings ledger visibility: explicit public_export_allowed=False always denies public_safe."""
    rights = row.get("rights")
    if isinstance(rights, Mapping) and rights.get("public_export_allowed") is False:
        return "internal_full"
    return _stat_visibility(row)


def _op_applies(
    op: Mapping[str, Any],
    domain: str,
    record_id: Any,
    targets: Sequence[Any] = (),
) -> bool:
    if str(op.get("domain") or "").strip() != domain:
        return False
    rec_s = str(record_id or "").strip()
    op_rec = str(op.get("record_id") or "").strip()
    if op_rec and rec_s and op_rec == rec_s:
        return True
    op_oid = str(op.get("organization_id") or "").strip()
    if not op_rec and op_oid and op_oid in {str(t or "").strip() for t in targets}:
        return True
    return False


def _extract_input_epistemic(row: Mapping[str, Any], *nested: Mapping[str, Any]) -> str:
    for obj in (row, *nested):
        if not isinstance(obj, Mapping):
            continue
        for k in ("epistemic_status", "verification_status"):
            val = str(obj.get(k) or "").strip().upper()
            if val:
                return val
    return ""


def tier_can_access_doc(doc: Mapping[str, Any], tier: str) -> bool:
    """Pre-scoring tier admissibility check for evidence documents (channel-scoped revocation)."""
    if tier not in TIER_RANK:
        return False
    if doc.get("deleted") is True or doc.get("revoked") is True:
        return False
    rev_channels = {
        str(ch).strip()
        for ch in (doc.get("revoked_channels") or ())
        if str(ch).strip()
    }
    vis = str(doc.get("visibility") or "internal_full").strip().lower()
    allowed_vis = _VISIBLE_TIERS_MAP.get(tier, ("public_safe",))
    if vis not in allowed_vis:
        return False
    explicit_allowed = _explicit_public_export_flag(doc)
    ep = str(doc.get("epistemic_status") or "").strip().upper()
    sk = str(doc.get("source_kind") or "").strip().lower()
    rights_sub = doc.get("rights") if isinstance(doc.get("rights"), Mapping) else {}
    rev_channels.update(str(ch).strip() for ch in (rights_sub.get("revoked_channels") or ()) if str(ch).strip())
    if tier == "public":
        if "mcp_public" in rev_channels or "public_site" in rev_channels:
            return False
        if (
            doc.get("public_rights_revoked") is True
            or doc.get("public_site_revoked") is True
            or rights_sub.get("public_rights_revoked") is True
            or rights_sub.get("public_site_revoked") is True
        ):
            return False
        if explicit_allowed is False:
            return False
        if doc.get("schema") == "cba-kb.evidence-doc.v1" and explicit_allowed is not True:
            return False
        urs = str(doc.get("usage_rights_stage") or "").strip().upper()
        if urs and urs != "PUBLIC_QUOTE_ALLOWED":
            return False
        if doc.get("original_verified") is not True:
            return False
        if ep in _BLOCKED_PUBLIC_EPISTEMIC:
            return False
        if sk in _BLOCKED_PUBLIC_KINDS:
            return False
    elif tier == "club_media":
        if "club_media" in rev_channels:
            return False
        if ep in ("INTERNAL_CLUE", "NEEDS_SOURCE"):
            return False
        urs_cm = str(doc.get("usage_rights_stage") or "").strip().upper()
        if urs_cm and urs_cm != "PUBLIC_QUOTE_ALLOWED":
            return False
        if doc.get("original_verified") is False:
            return False
    return True


def _is_generated_briefing_record(row: Mapping[str, Any], nested: Optional[Mapping[str, Any]] = None) -> bool:
    if bool(row.get("cba_kb_generated_briefing")) is True:
        return True
    if str(row.get("source_kind") or "").strip().lower() == "generated_briefing":
        return True
    if isinstance(nested, Mapping):
        if bool(nested.get("cba_kb_generated_briefing")) is True:
            return True
        if str(nested.get("source_kind") or "").strip().lower() == "generated_briefing":
            return True
    return False


def build_evidence_corpus_records(
    *,
    stories: Sequence[Mapping[str, Any]] = (),
    official_events_rows: Sequence[Mapping[str, Any]] = (),
    evidence_files: Mapping[str, bytes] | None = None,
    club_honors: Mapping[str, Any] | None = None,
    verified_shas: Iterable[str] = (),
    validated_rows: frozenset[str] = frozenset(),
    revocations: Sequence[Mapping[str, Any]] = (),
    deletions: Sequence[Mapping[str, Any]] = (),
    evidence_chunks: Sequence[Mapping[str, Any]] = (),
    chunks_manifest_attested: bool = False,
) -> List[Dict[str, Any]]:
    """Build tier-tagged, paragraph-indexed evidence corpus records for sharded MCP search/read."""
    ev_by_sha: Dict[str, str] = {}
    verified_sha_set: Set[str] = {str(s).strip().lower() for s in (verified_shas or ()) if str(s).strip()}
    files_map: Mapping[str, bytes] = evidence_files if evidence_files is not None else {}
    if files_map:
        for rel_path, blob in files_map.items():
            norm = rel_path.replace("\\", "/")
            if norm.startswith("evidence/") and norm.endswith(".txt"):
                sha = Path(norm).stem.lower()
                try:
                    if hashlib.sha256(blob).hexdigest() == sha:
                        verified_sha_set.add(sha)
                        ev_by_sha[sha] = blob.decode("utf-8", errors="replace")
                except Exception:
                    continue

    def _sha_is_verified(digest: str, row: Optional[Mapping[str, Any]] = None) -> bool:
        d_low = str(digest or "").strip().lower()
        if _HEX64_RE.fullmatch(d_low) and d_low in verified_sha_set:
            return True
        if row is not None and validated_rows and evidence_row_fingerprint(row) in validated_rows:
            return True
        return False

    docs_by_id: Dict[str, Dict[str, Any]] = {}
    seen_shas: Set[str] = set()

    for idx, st in enumerate(stories or ()):
        if not isinstance(st, Mapping):
            continue
        c_src = st.get("canonical_source") if isinstance(st.get("canonical_source"), Mapping) else {}
        if _is_generated_briefing_record(st, c_src):
            for sha_val in (c_src.get("raw_sha256"), st.get("raw_sha256")):
                s_low = str(sha_val or "").strip().lower()
                if s_low:
                    seen_shas.add(s_low)
            for qa in st.get("quote_anchors") or ():
                if isinstance(qa, Mapping) and qa.get("raw_sha256"):
                    seen_shas.add(str(qa.get("raw_sha256")).strip().lower())
            continue
        sid_key = str(st.get("story_id") or "").strip()
        org_targets = [str(x).strip() for x in (st.get("organization_ids") or ()) if str(x).strip()]
        if any(_op_applies(op, "story", sid_key, org_targets) for op in (deletions or ())):
            continue
        src_id = str(c_src.get("source_id") or st.get("story_id") or f"story-{idx}").strip()
        raw_sha = str(c_src.get("raw_sha256") or st.get("raw_sha256") or "").strip().lower()
        src_url = str(c_src.get("url") or "").strip()
        src_kind = str(c_src.get("source_kind") or "").strip()
        publisher = str(c_src.get("publisher") or "").strip()

        revoked_chs = sorted({
            str(ch).strip()
            for op in (revocations or ())
            if _op_applies(op, "story", sid_key, org_targets)
            for ch in (op.get("channels") or ())
            if str(ch).strip()
        })
        mcp_revoked = "mcp_public" in revoked_chs
        raw_st_vis = str(st.get("visibility") or "").strip().lower()
        vis = _doc_visibility(st)
        # Preserve authorized non-public tier visibility when only mcp_public was revoked (F1)
        if mcp_revoked and vis == "internal_full" and raw_st_vis in ("public_safe", "club_media"):
            vis = raw_st_vis

        input_ep = _extract_input_epistemic(st, c_src)
        if input_ep in _BLOCKED_PUBLIC_EPISTEMIC:
            ep_status = input_ep
        elif vis == "internal_full":
            ep_status = "INTERNAL_CLUE"
        elif input_ep:
            ep_status = input_ep
        elif src_kind.lower() in ("official_press_release", "club_official", "league_official"):
            ep_status = "CLUB_OFFICIAL"
        else:
            ep_status = "ATTRIBUTED_STATEMENT"

        # Strict F2 original verification: NEVER promote bare URL/publisher without verified SHA or trusted receipt
        anchor_shas = [
            str(qa.get("raw_sha256") or "").strip().lower()
            for qa in (st.get("quote_anchors") or ())
            if isinstance(qa, Mapping) and qa.get("raw_sha256")
        ]
        if raw_sha:
            orig_verified = _sha_is_verified(raw_sha, st)
        elif anchor_shas:
            orig_verified = any(_sha_is_verified(qsha, st) for qsha in anchor_shas)
        else:
            orig_verified = _sha_is_verified("", st)

        paragraphs: List[str] = []
        if raw_sha and raw_sha in ev_by_sha:
            seen_shas.add(raw_sha)
            paragraphs = _split_paragraphs(ev_by_sha[raw_sha])

        # Supplement with story fields (never leak internal_verbatim_or_note into non-internal docs)
        if not paragraphs:
            cand_paras: List[str] = []
            if st.get("title"):
                cand_paras.append(str(st["title"]).strip())
            if st.get("organization_summary"):
                cand_paras.append(str(st["organization_summary"]).strip())
            for part in st.get("participants") or ():
                if isinstance(part, Mapping):
                    pub_sum = str(part.get("public_perspective_summary") or "").strip()
                    if pub_sum:
                        cand_paras.append(pub_sum)
                    if vis == "internal_full" and part.get("internal_verbatim_or_note"):
                        cand_paras.append(str(part["internal_verbatim_or_note"]).strip())
            for qa in st.get("quote_anchors") or ():
                if isinstance(qa, Mapping) and qa.get("quote_span"):
                    q_sha = str(qa.get("raw_sha256") or "").strip().lower()
                    if q_sha and q_sha in ev_by_sha and not paragraphs:
                        seen_shas.add(q_sha)
                        paragraphs = _split_paragraphs(ev_by_sha[q_sha])
                        break
                    cand_paras.append(str(qa["quote_span"]).strip())
            if not paragraphs:
                paragraphs = [p for p in cand_paras if p]

        pub_allowed = bool(
            vis == "public_safe"
            and not mcp_revoked
            and orig_verified
            and ep_status not in _BLOCKED_PUBLIC_EPISTEMIC
            and src_kind.lower() not in _BLOCKED_PUBLIC_KINDS
        )

        grade, badge, classified_ep = classify_evidence_grade_and_badge(
            {
                "canonical_source": c_src,
                "source_kind": src_kind,
                "publisher": publisher,
                "source_url": src_url,
                "title": str(c_src.get("title") or st.get("title") or src_id).strip(),
            },
            domain="stories",
        )
        if ep_status not in _BLOCKED_PUBLIC_EPISTEMIC and input_ep == "":
            ep_status = classified_ep

        docs_by_id[src_id] = {
            "schema": "cba-kb.evidence-doc.v1",
            "source_id": src_id,
            "story_id": st.get("story_id"),
            "title": str(c_src.get("title") or st.get("title") or src_id).strip(),
            "published_at": str(st.get("published_at") or st.get("occurred_date") or "").strip() or None,
            "occurred_at": str(st.get("occurred_at") or st.get("effective_at") or st.get("occurred_date") or "").strip() or None,
            "ingested_at": str(st.get("ingested_at") or "").strip() or None,
            "source_url": src_url or None,
            "source_kind": src_kind or None,
            "publisher": publisher or None,
            "evidence_grade": grade,
            "source_badge": badge,
            "raw_sha256": raw_sha or None,
            "original_verified": orig_verified,
            "public_export_allowed": pub_allowed,
            "revoked_channels": revoked_chs,
            "visibility": vis,
            "epistemic_status": ep_status,
            "organization_ids": org_targets,
            "person_uids": [
                str(p.get("person_uid")).strip()
                for p in (st.get("participants") or ())
                if isinstance(p, Mapping) and p.get("person_uid")
            ],
            "paragraphs": paragraphs,
        }

    from .official_events import propagate_latest_event_revocations

    _prep_official_events: List[Dict[str, Any]] = []
    for _er in official_events_rows or ():
        if not isinstance(_er, Mapping):
            continue
        _ed = dict(_er)
        _eid0 = str(_ed.get("event_id") or "").strip()
        _orgs0 = [str(x).strip() for x in (_ed.get("organization_ids") or ()) if str(x).strip()]
        if _eid0 and any(_op_applies(op, "official_event", _eid0, _orgs0) for op in (deletions or ())):
            _ed["deleted"] = True
        _xchs = {
            str(ch).strip()
            for op in (revocations or ())
            if _eid0 and _op_applies(op, "official_event", _eid0, _orgs0)
            for ch in (op.get("channels") or ("public_site", "mcp_public"))
            if str(ch).strip()
        }
        if _xchs:
            _ed["revoked_channels"] = sorted({str(c).strip() for c in (_ed.get("revoked_channels") or ()) if str(c).strip()} | _xchs)
        _prep_official_events.append(_ed)

    for ev_row in propagate_latest_event_revocations(_prep_official_events):
        raw_sha = str(ev_row.get("raw_sha256") or "").strip().lower()
        ev_status_up = str(ev_row.get("status") or "ACTIVE").strip().upper()
        if ev_status_up != "ACTIVE" or ev_row.get("deleted") is True:
            if raw_sha:
                seen_shas.add(raw_sha)
            continue
        if _is_generated_briefing_record(ev_row):
            if raw_sha:
                seen_shas.add(raw_sha)
            continue
        eid = str(ev_row.get("event_id") or "").strip()
        rev = str(ev_row.get("revision_id") or "1").strip()
        if not eid:
            continue
        org_targets = [str(x).strip() for x in (ev_row.get("organization_ids") or ()) if str(x).strip()]
        if any(_op_applies(op, "official_event", eid, org_targets) for op in (deletions or ())):
            if raw_sha:
                seen_shas.add(raw_sha)
            continue
        ev_rights_obj = ev_row.get("rights") if isinstance(ev_row.get("rights"), Mapping) else {}
        row_pub_rev = bool(ev_row.get("public_rights_revoked") is True or ev_rights_obj.get("public_rights_revoked") is True)
        row_site_rev = bool(ev_row.get("public_site_revoked") is True or ev_rights_obj.get("public_site_revoked") is True)
        ev_pre_rev_chs = {
            str(c).strip()
            for c in (*(ev_row.get("revoked_channels") or ()), *(ev_rights_obj.get("revoked_channels") or ()))
            if str(c).strip()
        }
        if row_site_rev:
            ev_pre_rev_chs.add("public_site")
        if row_pub_rev:
            ev_pre_rev_chs.update(("public_site", "mcp_public"))
        ext_rev_chs = {
            str(ch).strip()
            for op in (revocations or ())
            if _op_applies(op, "official_event", eid, org_targets)
            for ch in (op.get("channels") or ("public_site", "mcp_public"))
            if str(ch).strip()
        }
        all_revoked_chs = sorted(ev_pre_rev_chs | ext_rev_chs)
        has_pub_rev = bool(row_pub_rev or row_site_rev or "mcp_public" in all_revoked_chs or "public_site" in all_revoked_chs)
        src_id = f"event:{eid}:{rev}"
        src_url = str(ev_row.get("source_url") or "").strip()
        parsed_u = urlsplit(src_url) if src_url else None
        valid_https_url = bool(parsed_u and parsed_u.scheme == "https" and parsed_u.hostname)
        orig_verified = bool(
            valid_https_url
            and (
                _sha_is_verified(raw_sha, ev_row)
                or (files_map and evidence_verified(files_map, ev_row, "raw_sha256", validated_rows))
            )
        )
        raw_ev_vis = str(ev_row.get("visibility") or "").strip().lower()
        ev_urs = str(ev_row.get("usage_rights_stage") or ev_rights_obj.get("usage_rights_stage") or "").strip().upper()
        vis = _doc_visibility(ev_row)
        if has_pub_rev and vis == "internal_full" and raw_ev_vis in ("public_safe", "club_media"):
            vis = "club_media"
        input_ep = _extract_input_epistemic(ev_row)
        if input_ep in _BLOCKED_PUBLIC_EPISTEMIC:
            ep_status = input_ep
        else:
            ep_status = input_ep or ("FACT" if raw_ev_vis in ("public_safe", "club_media") else "INTERNAL_CLUE")

        paras: List[str] = []
        if raw_sha and raw_sha in ev_by_sha:
            seen_shas.add(raw_sha)
            paras = _split_paragraphs(ev_by_sha[raw_sha])
        if not paras:
            paras = [str(x).strip() for x in (ev_row.get("title"), ev_row.get("summary"), ev_row.get("details")) if x and str(x).strip()]

        explicit_rights_true = (
            ev_rights_obj.get("public_export_allowed") is True
            or (not ev_rights_obj and ev_row.get("public_export_allowed") is True)
        )
        pub_allowed = bool(
            ev_status_up == "ACTIVE"
            and vis == "public_safe"
            and raw_ev_vis == "public_safe"
            and not has_pub_rev
            and ev_row.get("public_export_allowed") is not False
            and explicit_rights_true
            and (not ev_urs or ev_urs == "PUBLIC_QUOTE_ALLOWED")
            and orig_verified
            and ep_status not in _BLOCKED_PUBLIC_EPISTEMIC
        )
        if not pub_allowed and vis == "public_safe":
            vis = "club_media" if (has_pub_rev and raw_ev_vis in ("public_safe", "club_media")) else "internal_full"
        docs_by_id[src_id] = {
            "schema": "cba-kb.evidence-doc.v1",
            "source_id": src_id,
            "event_id": eid,
            "revision_id": rev,
            "known_time": ev_row.get("known_time"),
            "previous_raw_sha256": str(ev_row.get("previous_raw_sha256") or "").strip().lower() or None,
            "supersedes_event_id": str(ev_row.get("supersedes_event_id") or "").strip() or None,
            "full_text_evidence_id": str(ev_row.get("full_text_evidence_id") or f"official_events:{eid}"),
            "title": str(ev_row.get("title") or ev_row.get("summary") or src_id).strip(),
            "published_at": str(ev_row.get("occurred_date") or "").strip() or None,
            "occurred_at": str(ev_row.get("occurred_at") or ev_row.get("effective_at") or ev_row.get("occurred_date") or "").strip() or None,
            "source_url": src_url or None,
            "source_kind": "official_event",
            "raw_sha256": raw_sha or None,
            "original_verified": orig_verified,
            "public_export_allowed": pub_allowed,
            "revoked_channels": all_revoked_chs,
            **({"public_rights_revoked": True} if (row_pub_rev or "mcp_public" in all_revoked_chs) else {}),
            **({"public_site_revoked": True} if (row_site_rev or "public_site" in all_revoked_chs) else {}),
            **({"usage_rights_stage": ev_urs} if ev_urs else {}),
            "visibility": vis,
            "epistemic_status": ep_status,
            "organization_ids": org_targets,
            "person_uids": [str(x).strip() for x in (ev_row.get("person_uids") or ()) if str(x).strip()],
            "paragraphs": paras,
        }

    # Honors summaries (public_safe ONLY when HTTPS source_url and verified SHA/no failed SHA)
    if isinstance(club_honors, Mapping):
        clubs_map = club_honors.get("clubs") if isinstance(club_honors.get("clubs"), Mapping) else {}
        for oid, centry in clubs_map.items():
            if not isinstance(centry, Mapping):
                continue
            for idx_h, item in enumerate(
                [*(centry.get("championships") or ()), *(centry.get("major_individual_awards") or ())], 1
            ):
                if not isinstance(item, Mapping):
                    continue
                s_url = str(item.get("source_url") or "").strip()
                r_sha = str(item.get("raw_sha256") or "").strip().lower()
                if not s_url and not r_sha:
                    continue
                src_id = f"honor:{oid}:{idx_h}"
                if src_id in docs_by_id:
                    continue
                parsed_h = urlsplit(s_url) if s_url else None
                valid_h_url = bool(parsed_h and parsed_h.scheme == "https" and parsed_h.hostname)
                orig_verified = bool(
                    valid_h_url
                    and _sha_is_verified(r_sha, item)
                )
                txt = " ".join(
                    str(item.get(k) or "").strip()
                    for k in ("season", "season_team_name", "award_name", "player_name", "team_name", "finals_mvp")
                    if item.get(k)
                )
                if txt:
                    vis = "public_safe" if (valid_h_url and orig_verified) else "internal_full"
                    docs_by_id[src_id] = {
                        "schema": "cba-kb.evidence-doc.v1",
                        "source_id": src_id,
                        "title": f"{oid} 荣誉记录",
                        "published_at": None,
                        "source_url": s_url or None,
                        "source_kind": "official_record",
                        "raw_sha256": r_sha or None,
                        "original_verified": orig_verified,
                        "public_export_allowed": bool(vis == "public_safe"),
                        "visibility": vis,
                        "epistemic_status": "FACT" if vis == "public_safe" else "INTERNAL_CLUE",
                        "organization_ids": [str(oid)],
                        "person_uids": [],
                        "paragraphs": [txt],
                    }

    # First-class evidence_chunks.jsonl indexing (with dual-coord source_page + paragraph_index)
    _PUBLIC_CHUNK_AUTHORITY_WHITELIST = frozenset({"OFFICIAL_CBA", "STATE_MEDIA", "CLUB_OFFICIAL", "MEDIA_CHRONICLER"})
    for c_idx, chunk in enumerate(evidence_chunks or ()):
        if not isinstance(chunk, Mapping):
            continue
        cid = str(chunk.get("chunk_id") or f"CHK-{c_idx}").strip()
        txt = str(chunk.get("text") or "").strip()
        if not txt:
            continue
        c_doc_uid = str(chunk.get("doc_uid") or "").strip()
        c_orgs = [str(o).strip() for o in (chunk.get("organization_ids") or ()) if str(o).strip()]
        c_vis_raw = str(chunk.get("visibility") or "internal_full").strip().lower()
        c_urs = str(chunk.get("usage_rights_stage") or "INTERNAL_MODEL_ALLOWED").strip().upper()
        c_auth_tier = str(chunk.get("authority_tier") or "").strip().upper()
        c_sha = str(chunk.get("raw_sha256") or "").strip().lower()
        c_tsha = str(chunk.get("text_sha256") or "").strip().lower()
        if c_sha:
            seen_shas.add(c_sha)

        def _chunk_op_matches(op: Mapping[str, Any]) -> bool:
            if not isinstance(op, Mapping):
                return False
            op_doc = str(op.get("doc_uid") or "").strip()
            if op_doc and c_doc_uid and op_doc == c_doc_uid:
                return True
            op_sha = str(op.get("raw_sha256") or "").strip().lower()
            if op_sha and c_sha and op_sha == c_sha:
                return True
            op_cid = str(op.get("chunk_id") or "").strip()
            if op_cid and op_cid == cid:
                return True
            return (
                _op_applies(op, "evidence_chunk", cid, c_orgs)
                or _op_applies(op, "evidence", cid, c_orgs)
                or (
                    bool(c_doc_uid)
                    and (
                        _op_applies(op, "story", c_doc_uid, c_orgs)
                        or _op_applies(op, "evidence", c_doc_uid, c_orgs)
                    )
                )
            )

        if any(_chunk_op_matches(op) for op in (deletions or ())):
            continue
        c_revoked = any(_chunk_op_matches(op) for op in (revocations or ()))

        chunk_puids = [str(u).strip() for u in (chunk.get("person_uids") or ()) if str(u).strip()]
        chunk_title = str(chunk.get("title") or "").strip()
        is_combine_chunk = any(
            "physical_combine_metrics" in str(chunk.get(_dk) or "").lower()
            for _dk in ("domain", "source_domain", "sensitivity_domain", "origin_source_key", "chunk_kind", "source_kind")
        ) or any(
            "physical_combine_metrics" in str(d).lower()
            for d in (chunk.get("applicable_domains") or ())
        )
        has_grass_or_minor = (
            is_combine_chunk
            or any(u.upper().startswith("PERS-GRASS-") for u in chunk_puids)
            or bool(re.search(r"(?<![A-Za-z0-9_-])PERS-GRASS-[A-Za-z0-9_-]+(?![A-Za-z0-9_-])", f"{chunk_title}\n{txt}", re.IGNORECASE))
        )
        orig_ok = _sha_is_verified(c_sha, chunk) if c_sha else False
        row_manifest_attested = (
            bool(chunk.get("_manifest_attested"))
            if "_manifest_attested" in chunk
            else bool(chunks_manifest_attested)
        )
        if not orig_ok and row_manifest_attested:
            text_digest_ok = (
                bool(_HEX64_RE.fullmatch(c_tsha))
                and hashlib.sha256(txt.encode("utf-8")).hexdigest() == c_tsha
            )
            if (
                bool(_HEX64_RE.fullmatch(c_sha))
                and text_digest_ok
                and c_auth_tier in _PUBLIC_CHUNK_AUTHORITY_WHITELIST
                and c_vis_raw == "public_safe"
                and c_urs == "PUBLIC_QUOTE_ALLOWED"
                and not has_grass_or_minor
                and not c_revoked
            ):
                orig_ok = True
        raw_c_ep = str(chunk.get("epistemic_status") or "").strip().upper()
        ep_blocked = raw_c_ep in _BLOCKED_PUBLIC_EPISTEMIC
        c_rights = chunk.get("rights") if isinstance(chunk.get("rights"), Mapping) else {}
        c_sens = str(chunk.get("sensitivity_domain") or "").strip().lower()
        explicit_export_denied = (
            chunk.get("public_export_allowed") is False
            or c_rights.get("public_export_allowed") is False
            or (bool(c_sens) and c_sens != "public")
        )
        is_pub = bool(
            c_vis_raw == "public_safe"
            and c_urs == "PUBLIC_QUOTE_ALLOWED"
            and orig_ok
            and not has_grass_or_minor
            and not c_revoked
            and not ep_blocked
            and not explicit_export_denied
            and (not c_auth_tier or c_auth_tier in _PUBLIC_CHUNK_AUTHORITY_WHITELIST)
        )
        c_vis = (
            "internal_full"
            if (has_grass_or_minor or c_revoked or ep_blocked or explicit_export_denied)
            else ("public_safe" if is_pub else ("club_media" if c_vis_raw == "club_media" else "internal_full"))
        )
        s_page_raw = chunk.get("source_page")
        s_page = int(s_page_raw) if isinstance(s_page_raw, int) and not isinstance(s_page_raw, bool) else None
        p_idx_raw = chunk.get("paragraph_index")
        p_idx = int(p_idx_raw) if isinstance(p_idx_raw, int) and not isinstance(p_idx_raw, bool) else 0
        c_ckind = str(chunk.get("content_kind") or "").strip() or None
        c_ekind = str(chunk.get("envelope_kind") or "").strip() or None
        is_consensus = (
            (c_ckind or "").upper() == "PREGAME_CONSENSUS_SNAPSHOT"
            or (c_ekind or "").upper() == "PREGAME_CONSENSUS_SNAPSHOT"
        )
        if ep_blocked:
            c_ep = raw_c_ep
        elif is_consensus:
            c_ep = "REFERENCE_BENCHMARK"
        else:
            _default_pub_ep = (
                "AUTHORITATIVE_MEDIA_REPORT"
                if c_auth_tier == "STATE_MEDIA"
                else ("ATTRIBUTED_REPORT" if c_auth_tier in ("CLUB_OFFICIAL", "MEDIA_CHRONICLER") else "OFFICIAL_FACT")
            )
            c_ep = str(chunk.get("epistemic_status") or (_default_pub_ep if is_pub else "INTERNAL_RECORD"))
        src_id = f"chunk:{cid}"
        chunk_doc_payload = {
            "schema": "cba-kb.evidence-doc.v1",
            "source_id": src_id,
            "chunk_id": cid,
            "doc_uid": chunk.get("doc_uid"),
            "revision_family_id": chunk.get("revision_family_id"),
            "title": str(chunk.get("title") or cid).strip(),
            "published_at": chunk.get("published_at"),
            "source_url": chunk.get("source_url"),
            "source_kind": "evidence_chunk",
            "content_kind": c_ckind,
            "envelope_kind": c_ekind,
            "authority_tier": chunk.get("authority_tier"),
            "usage_rights_stage": c_urs,
            "origin_source_key": chunk.get("origin_source_key"),
            "applicable_domains": [str(d).strip() for d in (chunk.get("applicable_domains") or ()) if str(d).strip()],
            "effective_from": chunk.get("effective_from"),
            "effective_to": chunk.get("effective_to"),
            "raw_sha256": c_sha or None,
            "original_verified": orig_ok,
            "public_export_allowed": is_pub,
            "visibility": c_vis,
            "raw_visibility": c_vis_raw,
            "explicit_export_denied": explicit_export_denied,
            "epistemic_status": c_ep,
            "organization_ids": [str(o).strip() for o in (chunk.get("organization_ids") or ()) if str(o).strip()],
            "person_uids": [str(u).strip() for u in (chunk.get("person_uids") or ()) if str(u).strip()],
            "paragraphs": [txt],
            "source_pages": [s_page],
            "paragraph_indices": [p_idx],
        }
        ch_grade, ch_badge, ch_ep_cls = classify_evidence_grade_and_badge(chunk_doc_payload, domain="evidence_chunks")
        chunk_doc_payload["evidence_grade"] = ch_grade
        chunk_doc_payload["source_badge"] = ch_badge
        if not ep_blocked and c_vis != "internal_full":
            chunk_doc_payload["epistemic_status"] = ch_ep_cls
        docs_by_id[src_id] = chunk_doc_payload

    # Remaining unlinked raw evidence files -> internal_full only (never leaked to public)
    for sha, text in sorted(ev_by_sha.items()):
        if sha in seen_shas:
            continue
        try:
            parsed_ev = json.loads(text)
            if isinstance(parsed_ev, Mapping) and _is_generated_briefing_record(parsed_ev):
                continue
        except ValueError:
            pass
        paras = _split_paragraphs(text)
        if paras:
            src_id = f"evidence:{sha[:16]}"
            docs_by_id[src_id] = {
                "schema": "cba-kb.evidence-doc.v1",
                "source_id": src_id,
                "title": f"归档原件 {sha[:12]}",
                "published_at": None,
                "source_url": None,
                "source_kind": "archived_raw",
                "raw_sha256": sha,
                "original_verified": True,
                "public_export_allowed": False,
                "visibility": "internal_full",
                "epistemic_status": "INTERNAL_CLUE",
                "organization_ids": [],
                "person_uids": [],
                "paragraphs": paras,
            }

    return [docs_by_id[k] for k in sorted(docs_by_id)]


def _build_domain_vocab(
    club_registry: Optional[ClubRegistry] = None,
    persons: Sequence[Mapping[str, Any]] = (),
    pinyin_lookup: Mapping[str, Any] | None = None,
) -> Tuple[List[str], Dict[str, Set[str]]]:
    """Collect Chinese basketball entity terms and synonym groups from ClubRegistry & persons."""
    entities: Set[str] = set()
    synonym_groups: Dict[str, Set[str]] = {}

    for spec in _CLUB_SPECS:
        group: Set[str] = {
            spec.canonical_name,
            spec.short_name,
            *spec.legal_names,
            *spec.short_names,
            *spec.mascots,
            *spec.predecessors,
            *(sp_n for sp_n, _, _ in spec.sponsors),
        }
        group = {g.strip() for g in group if g and g.strip()}
        entities.update(group)
        for term in group:
            synonym_groups.setdefault(term.casefold(), set()).update(group)

    for p in persons or ():
        if not isinstance(p, Mapping):
            continue
        p_terms: Set[str] = set()
        for k in ("canonical_name", "english_name", "name"):
            v = str(p.get(k) or "").strip()
            if v:
                p_terms.add(v)
        for al in p.get("aliases") or ():
            s = str(al or "").strip()
            if s:
                p_terms.add(s)
        entities.update(p_terms)
        if len(p_terms) > 1:
            for pt in p_terms:
                synonym_groups.setdefault(pt.casefold(), set()).update(p_terms)

    if isinstance(pinyin_lookup, Mapping):
        for section in ("clubs", "persons"):
            sec_map = pinyin_lookup.get(section)
            if not isinstance(sec_map, Mapping):
                continue
            for term, info in sec_map.items():
                t_clean = str(term or "").strip()
                if not t_clean:
                    continue
                entities.add(t_clean)
                t_cf = t_clean.casefold()
                if isinstance(info, Mapping):
                    # Legacy club organization_id shortcut if provided
                    if info.get("organization_id"):
                        oid = str(info["organization_id"]).strip()
                        cand = club_registry.get_candidate(oid)
                        if cand is not None:
                            grp = synonym_groups.get(cand.canonical_name.casefold(), set())
                            synonym_groups.setdefault(t_cf, set()).update(grp)

                    # Production pinyin_lookup.json contract: full_pinyin, initials, syllables
                    py_tokens: Set[str] = set()
                    fp_raw = str(info.get("full_pinyin") or "").strip().casefold()
                    if fp_raw:
                        fp_spaced = " ".join(fp_raw.split())
                        fp_compact = re.sub(r"[^a-z0-9]+", "", fp_raw)
                        if len(fp_spaced) >= 2:
                            py_tokens.add(fp_spaced)
                        if len(fp_compact) >= 2:
                            py_tokens.add(fp_compact)
                    ini_raw = re.sub(r"[^a-z0-9]+", "", str(info.get("initials") or "").strip().casefold())
                    if len(ini_raw) >= 2:
                        py_tokens.add(ini_raw)
                    syll_raw = info.get("syllables")
                    if isinstance(syll_raw, Sequence) and not isinstance(syll_raw, (str, bytes)):
                        syll_list = [re.sub(r"[^a-z0-9]+", "", str(s or "").casefold()) for s in syll_raw]
                        syll_list = [s for s in syll_list if s]
                        if syll_list:
                            syll_spaced = " ".join(syll_list)
                            syll_compact = "".join(syll_list)
                            if len(syll_spaced) >= 2:
                                py_tokens.add(syll_spaced)
                            if len(syll_compact) >= 2:
                                py_tokens.add(syll_compact)
                    elif isinstance(syll_raw, str) and syll_raw.strip():
                        s_spaced = " ".join(syll_raw.casefold().split())
                        s_compact = re.sub(r"[^a-z0-9]+", "", syll_raw.casefold())
                        if len(s_spaced) >= 2:
                            py_tokens.add(s_spaced)
                        if len(s_compact) >= 2:
                            py_tokens.add(s_compact)

                    if py_tokens:
                        entities.update(py_tokens)
                        # Bidirectional mapping preserving homophones across all persons/clubs sharing pinyin
                        synonym_groups.setdefault(t_cf, set()).add(t_clean)
                        synonym_groups[t_cf].update(py_tokens)
                        for pt in py_tokens:
                            grp_pt = synonym_groups.setdefault(pt, set())
                            grp_pt.add(t_clean)
                            grp_pt.update(py_tokens)
                            # Propagate club synonyms onto club pinyin entries too
                            if t_cf in synonym_groups:
                                grp_pt.update(synonym_groups[t_cf])

    sorted_entities = sorted(entities, key=len, reverse=True)
    return sorted_entities, synonym_groups


def tokenize_zh_basketball(
    text: str,
    *,
    domain_entities: Sequence[str] = (),
) -> List[str]:
    """Tokenize Chinese basketball text: preserves domain entities, CJK unigrams/bigrams, and ASCII tokens."""
    if not text:
        return []
    tokens: List[str] = []
    lower = text.casefold()

    for ent in domain_entities:
        el = ent.casefold()
        if el in lower:
            tokens.append(el)

    for m in _ASCII_TOK_RE.finditer(lower):
        tokens.append(m.group(0))

    for m in _CJK_SEQ_RE.finditer(lower):
        seq = m.group(0)
        if len(seq) == 1:
            tokens.append(seq)
        else:
            for i in range(len(seq)):
                tokens.append(seq[i])
                if i + 1 < len(seq):
                    tokens.append(seq[i : i + 2])
                if i + 2 < len(seq):
                    tokens.append(seq[i : i + 3])
    return tokens


def _extract_required_part_tokens(
    part: str,
    *,
    domain_entities: Sequence[str],
) -> List[str]:
    """Extract conjunctive search tokens (entities, ASCII terms, CJK bigrams; 1-char only for lone CJK)."""
    lower = part.casefold().strip()
    if not lower:
        return []
    for ent in domain_entities:
        if ent.casefold() == lower:
            return [lower]
    req: List[str] = []
    seen: Set[str] = set()
    for m in _ASCII_TOK_RE.finditer(lower):
        t = m.group(0)
        if t not in seen:
            seen.add(t)
            req.append(t)
    for m in _CJK_SEQ_RE.finditer(lower):
        seq = m.group(0)
        if len(seq) == 1:
            if seq not in seen:
                seen.add(seq)
                req.append(seq)
        else:
            for i in range(len(seq) - 1):
                bg = seq[i : i + 2]
                if bg not in seen:
                    seen.add(bg)
                    req.append(bg)
    return req or [lower]


def expand_query_terms(
    query: str,
    *,
    club_registry: ClubRegistry,
    domain_entities: Sequence[str],
    synonym_groups: Mapping[str, Set[str]],
) -> List[List[str]]:
    """Expand a user query into CNF clauses (AND across clauses, OR within synonym groups)."""
    raw_parts = [p.strip() for p in re.split(r"[\s,，、;；]+", query.strip()) if p.strip()]
    if not raw_parts:
        return []

    # Merge contiguous ASCII pinyin runs (e.g., "ding jia rui" -> "dingjiarui") when matching synonym_groups
    parts: List[str] = []
    idx_p = 0
    while idx_p < len(raw_parts):
        merged_found = False
        if raw_parts[idx_p].isascii():
            max_span = min(len(raw_parts), idx_p + 6)
            for end_p in range(max_span, idx_p + 1, -1):
                seg = raw_parts[idx_p:end_p]
                if not all(x.isascii() for x in seg):
                    continue
                spaced = " ".join(x.casefold() for x in seg)
                compact = re.sub(r"[^a-z0-9]+", "", spaced)
                if spaced in synonym_groups or compact in synonym_groups:
                    parts.append(compact if compact in synonym_groups else spaced)
                    idx_p = end_p
                    merged_found = True
                    break
        if not merged_found:
            parts.append(raw_parts[idx_p])
            idx_p += 1

    term_groups: List[List[str]] = []
    for part in parts:
        plower = part.casefold()
        syn_variants: Set[str] = set()
        res = club_registry.resolve_search(part)
        if res.organization_id:
            cand = club_registry.get_candidate(res.organization_id)
            if cand is not None:
                syn_variants.add(cand.canonical_name)
                syn_variants.update(synonym_groups.get(cand.canonical_name.casefold(), ()))
        for cand_c in res.candidates:
            syn_variants.add(cand_c.canonical_name)
            syn_variants.update(synonym_groups.get(cand_c.canonical_name.casefold(), ()))
        if plower in synonym_groups:
            syn_variants.update(synonym_groups[plower])

        if syn_variants:
            syn_variants.add(part)
            expanded_tokens: List[str] = []
            seen_tok: Set[str] = set()
            for v in sorted(syn_variants):
                vl = v.casefold().strip()
                if vl and vl not in seen_tok:
                    seen_tok.add(vl)
                    expanded_tokens.append(vl)
            if expanded_tokens:
                term_groups.append(expanded_tokens)
            continue

        # Handle entity prefix/substring inside an unspaced CJK/mixed query part
        matched_ent = ""
        for ent in domain_entities:
            if len(ent) >= 2 and ent.casefold() in plower and ent.casefold() in synonym_groups:
                matched_ent = ent
                break
        if matched_ent:
            ent_syns = sorted(
                {matched_ent.casefold(), *(v.casefold() for v in synonym_groups.get(matched_ent.casefold(), ()) if v)}
            )
            if ent_syns:
                term_groups.append(ent_syns)
            remainder = re.sub(re.escape(matched_ent.casefold()), " ", plower).strip()
            for rem_part in remainder.split():
                for tok in _extract_required_part_tokens(rem_part, domain_entities=domain_entities):
                    term_groups.append([tok])
            continue

        for tok in _extract_required_part_tokens(part, domain_entities=domain_entities):
            term_groups.append([tok])
    return term_groups


def search_evidence_corpus(
    docs: Sequence[Mapping[str, Any]],
    query: str,
    *,
    tier: str,
    club_registry: Optional[ClubRegistry] = None,
    persons: Sequence[Mapping[str, Any]] = (),
    pinyin_lookup: Mapping[str, Any] | None = None,
    limit: int = 10,
    cursor: Optional[str] = None,
    applicable_domain: Optional[str] = None,
    active_on_date: Optional[str] = None,
    authority_tier: Optional[str] = None,
    club: Optional[str] = None,
) -> Dict[str, Any]:
    """Search evidence corpus with Pre-Scoring Tier Gate and stdlib FTS5/BM25 ranking."""
    if club_registry is None:
        club_registry = ClubRegistry.builtin()
    q_clean = str(query or "").strip()
    if not q_clean:
        raise ValueError("SEARCH_QUERY_REQUIRED")

    limit_int = max(1, min(50, int(limit or 10)))
    offset = 0
    if cursor:
        try:
            offset = max(0, int(str(cursor).strip()))
        except ValueError:
            raise ValueError("INVALID_SEARCH_CURSOR") from None

    # P0 PRE-SCORING TIER GATE: physically drop all inadmissible documents BEFORE indexing/scoring
    visible_docs = [d for d in docs if isinstance(d, Mapping) and tier_can_access_doc(d, tier)]
    dom_f = str(applicable_domain or "").strip().upper()
    date_f = str(active_on_date or "").strip()
    tier_f = str(authority_tier or "").strip().upper()
    club_f_oid = ""
    if club:
        res_c = club_registry.resolve_strict(str(club).strip())
        club_f_oid = str(res_c.organization_id or str(club).strip()).strip()
    if dom_f or date_f or tier_f or club_f_oid:
        filtered_docs: List[Mapping[str, Any]] = []
        for d in visible_docs:
            if dom_f:
                d_doms = [str(x).strip().upper() for x in (d.get("applicable_domains") or ()) if str(x).strip()]
                if dom_f not in d_doms:
                    continue
            if date_f:
                eff_from = str(d.get("effective_from") or "").strip()
                eff_to = str(d.get("effective_to") or "").strip()
                if eff_from and date_f < eff_from:
                    continue
                if eff_to and date_f > eff_to:
                    continue
            if tier_f and str(d.get("authority_tier") or "").strip().upper() != tier_f:
                continue
            if club_f_oid:
                d_orgs = [str(x).strip() for x in (d.get("organization_ids") or ()) if str(x).strip()]
                if club_f_oid not in d_orgs:
                    continue
            filtered_docs.append(d)
        visible_docs = filtered_docs
    if not visible_docs:
        return {
            "query": q_clean,
            "matches": [],
            "results": [],
            "total_matches": 0,
            "next_cursor": None,
            "truncated": False,
        }

    domain_entities, synonym_groups = _build_domain_vocab(club_registry, persons=persons, pinyin_lookup=pinyin_lookup)
    term_groups = expand_query_terms(
        q_clean,
        club_registry=club_registry,
        domain_entities=domain_entities,
        synonym_groups=synonym_groups,
    )
    if not term_groups:
        return {
            "query": q_clean,
            "matches": [],
            "results": [],
            "total_matches": 0,
            "next_cursor": None,
            "truncated": False,
        }

    # Build paragraph-level corpus from tier-visible docs ONLY
    para_records: List[Dict[str, Any]] = []
    for doc in visible_docs:
        paras = [str(p) for p in (doc.get("paragraphs") or ()) if str(p).strip()]
        if not paras:
            title_fb = str(doc.get("title") or "").strip()
            if title_fb:
                paras = [title_fb]
        sp_list = list(doc.get("source_pages") or ())
        pi_list = list(doc.get("paragraph_indices") or ())
        for p_idx, p_txt in enumerate(paras):
            combined_txt = f"{doc.get('title') or ''} {p_txt}" if p_idx == 0 else p_txt
            toks = tokenize_zh_basketball(combined_txt, domain_entities=domain_entities)
            real_p_idx = pi_list[p_idx] if p_idx < len(pi_list) and isinstance(pi_list[p_idx], int) else p_idx
            real_s_page = sp_list[p_idx] if p_idx < len(sp_list) else doc.get("source_page")
            para_records.append(
                {
                    "doc": doc,
                    "paragraph_index": real_p_idx,
                    "source_page": real_s_page,
                    "text": p_txt,
                    "tokens": toks,
                    "tok_str": " ".join(toks),
                }
            )

    scored_by_source: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    if _has_sqlite_fts5():
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE ev_fts USING fts5(para_id UNINDEXED, body)")
            conn.executemany(
                "INSERT INTO ev_fts(para_id, body) VALUES (?, ?)",
                [(str(i), rec["tok_str"]) for i, rec in enumerate(para_records)],
            )
            # Build FTS5 MATCH expression: AND across query parts, OR across synonyms within each part
            fts_clauses: List[str] = []
            for grp in term_groups:
                safe_terms = [
                    '"' + t.replace('"', "") + '"'
                    for t in grp[:24]
                    if t.replace('"', "").strip()
                ]
                if safe_terms:
                    fts_clauses.append("(" + " OR ".join(safe_terms) + ")")
            if fts_clauses:
                match_expr = " AND ".join(fts_clauses)
                rows = conn.execute(
                    "SELECT para_id, bm25(ev_fts) AS rank_score FROM ev_fts WHERE ev_fts MATCH ? ORDER BY rank_score ASC",
                    (match_expr,),
                ).fetchall()
                for pid_s, rank_score in rows:
                    rec = para_records[int(pid_s)]
                    score = -float(rank_score)
                    sid = str(rec["doc"]["source_id"])
                    prev = scored_by_source.get(sid)
                    if prev is None or score > prev[0]:
                        scored_by_source[sid] = (score, rec)
        finally:
            conn.close()
    else:
        # Deterministic Python BM25 fallback
        n_docs = len(para_records)
        df: Counter[str] = Counter()
        tf_list: List[Counter[str]] = []
        avgdl = sum(len(r["tokens"]) for r in para_records) / max(1, n_docs)
        for rec in para_records:
            c = Counter(rec["tokens"])
            tf_list.append(c)
            for tok in c:
                df[tok] += 1
        k1, b = 1.5, 0.75
        for idx_r, rec in enumerate(para_records):
            c = tf_list[idx_r]
            dl = max(1, len(rec["tokens"]))
            matched_all = True
            total_s = 0.0
            for grp in term_groups:
                grp_s = 0.0
                for tok in grp:
                    f = c.get(tok, 0)
                    if f > 0:
                        idf = math.log(1.0 + (n_docs - df[tok] + 0.5) / (df[tok] + 0.5))
                        grp_s = max(grp_s, idf * (f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * dl / avgdl)))
                if grp_s <= 0.0:
                    matched_all = False
                    break
                total_s += grp_s
            if matched_all:
                sid = str(rec["doc"]["source_id"])
                prev = scored_by_source.get(sid)
                if prev is None or total_s > prev[0]:
                    scored_by_source[sid] = (total_s, rec)

    from .mcp_domains.comparisons_and_slots import (
        apply_consensus_guardrail,
        fold_envelopes_by_origin_source_key,
    )

    ranked_all = sorted(
        scored_by_source.values(),
        key=lambda item: (-item[0], str(item[1]["doc"]["source_id"])),
    )

    all_matches: List[Dict[str, Any]] = []
    for score, rec in ranked_all:
        doc = rec["doc"]
        p_txt = rec["text"]
        snippet = p_txt if len(p_txt) <= 220 else (p_txt[:217] + "...")
        d_grade = doc.get("evidence_grade")
        d_badge = doc.get("source_badge")
        d_ep = doc.get("epistemic_status")
        if not (d_grade and d_badge):
            c_grade, c_badge, c_ep = classify_evidence_grade_and_badge(doc)
            d_grade = d_grade or c_grade
            d_badge = d_badge or c_badge
            d_ep = d_ep or c_ep
        match_item: Dict[str, Any] = {
            "source_id": doc["source_id"],
            "title": doc.get("title"),
            "published_at": doc.get("published_at"),
            "epistemic_status": d_ep or "ATTRIBUTED_STATEMENT",
            "evidence_grade": d_grade,
            "source_badge": d_badge,
            "authority_tier": doc.get("authority_tier"),
            "usage_rights_stage": doc.get("usage_rights_stage"),
            "origin_source_key": doc.get("origin_source_key"),
            "applicable_domains": doc.get("applicable_domains"),
            "effective_from": doc.get("effective_from"),
            "effective_to": doc.get("effective_to"),
            "snippet": snippet,
            "source_page": rec.get("source_page"),
            "paragraph_index": rec["paragraph_index"],
            "page_number": rec.get("source_page"),
            "source_url": doc.get("source_url"),
            "score": round(float(score), 4),
        }
        for ck in ("content_kind", "envelope_kind", "source_kind"):
            if doc.get(ck):
                match_item[ck] = doc.get(ck)
        if any(str(doc.get(ck) or "").strip().upper() == "PREGAME_CONSENSUS_SNAPSHOT" for ck in ("content_kind", "envelope_kind", "source_kind")) or str(doc.get("usage_rights_stage") or "").strip().upper() == "INTERNAL_MODEL_ALLOWED":
            guarded = apply_consensus_guardrail(match_item, tier=tier)
            if guarded is None:
                continue
            match_item = guarded
        all_matches.append(match_item)

    folded_all = fold_envelopes_by_origin_source_key(all_matches)
    total_matches = len(folded_all)
    page_matches = folded_all[offset : offset + limit_int]
    next_cursor = str(offset + limit_int) if (offset + limit_int) < total_matches else None
    return {
        "query": q_clean,
        "matches": page_matches,
        "results": page_matches,
        "total_matches": total_matches,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
    }


def read_evidence_paragraphs(
    docs: Sequence[Mapping[str, Any]],
    *,
    source_id: str,
    tier: str,
    paragraph_index: Optional[int] = None,
    source_page: Optional[int] = None,
    page_number: Optional[int] = None,
    context_window: int = 1,
    cutoff: Any = None,
) -> Dict[str, Any]:
    """Read target paragraph/page plus surrounding context window from an evidence document."""
    from datetime import datetime, timezone
    from .known_time import known_instant

    sid = str(source_id or "").strip()
    if not sid:
        raise ValueError("SOURCE_ID_REQUIRED")

    event_alias_id = sid[len("official_events:"):].strip() if sid.startswith("official_events:") else ""
    event_alias_parts = event_alias_id.split(":", 1) if ":" in event_alias_id else None
    candidates: List[Tuple[int, Mapping[str, Any]]] = []
    for idx, d in enumerate(docs):
        if not isinstance(d, Mapping):
            continue
        d_sid = str(d.get("source_id") or "").strip()
        d_eid = str(d.get("event_id") or "").strip()
        d_rev = str(d.get("revision_id") or "").strip()
        if event_alias_parts is not None:
            want_eid, want_rev = event_alias_parts[0].strip(), event_alias_parts[1].strip()
            matched = (
                d_sid == sid
                or str(d.get("full_text_evidence_id") or "").strip() == sid
                or d_sid == f"event:{want_eid}:{want_rev}"
                or (d_eid == want_eid and d_rev == want_rev)
            )
        else:
            matched = (
                d_sid == sid
                or str(d.get("full_text_evidence_id") or "").strip() == sid
                or (
                    bool(event_alias_id)
                    and (
                        d_eid == event_alias_id
                        or d_sid.startswith(f"event:{event_alias_id}:")
                    )
                )
            )
        if not matched:
            continue
        if not tier_can_access_doc(d, tier):
            continue
        if cutoff is not None:
            if d.get("source_kind") == "official_event" or sid.startswith("official_events:"):
                if not cutoff.includes(d.get("known_time")):
                    continue
            elif d.get("known_time") is not None and not cutoff.includes(d.get("known_time")):
                continue
        candidates.append((idx, d))

    if not candidates:
        raise ValueError(f"EVIDENCE_NOT_FOUND_OR_FORBIDDEN:{sid}")

    if len(candidates) == 1:
        target_doc = candidates[0][1]
    else:
        superseded_shas = {
            str(d.get("previous_raw_sha256") or "").strip().lower()
            for _, d in candidates
            if str(d.get("previous_raw_sha256") or "").strip()
        }
        non_superseded = [
            pair for pair in candidates
            if not (str(pair[1].get("raw_sha256") or "").strip().lower() in superseded_shas)
        ]
        pool = non_superseded or candidates
        min_dt = datetime.min.replace(tzinfo=timezone.utc)
        pool.sort(
            key=lambda pair: (
                known_instant(pair[1].get("known_time")) or min_dt,
                str(pair[1].get("revision_id") or ""),
                str(pair[1].get("published_at") or ""),
                pair[0],
            ),
            reverse=True,
        )
        target_doc = pool[0][1]

    paras = [str(p) for p in (target_doc.get("paragraphs") or ()) if str(p).strip()]
    if not paras and target_doc.get("title"):
        paras = [str(target_doc["title"])]

    sp_list = list(target_doc.get("source_pages") or ())
    pi_list = list(target_doc.get("paragraph_indices") or ())
    target_page_req = source_page if source_page is not None else page_number

    cw = max(0, min(5, int(context_window if context_window is not None else 1)))
    if target_page_req is not None:
        t_page_int = int(target_page_req)
        if not sp_list or all(sp is None for sp in sp_list):
            raise ValueError(f"EVIDENCE_PAGE_NOT_FOUND:{sid}:{t_page_int}")
        matching_page_indices = [i for i, sp in enumerate(sp_list) if sp == t_page_int]
        if not matching_page_indices:
            raise ValueError(f"EVIDENCE_PAGE_NOT_FOUND:{sid}:{t_page_int}")
        if paragraph_index is not None:
            p_req_int = int(paragraph_index)
            matched = [
                i
                for i in matching_page_indices
                if (pi_list[i] if i < len(pi_list) and isinstance(pi_list[i], int) else i) == p_req_int
            ]
            if not matched:
                raise ValueError(f"EVIDENCE_COORDINATE_CONFLICT:{sid}:page={t_page_int}:para={p_req_int}")
            idx = matched[0]
        else:
            idx = matching_page_indices[0]
    elif paragraph_index is not None:
        if pi_list:
            if int(paragraph_index) not in pi_list:
                raise ValueError(f"EVIDENCE_PARAGRAPH_NOT_FOUND:{sid}:{int(paragraph_index)}")
            idx = pi_list.index(int(paragraph_index))
        else:
            idx = max(0, min(len(paras) - 1, int(paragraph_index))) if paras else 0
    else:
        idx = 0

    if paras:
        lo = max(0, idx - cw)
        hi = min(len(paras) - 1, idx + cw)
        out_paras = [
            {
                "paragraph_index": pi_list[i] if i < len(pi_list) and isinstance(pi_list[i], int) else i,
                "source_page": sp_list[i] if i < len(sp_list) else target_doc.get("source_page"),
                "page_number": sp_list[i] if i < len(sp_list) else target_doc.get("source_page"),
                "text": paras[i],
            }
            for i in range(lo, hi + 1)
        ]
    else:
        out_paras = []

    top_s_page = sp_list[idx] if idx < len(sp_list) else target_doc.get("source_page")
    top_p_idx = pi_list[idx] if idx < len(pi_list) and isinstance(pi_list[idx], int) else idx

    d_grade = target_doc.get("evidence_grade")
    d_badge = target_doc.get("source_badge")
    d_ep = target_doc.get("epistemic_status")
    if not (d_grade and d_badge):
        c_grade, c_badge, c_ep = classify_evidence_grade_and_badge(target_doc)
        d_grade = d_grade or c_grade
        d_badge = d_badge or c_badge
        d_ep = d_ep or c_ep

    return {
        "source_id": sid,
        "title": target_doc.get("title"),
        "published_at": target_doc.get("published_at"),
        "epistemic_status": d_ep or "ATTRIBUTED_STATEMENT",
        "evidence_grade": d_grade,
        "source_badge": d_badge,
        "authority_tier": target_doc.get("authority_tier"),
        "usage_rights_stage": target_doc.get("usage_rights_stage"),
        "origin_source_key": target_doc.get("origin_source_key"),
        "source_url": target_doc.get("source_url"),
        "source_page": top_s_page,
        "paragraph_index": top_p_idx,
        "page_number": top_s_page,
        "context_window": cw,
        "total_paragraphs": len(paras),
        "paragraphs": out_paras,
    }


def _parse_iso_day(val: Any) -> Optional[date]:
    if not val:
        return None
    m = _ISO_DATE_RE.search(str(val).strip())
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _parse_iso_instant(val: Any) -> Optional[Tuple[datetime, bool]]:
    """Return `(utc_datetime, has_time)` for ISO date or datetime strings."""
    if not val:
        return None
    s = str(val).strip()
    if "T" in s or " " in s:
        norm = s[:-1] + "+00:00" if s.endswith("Z") else s
        try:
            dt = datetime.fromisoformat(norm)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            return dt, True
        except ValueError:
            pass
    d = _parse_iso_day(s)
    if d is not None:
        return datetime(d.year, d.month, d.day, tzinfo=timezone.utc), False
    return None


def _record_digest(row: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(row, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def _classify_change_temporal(
    *,
    occurred_raw: Any,
    ingested_raw: Any,
    prev_observed_until: Optional[str],
    cur_observed_until: Optional[str],
) -> str:
    """Four-time classification: NEVER substitute published_at for missing occurred_at/effective_at."""
    occ_parsed = _parse_iso_instant(occurred_raw)
    if occ_parsed is None:
        return "HISTORICAL_BACKFILL"
    occ_dt, occ_has_time = occ_parsed
    occ_day = occ_dt.date()

    prev_parsed = _parse_iso_instant(prev_observed_until)
    if prev_parsed is not None:
        prev_dt, prev_has_time = prev_parsed
        if occ_has_time and prev_has_time:
            if occ_dt <= prev_dt:
                return "HISTORICAL_BACKFILL"
        elif occ_day <= prev_dt.date():
            return "HISTORICAL_BACKFILL"

    cur_parsed = _parse_iso_instant(cur_observed_until)
    cur_obs = cur_parsed[0].date() if cur_parsed is not None else _parse_iso_day(cur_observed_until)
    ing_parsed = _parse_iso_instant(ingested_raw)
    ing_day = ing_parsed[0].date() if ing_parsed is not None else _parse_iso_day(ingested_raw)
    if cur_parsed is not None:
        cur_dt, cur_has_time = cur_parsed
        if occ_has_time and cur_has_time:
            if occ_dt > cur_dt:
                return "HISTORICAL_BACKFILL"
        elif occ_day > cur_dt.date():
            return "HISTORICAL_BACKFILL"
    elif cur_obs is not None and occ_day > cur_obs:
        return "HISTORICAL_BACKFILL"
    elif ing_parsed is not None:
        ing_dt, ing_has_time = ing_parsed
        if occ_has_time and ing_has_time:
            if occ_dt > ing_dt:
                return "HISTORICAL_BACKFILL"
        elif occ_day > ing_dt.date():
            return "HISTORICAL_BACKFILL"
    elif ing_day is not None and occ_day > ing_day:
        return "HISTORICAL_BACKFILL"

    anchor = cur_obs or ing_day
    if anchor is not None and (anchor - occ_day).days > 45:
        return "HISTORICAL_BACKFILL"
    return "NEWLY_OCCURRED"


_CST_TZ = timezone(timedelta(hours=8))


def _parse_cst_date(raw: Any) -> Optional[date]:
    """Parse an ISO date or timestamp into its Asia/Shanghai (UTC+8) calendar date."""
    parsed = _parse_iso_instant(raw)
    if parsed is not None:
        dt, has_time = parsed
        return dt.astimezone(_CST_TZ).date() if has_time else dt.date()
    return _parse_iso_day(raw)


def _classify_match_result_temporal(
    *,
    occurred_raw: Any,
    ingested_raw: Any,
    prev_observed_until: Optional[str],
    cur_observed_until: Optional[str],
    prev_status: Optional[str],
) -> str:
    """Classify newly finalized match_results, preserving instant precision when present."""
    occ_parsed = _parse_iso_instant(occurred_raw)
    if occ_parsed is None:
        return "HISTORICAL_BACKFILL"
    occ_dt, occ_has_time = occ_parsed
    occ_day = occ_dt.astimezone(_CST_TZ).date() if occ_has_time else occ_dt.date()

    cur_parsed = _parse_iso_instant(cur_observed_until)
    ing_parsed = _parse_iso_instant(ingested_raw)
    prev_parsed = _parse_iso_instant(prev_observed_until)

    cur_obs_cst = (
        cur_parsed[0].astimezone(_CST_TZ).date()
        if (cur_parsed is not None and cur_parsed[1])
        else (cur_parsed[0].date() if cur_parsed is not None else _parse_iso_day(cur_observed_until))
    )
    ing_cst = (
        ing_parsed[0].astimezone(_CST_TZ).date()
        if (ing_parsed is not None and ing_parsed[1])
        else (ing_parsed[0].date() if ing_parsed is not None else _parse_iso_day(ingested_raw))
    )
    prev_obs_cst = (
        prev_parsed[0].astimezone(_CST_TZ).date()
        if (prev_parsed is not None and prev_parsed[1])
        else (prev_parsed[0].date() if prev_parsed is not None else _parse_iso_day(prev_observed_until))
    )
    anchor = cur_obs_cst or ing_cst

    # 1. Reject future instants/dates against current observation boundary (or ingestion fallback).
    if cur_parsed is not None:
        cur_dt, cur_has_time = cur_parsed
        if occ_has_time and cur_has_time:
            if occ_dt > cur_dt:
                return "HISTORICAL_BACKFILL"
        elif cur_obs_cst is not None and occ_day > cur_obs_cst:
            return "HISTORICAL_BACKFILL"
    elif cur_obs_cst is not None and occ_day > cur_obs_cst:
        return "HISTORICAL_BACKFILL"
    elif ing_parsed is not None:
        ing_dt, ing_has_time = ing_parsed
        if occ_has_time and ing_has_time:
            if occ_dt > ing_dt:
                return "HISTORICAL_BACKFILL"
        elif ing_cst is not None and occ_day > ing_cst:
            return "HISTORICAL_BACKFILL"
    elif ing_cst is not None and occ_day > ing_cst:
        return "HISTORICAL_BACKFILL"

    if anchor is not None and (anchor - occ_day).days > 45:
        return "HISTORICAL_BACKFILL"

    # 2. Recent scheduled/postponed/in-progress matches turning FINAL belong to NEWLY_OCCURRED.
    if prev_status in {"SCHEDULED", "POSTPONED", "IN_PROGRESS"} and (
        anchor is None or 0 <= (anchor - occ_day).days <= 7
    ):
        return "NEWLY_OCCURRED"

    # 3. For timestamps, enforce exact prior instant; for date-only game_date, use CST day >= prev.
    if prev_parsed is None:
        return "NEWLY_OCCURRED" if (prev_obs_cst is None or occ_day >= prev_obs_cst) else "HISTORICAL_BACKFILL"
    prev_dt, prev_has_time = prev_parsed
    if occ_has_time and prev_has_time:
        return "NEWLY_OCCURRED" if occ_dt > prev_dt else "HISTORICAL_BACKFILL"
    return "NEWLY_OCCURRED" if (prev_obs_cst is None or occ_day >= prev_obs_cst) else "HISTORICAL_BACKFILL"


def build_changes_ledger(
    *,
    previous_dir: Optional[Path] = None,
    current_stories: Sequence[Mapping[str, Any]] = (),
    current_master_rows: Sequence[Mapping[str, Any]] = (),
    current_foreign_rows: Sequence[Mapping[str, Any]] = (),
    current_official_events: Sequence[Mapping[str, Any]] = (),
    current_observed_until: str = "",
    current_public_rights_generation: Optional[str] = None,
    current_season_stats: Sequence[Mapping[str, Any]] = (),
    current_match_results: Sequence[Mapping[str, Any]] = (),
    current_game_logs: Sequence[Mapping[str, Any]] = (),
    current_club_season_standings: Sequence[Mapping[str, Any]] = (),
    current_social_posts: Sequence[Mapping[str, Any]] = (),
    current_evidence_chunks: Sequence[Mapping[str, Any]] = (),
    current_roster_change_events: Sequence[Mapping[str, Any]] = (),
    has_historical_season_gamelog_backfill: bool = False,
    revocations: Sequence[Mapping[str, Any]] = (),
    deletions: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Build cross-generation changes ledger separating newly occurred vs historical backfills."""
    prior_generation_id: Optional[str] = None
    prior_observed_until: Optional[str] = None
    prior_rights_gen: Optional[str] = None
    prev_ledger: Optional[Mapping[str, Any]] = None
    revoked_generations: List[str] = []
    generation_edges: List[Dict[str, Any]] = []
    rev_domain_map = {
        "story": "stories",
        "stories": "stories",
        "official_event": "official_events",
        "official_events": "official_events",
        "domestic_registration": "domestic_registrations",
        "domestic_registrations": "domestic_registrations",
        "foreign_registration": "foreign_registrations",
        "foreign_registrations": "foreign_registrations",
        "season_stat": "season_stats",
        "season_stats": "season_stats",
        "social_post": "social_posts",
        "social_posts": "social_posts",
        "roster_change_event": "roster_change_events",
        "roster_change_events": "roster_change_events",
    }
    current_revoked_channels: Dict[str, Set[str]] = {}
    current_deleted_keys: Set[str] = set()
    current_item_visibility: Dict[str, str] = {}
    prior_story_hashes: Dict[str, str] = {}
    prior_master_hashes: Dict[str, str] = {}
    prior_foreign_hashes: Dict[str, str] = {}
    prior_master_rows_by_key: Dict[str, Dict[str, Any]] = {}
    prior_foreign_rows_by_key: Dict[str, Dict[str, Any]] = {}
    prior_chunk_ids: Set[str] = set()
    prior_event_revs: Dict[str, Dict[str, str]] = {}
    prior_stat_hashes: Dict[str, str] = {}
    prior_matches_by_gid: Dict[str, Mapping[str, Any]] = {}
    prior_game_logs_by_gid: Dict[str, List[Mapping[str, Any]]] = {}
    prior_game_rev_by_gid: Dict[str, str] = {}
    prior_game_log_ids: Set[str] = set()
    prior_social_hashes: Dict[str, str] = {}
    prior_rce_hashes: Dict[str, str] = {}

    def _norm_stat_phase_key(row: Mapping[str, Any]) -> str:
        raw_p = None
        for pk in ("competition_phase", "phase", "match_type"):
            pv = row.get(pk)
            if pv is not None and str(pv).strip() != "":
                raw_p = pv
                break
        if raw_p is None:
            return "UNKNOWN"
        sp = str(raw_p).strip().upper()
        if sp in ("PLAYOFFS", "PLAYOFF", "2", "季后赛"):
            return "PLAYOFFS"
        if sp in ("REGULAR", "REGULAR_SEASON", "1", "常规赛"):
            return "REGULAR"
        return f"UNKNOWN:{sp}"

    def _stat_item_key(row: Mapping[str, Any]) -> str:
        person_k = str(row.get("person_uid") or row.get("player_uid") or row.get("player_name") or "").strip()
        org_k = str(row.get("organization_id") or row.get("team_id") or row.get("club") or row.get("team_name") or "").strip()
        season_k = str(row.get("season") or "").strip()
        phase_k = _norm_stat_phase_key(row)
        scope_k = str(row.get("scope") or "WHOLE_SEASON").strip().upper()
        rk = str(row.get("record_id") or row.get("record_key") or "").strip()
        base = "|".join([person_k, org_k, season_k, phase_k, scope_k])
        return f"{base}|{rk}" if rk else base

    def _stat_semantic_digest(row: Mapping[str, Any]) -> str:
        canonical = dict(row)
        canonical["competition_phase"] = _norm_stat_phase_key(row)
        for meta_k in ("record_id", "captured_at", "ingested_at", "provenance"):
            canonical.pop(meta_k, None)
        return _record_digest(canonical)

    if previous_dir is not None and previous_dir.is_dir():
        prev_manifest_path = previous_dir / "shards" / "shard_manifest.json"
        if prev_manifest_path.is_file():
            try:
                blob = prev_manifest_path.read_bytes()
                p_man = json.loads(blob.decode("utf-8"))
                if isinstance(p_man, Mapping):
                    prior_generation_id = f"gen-{hashlib.sha256(blob).hexdigest()[:12]}"
                    prior_rights_gen = p_man.get("public_rights_generation")
            except (OSError, ValueError):
                pass
        prev_cp = previous_dir / "staging" / "operational_checkpoint.json"
        if prev_cp.is_file():
            try:
                cp_loaded = json.loads(prev_cp.read_text(encoding="utf-8"))
                if isinstance(cp_loaded, Mapping):
                    prior_observed_until = str(cp_loaded.get("observed_until") or "").strip() or None
            except (OSError, ValueError):
                pass
        prev_cl = previous_dir / "staging" / "changes_ledger.json"
        if prev_cl.is_file():
            try:
                prev_ledger = json.loads(prev_cl.read_text(encoding="utf-8"))
                if isinstance(prev_ledger, Mapping):
                    _prev_rev_map = prev_ledger.get("game_stats_revision_sha256_by_gid")
                    if isinstance(_prev_rev_map, Mapping):
                        for _rk, _rv in _prev_rev_map.items():
                            _rk_s = str(_rk or "").strip()
                            _rv_s = str(_rv or "").strip()
                            if _rk_s and _rv_s:
                                prior_game_rev_by_gid[_rk_s] = _rv_s
                    for k, chs in (prev_ledger.get("current_revoked_channels") or {}).items():
                        if isinstance(k, str) and isinstance(chs, (list, tuple, set)):
                            current_revoked_channels[k] = {str(ch).strip() for ch in chs if str(ch).strip()}
                    for k in prev_ledger.get("current_deleted_keys") or ():
                        if isinstance(k, str) and k.strip():
                            current_deleted_keys.add(k.strip())
                    for k, v in (prev_ledger.get("current_item_visibility") or {}).items():
                        if isinstance(k, str) and isinstance(v, str):
                            current_item_visibility[k] = v.strip().lower()
                    for rg in prev_ledger.get("revoked_generations") or ():
                        if isinstance(rg, str) and rg not in revoked_generations:
                            revoked_generations.append(rg)
                    for edge in prev_ledger.get("generation_edges") or ():
                        if isinstance(edge, Mapping):
                            generation_edges.append(dict(edge))
                    prev_latest = prev_ledger.get("latest_edge")
                    if (
                        isinstance(prev_latest, Mapping)
                        and prev_latest.get("from_generation_id")
                        and prior_generation_id
                        and prev_latest.get("from_generation_id") != prior_generation_id
                    ):
                        archived = dict(prev_latest)
                        archived["to_generation_id"] = prior_generation_id
                        if not any(
                            e.get("from_generation_id") == archived.get("from_generation_id")
                            and e.get("to_generation_id") == archived.get("to_generation_id")
                            for e in generation_edges
                        ):
                            generation_edges.append(archived)
            except (OSError, ValueError):
                pass
        else:
            prev_ledger = None

        def _read_prev_jsonl(rel: str) -> List[Dict[str, Any]]:
            p = previous_dir / "staging" / rel
            if not p.is_file():
                return []
            out: List[Dict[str, Any]] = []
            for ln in p.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    try:
                        obj = json.loads(ln)
                        if isinstance(obj, dict):
                            out.append(obj)
                    except ValueError:
                        continue
            return out

        for pm in _read_prev_jsonl("match_results.jsonl"):
            gid = str(pm.get("game_id") or "").strip()
            if gid:
                prior_matches_by_gid[gid] = pm
        prior_primary_logs: List[Dict[str, Any]] = []
        prior_cross_logs: List[Dict[str, Any]] = []
        if (previous_dir / "staging" / "game_logs").is_dir():
            for gl_file in sorted((previous_dir / "staging" / "game_logs").glob("*.jsonl")):
                for ln in gl_file.read_text(encoding="utf-8").splitlines():
                    if ln.strip():
                        try:
                            g_obj = json.loads(ln)
                            if isinstance(g_obj, dict):
                                if g_obj.get("record_id"):
                                    prior_game_log_ids.add(str(g_obj["record_id"]).strip())
                                prior_primary_logs.append(g_obj)
                        except ValueError:
                            pass
        if (previous_dir / "staging" / "game_logs_by_season").is_dir():
            for gl_file in sorted((previous_dir / "staging" / "game_logs_by_season").glob("*.jsonl")):
                for ln in gl_file.read_text(encoding="utf-8").splitlines():
                    if ln.strip():
                        try:
                            g_obj = json.loads(ln)
                            if isinstance(g_obj, dict):
                                if g_obj.get("record_id"):
                                    prior_game_log_ids.add(str(g_obj["record_id"]).strip())
                                prior_cross_logs.append(g_obj)
                        except ValueError:
                            pass
        if not prior_primary_logs and not prior_cross_logs:
            prior_primary_logs = _read_prev_jsonl("game_logs.jsonl")
        if prior_primary_logs or prior_cross_logs:
            from .mcp_domains.stats_bridge import deduplicate_game_log_rows

            for g_obj in deduplicate_game_log_rows(prior_primary_logs, prior_cross_logs):
                if isinstance(g_obj, Mapping):
                    _pgl_gid = str(g_obj.get("game_id") or "").strip()
                    if _pgl_gid and _stat_visibility(g_obj) == "public_safe":
                        prior_game_logs_by_gid.setdefault(_pgl_gid, []).append(g_obj)

        for st in _read_prev_jsonl("story_records.jsonl"):
            if st.get("story_id"):
                prior_story_hashes[str(st["story_id"])] = _record_digest(st)
        prior_master_rows_by_key: Dict[str, Dict[str, Any]] = {}
        prior_chunk_ids: Set[str] = set()
        for mr in _read_prev_jsonl("master_rows.jsonl"):
            if mr.get("record_key"):
                rk_p = str(mr["record_key"])
                prior_master_hashes[rk_p] = _record_digest(mr)
                prior_master_rows_by_key[rk_p] = mr
        for ch_p in _read_prev_jsonl("evidence_chunks.jsonl"):
            cid_p = str(ch_p.get("chunk_id") or "").strip()
            if cid_p:
                prior_chunk_ids.add(cid_p)
        prior_foreign_rows_by_key: Dict[str, Dict[str, Any]] = {}
        for fr in _read_prev_jsonl("foreign_rows.jsonl"):
            if fr.get("record_key"):
                rk_pf = str(fr["record_key"])
                prior_foreign_hashes[rk_pf] = _record_digest(fr)
                prior_foreign_rows_by_key[rk_pf] = fr
        for ev in _read_prev_jsonl("official_events.jsonl"):
            eid_p = str(ev.get("event_id") or "").strip()
            if eid_p:
                rev_p = str(ev.get("revision_id") or "").strip()
                prior_event_revs.setdefault(eid_p, {})[rev_p] = _record_digest(ev)
        for sr in _read_prev_jsonl("season_stats.jsonl"):
            sk_p = _stat_item_key(sr)
            raw_rk_p = str(sr.get("record_id") or sr.get("record_key") or "").strip()
            if sk_p and f"season_stats:{sk_p}" not in current_deleted_keys and not (raw_rk_p and f"season_stats:{raw_rk_p}" in current_deleted_keys):
                prior_stat_hashes[sk_p] = _stat_semantic_digest(sr)
        for sp in _read_prev_jsonl("social_posts.jsonl"):
            sp_id = str(sp.get("post_id") or sp.get("record_id") or "").strip()
            if sp_id and f"social_posts:{sp_id}" not in current_deleted_keys:
                prior_social_hashes[sp_id] = _record_digest(sp)
        for rce_p in _read_prev_jsonl("roster_change_events.jsonl"):
            rce_id = str(rce_p.get("event_id") or "").strip()
            if rce_id and f"roster_change_events:{rce_id}" not in current_deleted_keys:
                prior_rce_hashes[rce_id] = _record_digest(rce_p)
        if not prior_social_hashes:
            prev_sp_json = previous_dir / "staging" / "social_posts.json"
            if prev_sp_json.is_file():
                try:
                    sp_obj = json.loads(prev_sp_json.read_text(encoding="utf-8"))
                    sp_rows = sp_obj.get("records", sp_obj) if isinstance(sp_obj, Mapping) else sp_obj
                    for sp in sp_rows if isinstance(sp_rows, list) else ():
                        if isinstance(sp, Mapping):
                            sp_id = str(sp.get("post_id") or sp.get("record_id") or "").strip()
                            if sp_id:
                                prior_social_hashes[sp_id] = _record_digest(sp)
                except (OSError, ValueError):
                    pass
        if not prior_stat_hashes:
            prev_cs = previous_dir / "staging" / "career_stats.json"
            if prev_cs.is_file():
                try:
                    cs_obj = json.loads(prev_cs.read_text(encoding="utf-8"))
                    for sr in (cs_obj.get("season_stats") or ()) if isinstance(cs_obj, Mapping) else ():
                        if isinstance(sr, Mapping):
                            sk_p = _stat_item_key(sr)
                            raw_rk_p = str(sr.get("record_id") or sr.get("record_key") or "").strip()
                            if sk_p and f"season_stats:{sk_p}" not in current_deleted_keys and not (raw_rk_p and f"season_stats:{raw_rk_p}" in current_deleted_keys):
                                prior_stat_hashes[sk_p] = _stat_semantic_digest(sr)
                except (OSError, ValueError):
                    pass

    prior_deleted_snapshot = set(current_deleted_keys)
    prior_revoked_snapshot = {k: set(v) for k, v in current_revoked_channels.items()}

    # Cumulative current revocation/deletion/visibility state (F7: survives historical edge queries)
    cur_story_ids: Set[str] = set()
    for st in current_stories:
        if not isinstance(st, Mapping):
            continue
        sid = str(st.get("story_id") or "").strip()
        if not sid:
            continue
        cur_story_ids.add(sid)
        s_key = f"stories:{sid}"
        current_deleted_keys.discard(s_key)
        st_orgs = [str(x).strip() for x in (st.get("organization_ids") or ()) if str(x).strip()]
        st_rev_chs = {
            str(ch).strip()
            for op in (revocations or ())
            if _op_applies(op, "story", sid, st_orgs)
            for ch in (op.get("channels") or ("mcp_public", "public_site"))
            if str(ch).strip()
        }
        vp = st.get("visibility_policy")
        if isinstance(vp, Mapping) and vp.get("public_export_allowed") is False:
            st_rev_chs.add("mcp_public")
        if st_rev_chs:
            current_revoked_channels.setdefault(s_key, set()).update(st_rev_chs)
        raw_st_vis = str(st.get("visibility") or "").strip().lower()
        st_vis = _doc_visibility(st)
        if "mcp_public" in st_rev_chs and st_vis == "internal_full" and raw_st_vis in ("public_safe", "club_media"):
            st_vis = raw_st_vis
        current_item_visibility[s_key] = st_vis

    from .official_events import propagate_latest_event_revocations as _prop_ev_rev

    current_official_events = _prop_ev_rev(current_official_events)
    cur_event_ids: Set[str] = set()
    for ev in current_official_events:
        if not isinstance(ev, Mapping):
            continue
        eid = str(ev.get("event_id") or "").strip()
        if not eid:
            continue
        e_key = f"official_events:{eid}"
        if str(ev.get("status") or "ACTIVE").strip().upper() != "ACTIVE" or ev.get("deleted") is True:
            current_deleted_keys.add(e_key)
            continue
        cur_event_ids.add(eid)
        current_deleted_keys.discard(e_key)
        ev_orgs = [str(x).strip() for x in (ev.get("organization_ids") or ()) if str(x).strip()]
        ev_rights_l = ev.get("rights") if isinstance(ev.get("rights"), Mapping) else {}
        row_pub_r = bool(ev.get("public_rights_revoked") is True or ev_rights_l.get("public_rights_revoked") is True)
        row_site_r = bool(ev.get("public_site_revoked") is True or ev_rights_l.get("public_site_revoked") is True)
        ev_rev_chs = {
            str(c).strip()
            for c in (*(ev.get("revoked_channels") or ()), *(ev_rights_l.get("revoked_channels") or ()))
            if str(c).strip()
        }
        if row_site_r:
            ev_rev_chs.add("public_site")
        if row_pub_r:
            ev_rev_chs.update(("public_site", "mcp_public"))
        ev_rev_chs.update(
            str(ch).strip()
            for op in (revocations or ())
            if _op_applies(op, "official_event", eid, ev_orgs)
            for ch in (op.get("channels") or ("mcp_public", "public_site"))
            if str(ch).strip()
        )
        if ev_rev_chs:
            current_revoked_channels.setdefault(e_key, set()).update(ev_rev_chs)
        raw_ev_vis = str(ev.get("visibility") or "").strip().lower()
        ev_vis = _doc_visibility(ev)
        has_pub_ch_rev = bool(row_pub_r or row_site_r or "mcp_public" in ev_rev_chs or "public_site" in ev_rev_chs)
        if has_pub_ch_rev:
            ev_vis = "club_media" if (raw_ev_vis in ("public_safe", "club_media") and "club_media" not in ev_rev_chs) else "internal_full"
        elif ev_vis == "public_safe" and ev_rights_l.get("public_export_allowed") is not True and ev.get("public_export_allowed") is not True:
            ev_vis = "internal_full"
        current_item_visibility[e_key] = ev_vis

    cur_master_keys: Set[str] = {
        str(r.get("record_key") or "").strip()
        for r in current_master_rows
        if isinstance(r, Mapping) and str(r.get("record_key") or "").strip()
    }
    cur_foreign_keys: Set[str] = {
        str(r.get("record_key") or "").strip()
        for r in current_foreign_rows
        if isinstance(r, Mapping) and str(r.get("record_key") or "").strip()
    }
    for rk_m in cur_master_keys:
        current_deleted_keys.discard(f"domestic_registrations:{rk_m}")
    for rk_f in cur_foreign_keys:
        current_deleted_keys.discard(f"foreign_registrations:{rk_f}")
    cur_stat_keys: Set[str] = set()
    for sr in current_season_stats or ():
        if not isinstance(sr, Mapping):
            continue
        raw_rk_cur = str(sr.get("record_id") or sr.get("record_key") or "").strip()
        if raw_rk_cur:
            current_deleted_keys.discard(f"season_stats:{raw_rk_cur}")
        sk_cur = _stat_item_key(sr)
        if sk_cur:
            cur_stat_keys.add(sk_cur)
            current_deleted_keys.discard(f"season_stats:{sk_cur}")
            current_item_visibility[f"season_stats:{sk_cur}"] = _stat_visibility(sr)
    cur_rce_ids: Set[str] = set()
    for rce_cur in current_roster_change_events or ():
        if isinstance(rce_cur, Mapping):
            eid_cur = str(rce_cur.get("event_id") or "").strip()
            if eid_cur:
                cur_rce_ids.add(eid_cur)
                current_deleted_keys.discard(f"roster_change_events:{eid_cur}")

    if prior_generation_id is not None:
        for gone in prior_story_hashes.keys() - cur_story_ids:
            current_deleted_keys.add(f"stories:{gone}")
        for gone in prior_event_revs.keys() - cur_event_ids:
            current_deleted_keys.add(f"official_events:{gone}")
        for gone in prior_master_hashes.keys() - cur_master_keys:
            current_deleted_keys.add(f"domestic_registrations:{gone}")
        for gone in prior_foreign_hashes.keys() - cur_foreign_keys:
            current_deleted_keys.add(f"foreign_registrations:{gone}")
        for gone in prior_stat_hashes.keys() - cur_stat_keys:
            current_deleted_keys.add(f"season_stats:{gone}")
        for gone in prior_rce_hashes.keys() - cur_rce_ids:
            current_deleted_keys.add(f"roster_change_events:{gone}")

    for op in revocations or ():
        if not isinstance(op, Mapping):
            continue
        op_dom_raw = str(op.get("domain") or "").strip()
        op_dom = rev_domain_map.get(op_dom_raw, op_dom_raw)
        op_rec = str(op.get("record_id") or "").strip()
        op_oid = str(op.get("organization_id") or "").strip()
        chs = {str(c).strip() for c in (op.get("channels") or ()) if str(c).strip()} or {"mcp_public", "public_site"}
        if op_rec:
            current_revoked_channels.setdefault(f"{op_dom}:{op_rec}", set()).update(chs)
        elif op_oid:
            current_revoked_channels.setdefault(f"org:{op_dom}:{op_oid}", set()).update(chs)

    for op in deletions or ():
        if not isinstance(op, Mapping):
            continue
        op_dom_raw = str(op.get("domain") or "").strip()
        op_dom = rev_domain_map.get(op_dom_raw, op_dom_raw)
        op_rec = str(op.get("record_id") or "").strip()
        op_oid = str(op.get("organization_id") or "").strip()
        if op_rec:
            current_deleted_keys.add(f"{op_dom}:{op_rec}")
        elif op_oid:
            current_deleted_keys.add(f"org:{op_dom}:{op_oid}")

    revoked_since_prior = bool(
        revocations
        or deletions
        or bool(current_deleted_keys - prior_deleted_snapshot)
        or any(
            current_revoked_channels.get(k, set()) - prior_revoked_snapshot.get(k, set())
            for k in current_revoked_channels
        )
        or (prior_generation_id and prior_rights_gen != current_public_rights_generation)
    )
    if prior_generation_id and revoked_since_prior and prior_generation_id not in revoked_generations:
        revoked_generations.append(prior_generation_id)

    newly_occurred: List[Dict[str, Any]] = []
    historical_backfills: List[Dict[str, Any]] = []
    has_historical_season_stats_backfill = False

    def _append_change(entry: Dict[str, Any]) -> None:
        if not (
            entry.get("evidence_grade")
            and entry.get("source_badge")
            and entry.get("epistemic_status")
        ):
            g, b, ep = classify_evidence_grade_and_badge(entry, domain=entry.get("domain"))
            entry.setdefault("evidence_grade", g)
            entry.setdefault("source_badge", b)
            entry.setdefault("epistemic_status", ep)
        if entry["change_kind"] == "NEWLY_OCCURRED":
            newly_occurred.append(entry)
        else:
            historical_backfills.append(entry)

    if prior_generation_id is not None:
        for st in current_stories:
            if not isinstance(st, Mapping):
                continue
            sid = str(st.get("story_id") or "").strip()
            if not sid:
                continue
            s_key = f"stories:{sid}"
            st_orgs = [str(x).strip() for x in (st.get("organization_ids") or ()) if str(x).strip()]
            if s_key in current_deleted_keys or any(f"org:stories:{o}" in current_deleted_keys for o in st_orgs):
                continue
            cur_digest = _record_digest(st)
            prev_digest = prior_story_hashes.get(sid)
            if prev_digest == cur_digest:
                continue
            is_correction = prev_digest is not None
            occ = st.get("occurred_at") or st.get("effective_at") or st.get("occurred_date")
            ing = st.get("ingested_at")
            ck = (
                "HISTORICAL_BACKFILL"
                if is_correction
                else _classify_change_temporal(
                    occurred_raw=occ,
                    ingested_raw=ing,
                    prev_observed_until=prior_observed_until,
                    cur_observed_until=current_observed_until,
                )
            )
            st_grade, st_badge, st_ep = classify_evidence_grade_and_badge(st, domain="stories")
            _append_change(
                {
                    "change_id": f"story:{sid}" + (f":correction:{cur_digest[:8]}" if is_correction else ""),
                    "domain": "stories",
                    "item_id": sid,
                    "title": st.get("title"),
                    "organization_ids": st_orgs,
                    "occurred_at": occ,
                    "ingested_at": ing,
                    "visibility": current_item_visibility.get(s_key, _doc_visibility(st)),
                    "evidence_grade": st_grade,
                    "source_badge": st_badge,
                    "epistemic_status": st_ep,
                    "change_type": "CORRECTION" if is_correction else "ADDED",
                    "change_kind": ck,
                    "classification": ck,
                    "since_generation_id": prior_generation_id,
                }
            )

        for ev in current_official_events:
            if not isinstance(ev, Mapping):
                continue
            if str(ev.get("status") or "ACTIVE").strip().upper() != "ACTIVE" or ev.get("deleted") is True:
                continue
            eid = str(ev.get("event_id") or "").strip()
            rev = str(ev.get("revision_id") or "").strip()
            if not eid:
                continue
            e_key = f"official_events:{eid}"
            ev_orgs = [str(x).strip() for x in (ev.get("organization_ids") or ()) if str(x).strip()]
            if e_key in current_deleted_keys or any(f"org:official_events:{o}" in current_deleted_keys for o in ev_orgs):
                continue
            cur_digest = _record_digest(ev)
            prev_revs = prior_event_revs.get(eid) or {}
            if rev in prev_revs and prev_revs[rev] == cur_digest:
                continue
            is_correction = bool(prev_revs)
            occ = ev.get("occurred_at") or ev.get("effective_at") or ev.get("occurred_date")
            ing = ev.get("known_time") or ev.get("ingested_at")
            ck = (
                "HISTORICAL_BACKFILL"
                if is_correction
                else _classify_change_temporal(
                    occurred_raw=occ,
                    ingested_raw=ing,
                    prev_observed_until=prior_observed_until,
                    cur_observed_until=current_observed_until,
                )
            )
            _append_change(
                {
                    "change_id": f"event:{eid}:{rev}" + (f":{cur_digest[:8]}" if is_correction else ""),
                    "domain": "official_events",
                    "item_id": eid,
                    "title": ev.get("title") or ev.get("summary"),
                    "organization_ids": ev_orgs,
                    "occurred_at": occ,
                    "ingested_at": ing,
                    "visibility": current_item_visibility.get(e_key, _doc_visibility(ev)),
                    "change_type": "CORRECTION" if is_correction else "ADDED",
                    "change_kind": ck,
                    "classification": ck,
                    "since_generation_id": prior_generation_id,
                }
            )

        uid_redirect_map: Dict[str, str] = {}
        suppressed_anchor_bindings_count = 0
        suppressed_metadata_refreshes_count = 0
        _REG_NON_CORE_META_KEYS = frozenset(
            {
                "captured_at",
                "ingested_at",
                "updated_at",
                "fetched_at",
                "observed_at",
                "scraped_at",
                "sync_ts",
                "snapshot_id",
                "batch_id",
                "release_id",
                "source_file",
                "source_row",
                "row_index",
                "line_number",
                "raw_sha256",
                "source_sha256",
                "provenance",
                "source_url",
                "etag",
                "table_row_count",
            }
        )
        _REG_ANCHOR_KEYS = frozenset({"person_uid", "player_uid", "identity_track", "anchoring_tier"})
        for dom_name, rows, prev_hashes, prev_rows_map in (
            ("domestic_registrations", current_master_rows, prior_master_hashes, prior_master_rows_by_key),
            ("foreign_registrations", current_foreign_rows, prior_foreign_hashes, prior_foreign_rows_by_key),
        ):
            for r in rows:
                if not isinstance(r, Mapping):
                    continue
                rk = str(r.get("record_key") or "").strip()
                if not rk:
                    continue
                r_key = f"{dom_name}:{rk}"
                oid = str(r.get("organization_id") or "").strip()
                if r_key in current_deleted_keys or (oid and f"org:{dom_name}:{oid}" in current_deleted_keys):
                    continue
                cur_digest = _record_digest(r)
                prev_digest = prev_hashes.get(rk)
                if prev_digest == cur_digest:
                    continue
                is_anchor_binding = False
                prev_row = prev_rows_map.get(rk)
                if dom_name == "domestic_registrations" and isinstance(prev_row, Mapping):
                    prev_uid = str(prev_row.get("person_uid") or "").strip()
                    cur_uid = str(r.get("person_uid") or "").strip()
                    if (
                        not prev_uid
                        and cur_uid.startswith("PERS-")
                        and {
                            k: v
                            for k, v in prev_row.items()
                            if k not in _REG_ANCHOR_KEYS and k not in _REG_NON_CORE_META_KEYS
                        }
                        == {
                            k: v
                            for k, v in r.items()
                            if k not in _REG_ANCHOR_KEYS and k not in _REG_NON_CORE_META_KEYS
                        }
                    ):
                        is_anchor_binding = True
                        uid_redirect_map[rk] = cur_uid
                        suppressed_anchor_bindings_count += 1
                if not is_anchor_binding and isinstance(prev_row, Mapping):
                    prev_core = {k: v for k, v in prev_row.items() if k not in _REG_NON_CORE_META_KEYS}
                    cur_core = {k: v for k, v in r.items() if k not in _REG_NON_CORE_META_KEYS}
                    if prev_core == cur_core:
                        suppressed_metadata_refreshes_count += 1
                        continue
                is_correction = prev_digest is not None
                occ = r.get("occurred_at") or r.get("effective_at")
                ing = r.get("ingested_at")
                ck = (
                    "HISTORICAL_BACKFILL"
                    if (is_correction or is_anchor_binding)
                    else _classify_change_temporal(
                        occurred_raw=occ,
                        ingested_raw=ing,
                        prev_observed_until=prior_observed_until,
                        cur_observed_until=current_observed_until,
                    )
                )
                entry_payload: Dict[str, Any] = {
                    "change_id": f"{dom_name}:{rk}" + (f":correction:{cur_digest[:8]}" if is_correction else ""),
                    "domain": dom_name,
                    "item_id": rk,
                    "title": str(r.get("player_zh") or r.get("player") or r.get("canonical_name") or rk),
                    "organization_ids": [oid] if oid else [],
                    "occurred_at": occ,
                    "ingested_at": ing,
                    "visibility": "public_safe",
                    "change_type": "CORRECTION" if is_correction else "ADDED",
                    "change_kind": ck,
                    "classification": ck,
                    "since_generation_id": prior_generation_id,
                }
                if is_anchor_binding:
                    entry_payload["change_reason"] = "IDENTITY_ANCHOR_BINDING"
                    entry_payload["person_uid"] = str(r.get("person_uid") or "").strip()
                _append_change(entry_payload)

        club_reg_stats = ClubRegistry.builtin()
        def _is_historical_season_stat_row(row_s: Mapping[str, Any]) -> bool:
            if row_s.get("is_historical_backfill") is True:
                return True
            m_s = re.match(r"^(\d{4})[-–](\d{4})$", str(row_s.get("season") or "").strip())
            obs_s = str(current_observed_until or "").strip()
            if m_s and len(obs_s) >= 7 and obs_s[:4].isdigit() and obs_s[5:7].isdigit():
                s_start, s_end = int(m_s.group(1)), int(m_s.group(2))
                o_yr, o_mo = int(obs_s[:4]), int(obs_s[5:7])
                return (s_start < o_yr) if o_mo >= 9 else (s_end < o_yr)
            return False

        for sr in current_season_stats or ():
            if not isinstance(sr, Mapping):
                continue
            sk_s = _stat_item_key(sr)
            if not sk_s:
                continue
            s_stat_key = f"season_stats:{sk_s}"
            raw_rk_s = str(sr.get("record_id") or sr.get("record_key") or "").strip()
            if s_stat_key in current_deleted_keys or (raw_rk_s and f"season_stats:{raw_rk_s}" in current_deleted_keys):
                continue
            cur_digest = _stat_semantic_digest(sr)
            prev_digest = prior_stat_hashes.get(sk_s)
            if prev_digest == cur_digest:
                continue
            is_correction = prev_digest is not None
            is_hist_season = _is_historical_season_stat_row(sr)
            if is_hist_season:
                has_historical_season_stats_backfill = True
            occ = sr.get("occurred_at") or sr.get("effective_at")
            ing = sr.get("ingested_at")
            ck = (
                "HISTORICAL_BACKFILL"
                if (is_correction or is_hist_season)
                else _classify_change_temporal(
                    occurred_raw=occ,
                    ingested_raw=ing,
                    prev_observed_until=prior_observed_until,
                    cur_observed_until=current_observed_until,
                )
            )
            oid_s = str(sr.get("organization_id") or "").strip()
            if not oid_s:
                c_tok = str(sr.get("club") or sr.get("team_name") or "").strip()
                if c_tok:
                    r_club = club_reg_stats.resolve_strict(c_tok, season=str(sr.get("season") or "") or None)
                    if r_club.is_resolved and r_club.organization_id:
                        oid_s = r_club.organization_id
            _append_change(
                {
                    "change_id": f"season_stats:{sk_s}" + (f":correction:{cur_digest[:8]}" if is_correction else ""),
                    "domain": "season_stats",
                    "item_id": sk_s,
                    "title": f"{sr.get('player_name') or sr.get('person_uid') or sk_s} ({sr.get('season') or ''})".strip(),
                    "organization_ids": [oid_s] if oid_s else [],
                    "occurred_at": occ,
                    "ingested_at": ing,
                    "visibility": _stat_visibility(sr),
                    "change_type": "CORRECTION" if is_correction else "ADDED",
                    "change_kind": ck,
                    "classification": ck,
                    "since_generation_id": prior_generation_id,
                }
            )

    standings_by_org_season: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    for sr in current_club_season_standings or ():
        if not isinstance(sr, Mapping):
            continue
        if _standings_visibility(sr) != "public_safe":
            continue
        oid_s = str(sr.get("organization_id") or "").strip().upper()
        sea_s = str(sr.get("season") or "").strip()
        if oid_s and sea_s:
            standings_by_org_season[(oid_s, sea_s)] = sr

    public_logs_for_kp = [
        g for g in (current_game_logs or ()) if isinstance(g, Mapping) and _stat_visibility(g) == "public_safe"
    ]

    _kp_logs_by_gid: Dict[str, List[Mapping[str, Any]]] = {}
    for _gl_kp in public_logs_for_kp or ():
        if isinstance(_gl_kp, Mapping):
            _gk_kp = str(_gl_kp.get("game_id") or "").strip()
            if _gk_kp:
                _kp_logs_by_gid.setdefault(_gk_kp, []).append(_gl_kp)

    from .mcp_domains.stats_revision_lineage import compute_game_stats_revision_sha256

    stat_corrections_by_game_id: Dict[str, Dict[str, Any]] = {}
    current_game_rev_by_gid: Dict[str, str] = {}
    for mr in current_match_results or ():
        if not isinstance(mr, Mapping):
            continue
        gid = str(mr.get("game_id") or "").strip()
        if not gid:
            continue
        cur_status = str(mr.get("status") or "").strip().upper()
        cur_scores = (mr.get("home_score"), mr.get("away_score"))
        prev_m = prior_matches_by_gid.get(gid)
        prev_status = str(prev_m.get("status") or "").strip().upper() if prev_m else None
        prev_scores = (prev_m.get("home_score"), prev_m.get("away_score")) if prev_m else None

        cur_rev_sha = compute_game_stats_revision_sha256(mr, _kp_logs_by_gid.get(gid, ())) if cur_status == "FINAL" else None
        if cur_status == "FINAL" and cur_rev_sha:
            current_game_rev_by_gid[gid] = cur_rev_sha
        prior_rev_sha = (
            (prior_game_rev_by_gid.get(gid) or compute_game_stats_revision_sha256(prev_m, prior_game_logs_by_gid.get(gid, ())))
            if (prev_m is not None and prev_status == "FINAL")
            else None
        )

        change_type: Optional[str] = None
        is_stat_corr = False
        if cur_status == "FINAL" and prev_status != "FINAL":
            change_type = "GAME_RESULT"
        elif cur_status == "FINAL" and prev_status == "FINAL":
            if cur_scores != prev_scores or (prior_rev_sha and cur_rev_sha and cur_rev_sha != prior_rev_sha):
                change_type = "CORRECTION"
                is_stat_corr = True
        if change_type is None:
            continue
        occ = mr.get("occurred_at") or mr.get("game_date")
        ing = mr.get("captured_at") or mr.get("ingested_at")
        ck = (
            "HISTORICAL_BACKFILL"
            if change_type == "CORRECTION"
            else _classify_match_result_temporal(
                occurred_raw=occ,
                ingested_raw=ing,
                prev_observed_until=prior_observed_until,
                cur_observed_until=current_observed_until,
                prev_status=prev_status,
            )
        )
        home_oid = str(mr.get("home_org_id") or "").strip()
        away_oid = str(mr.get("away_org_id") or "").strip()
        m_orgs = [x for x in (home_oid, away_oid) if x]
        m_season = str(mr.get("season") or "").strip()
        home_brief = format_standing_brief(standings_by_org_season.get((home_oid.upper(), m_season))) if home_oid else None
        away_brief = format_standing_brief(standings_by_org_season.get((away_oid.upper(), m_season))) if away_oid else None
        kp_val = mr.get("key_players")
        if not kp_val and _kp_logs_by_gid:
            from .game_stats import compute_match_key_players
            kp_val = compute_match_key_players(mr, _kp_logs_by_gid.get(gid, ()))
        home_name = str(mr.get("home_team") or home_oid or "").strip()
        away_name = str(mr.get("away_team") or away_oid or "").strip()
        rev_suffix = f":{cur_rev_sha[:8]}" if (is_stat_corr and cur_rev_sha) else ""
        if is_stat_corr:
            corr_summary = f"CBA官方技术统计修正：{home_name} vs {away_name}（{cur_scores[0]}-{cur_scores[1]}）"
            stat_corrections_by_game_id[gid] = {
                "game_id": gid,
                "is_stat_correction": True,
                "prior_stats_revision_sha256": prior_rev_sha,
                "stats_revision_sha256": cur_rev_sha,
                "summary_zh": corr_summary,
            }
        else:
            corr_summary = f"{home_name} vs {away_name} ({cur_scores[0]}-{cur_scores[1]})".strip()
        _append_change(
            {
                "change_id": f"match_results:{gid}:{change_type.lower()}:{cur_scores[0]}-{cur_scores[1]}{rev_suffix}",
                "domain": "match_results",
                "game_id": gid,
                "item_id": gid,
                "season": m_season or None,
                "match_type": mr.get("match_type"),
                "home_org_id": home_oid or None,
                "away_org_id": away_oid or None,
                "home_team_name": home_name or None,
                "away_team_name": away_name or None,
                "home_score": cur_scores[0],
                "away_score": cur_scores[1],
                "home_standing_brief": home_brief,
                "away_standing_brief": away_brief,
                "key_players": kp_val,
                "title": f"{home_name} vs {away_name} ({cur_scores[0]}-{cur_scores[1]})".strip(),
                "summary_zh": corr_summary,
                "organization_ids": m_orgs,
                "occurred_at": occ,
                "ingested_at": ing,
                "visibility": "public_safe",
                "evidence_grade": "A",
                "source_badge": "[A·CBA官方数据]",
                "epistemic_status": "CANONICAL_FACT",
                "change_type": change_type,
                "change_kind": ck,
                "classification": ck,
                "is_stat_correction": is_stat_corr,
                "prior_stats_revision_sha256": prior_rev_sha if is_stat_corr else None,
                "stats_revision_sha256": cur_rev_sha,
                **({"correction_subtype": "OFFICIAL_BOXSCORE_REVISION", "correction_kind": "STAT_CORRECTION"} if is_stat_corr else {}),
                "since_generation_id": prior_generation_id,
            }
        )

    for gl in current_game_logs or ():
        if not isinstance(gl, Mapping):
            continue
        rid = str(gl.get("record_id") or "").strip()
        sup = str(gl.get("supersedes_record_id") or "").strip()
        if not (rid and sup) or rid in prior_game_log_ids:
            continue
        occ = gl.get("game_date") or gl.get("occurred_at")
        ing = gl.get("captured_at") or (gl.get("provenance") or {}).get("captured_at")
        _append_change(
            {
                "change_id": f"game_stat_revisions:{rid}",
                "domain": "game_stat_revisions",
                "item_id": rid,
                "game_id": gl.get("game_id"),
                "person_uid": gl.get("person_uid"),
                "supersedes_record_id": sup,
                "title": f"{gl.get('player_name') or gl.get('person_uid') or rid} ({gl.get('game_id') or ''})".strip(),
                "organization_ids": [str(gl.get("team_id") or "").strip()] if gl.get("team_id") else [],
                "occurred_at": occ,
                "ingested_at": ing,
                "visibility": _stat_visibility(gl),
                "change_type": "GAME_STAT_REVISION",
                "change_kind": "HISTORICAL_BACKFILL",
                "classification": "HISTORICAL_BACKFILL",
                "since_generation_id": prior_generation_id,
            }
        )

    if prior_generation_id is not None:
        for sp in current_social_posts or ():
            if not isinstance(sp, Mapping):
                continue
            pid = str(sp.get("post_id") or sp.get("record_id") or "").strip()
            if not pid:
                continue
            sp_key = f"social_posts:{pid}"
            sp_orgs = [str(sp.get("organization_id")).strip()] if sp.get("organization_id") else []
            sp_targets = [*sp_orgs, *( [str(sp.get("person_uid")).strip()] if sp.get("person_uid") else [] )]
            if sp_key in current_deleted_keys or any(f"org:social_posts:{o}" in current_deleted_keys for o in sp_orgs):
                continue
            sp_rev_chs = {
                str(ch).strip()
                for op in (revocations or ())
                if _op_applies(op, "social_post", pid, sp_targets)
                or _op_applies(op, "social_posts", pid, sp_targets)
                for ch in (op.get("channels") or ("mcp_public", "public_site"))
                if str(ch).strip()
            }
            if sp_rev_chs:
                current_revoked_channels.setdefault(sp_key, set()).update(sp_rev_chs)
            sp_vis = _doc_visibility(sp)
            if "mcp_public" in sp_rev_chs and sp_vis == "public_safe":
                current_item_visibility[sp_key] = "club_media"
            else:
                current_item_visibility[sp_key] = sp_vis
            cur_digest = _record_digest(sp)
            prev_digest = prior_social_hashes.get(pid)
            if prev_digest == cur_digest:
                continue
            is_correction = prev_digest is not None
            occ = sp.get("published_at") or sp.get("occurred_at") or sp.get("created_at")
            ing = sp.get("ingested_at") or sp.get("captured_at") or occ
            ck = (
                "HISTORICAL_BACKFILL"
                if is_correction
                else _classify_change_temporal(
                    occurred_raw=occ,
                    ingested_raw=ing,
                    prev_observed_until=prior_observed_until,
                    cur_observed_until=current_observed_until,
                )
            )
            sp_grade, sp_badge, _ = classify_evidence_grade_and_badge(sp, domain="social_posts")
            _append_change(
                {
                    "change_id": f"social_posts:{pid}" + (f":correction:{cur_digest[:8]}" if is_correction else ""),
                    "domain": "social_posts",
                    "item_id": pid,
                    "post_id": pid,
                    "record_id": pid,
                    "person_uid": sp.get("person_uid"),
                    "platform": sp.get("platform"),
                    "title": str(sp.get("content") or pid)[:120],
                    "organization_ids": sp_orgs,
                    "occurred_at": occ,
                    "ingested_at": ing,
                    "visibility": current_item_visibility.get(sp_key, sp_vis),
                    "evidence_grade": sp_grade,
                    "source_badge": sp_badge,
                    "epistemic_status": "SELF_STATEMENT",
                    "change_type": "CORRECTION" if is_correction else "ADDED",
                    "change_kind": ck,
                    "classification": ck,
                    "since_generation_id": prior_generation_id,
                }
            )

    new_chunks_count = sum(
        1
        for ch in (current_evidence_chunks or ())
        if isinstance(ch, Mapping)
        and str(ch.get("chunk_id") or "").strip()
        and (previous_dir is None or str(ch.get("chunk_id") or "").strip() not in prior_chunk_ids)
    )
    has_rce_backfill = False
    for rce in current_roster_change_events or ():
        if not isinstance(rce, Mapping):
            continue
        eid = str(rce.get("event_id") or "").strip()
        if not eid:
            continue
        rce_key = f"roster_change_events:{eid}"
        rce_orgs = [str(rce["organization_id"]).strip()] if rce.get("organization_id") else []
        if rce_key in current_deleted_keys or any(f"org:roster_change_events:{o}" in current_deleted_keys for o in rce_orgs):
            continue
        is_hist_bf = bool(rce.get("is_historical_backfill") is True)
        if prior_generation_id is None:
            if is_hist_bf:
                has_rce_backfill = True
            continue
        cur_rce_digest = _record_digest(rce)
        prev_rce_digest = prior_rce_hashes.get(eid)
        if prev_rce_digest == cur_rce_digest:
            continue
        is_rce_corr = prev_rce_digest is not None
        if is_hist_bf:
            has_rce_backfill = True
        rce_ck = "HISTORICAL_BACKFILL" if (is_hist_bf or is_rce_corr) else "NEWLY_OCCURRED"
        _append_change(
            {
                "change_id": f"roster_change_events:{eid}" + (f":correction:{cur_rce_digest[:8]}" if is_rce_corr else ""),
                "domain": "roster_change_events",
                "item_id": eid,
                "record_id": eid,
                "person_uid": rce.get("person_uid"),
                "organization_ids": rce_orgs,
                "occurred_at": rce.get("event_date"),
                "ingested_at": current_observed_until,
                "visibility": "public_safe",
                "epistemic_status": "OFFICIAL_FACT",
                "change_type": "CORRECTION" if is_rce_corr else "ADDED",
                "change_kind": rce_ck,
                "classification": rce_ck,
                "since_generation_id": prior_generation_id,
            }
        )
    generation_kind = (
        "BULK_HISTORICAL_INGEST"
        if (
            new_chunks_count >= 100
            or has_rce_backfill
            or has_historical_season_gamelog_backfill
            or has_historical_season_stats_backfill
        )
        else "INCREMENTAL"
    )
    if previous_dir is None:
        uid_redirect_map = {}
        suppressed_anchor_bindings_count = 0
        suppressed_metadata_refreshes_count = 0
    elif prior_generation_id is None:
        uid_redirect_map = {}
        suppressed_anchor_bindings_count = 0
        suppressed_metadata_refreshes_count = 0

    if (
        previous_dir is not None
        and isinstance(prev_ledger, Mapping)
        and not newly_occurred
        and not historical_backfills
        and not revoked_since_prior
        and prior_observed_until == current_observed_until
        and prior_rights_gen == current_public_rights_generation
        and not current_deleted_keys
        and current_deleted_keys == prior_deleted_snapshot
        and not current_revoked_channels
        and not uid_redirect_map
        and new_chunks_count == 0
        and not prev_ledger.get("newly_occurred_changes")
        and not prev_ledger.get("historical_backfills_and_corrections")
    ):
        return dict(prev_ledger)

    generation_edges = generation_edges[-31:]
    latest_edge = {
        "from_generation_id": prior_generation_id,
        "to_generation_id": None,
        "prior_observed_until": prior_observed_until,
        "current_observed_until": current_observed_until,
        "newly_occurred_changes": newly_occurred,
        "historical_backfills_and_corrections": historical_backfills,
        "stat_corrections_by_game_id": stat_corrections_by_game_id,
        "game_stats_revision_sha256_by_gid": current_game_rev_by_gid,
    }

    return {
        "schema": "cba-kb.changes-ledger.v1",
        "generation_kind": generation_kind,
        "uid_redirect_map": uid_redirect_map,
        "suppressed_anchor_bindings_count": suppressed_anchor_bindings_count,
        "suppressed_metadata_refreshes_count": suppressed_metadata_refreshes_count,
        "prior_generation_id": prior_generation_id,
        "prior_observed_until": prior_observed_until,
        "current_observed_until": current_observed_until,
        "prior_public_rights_generation": prior_rights_gen,
        "current_public_rights_generation": current_public_rights_generation,
        "revoked_since_prior": revoked_since_prior,
        "revoked_generations": revoked_generations,
        "current_revoked_channels": {k: sorted(v) for k, v in sorted(current_revoked_channels.items()) if v},
        "current_deleted_keys": sorted(current_deleted_keys),
        "current_item_visibility": dict(sorted(current_item_visibility.items())),
        "generation_edges": generation_edges,
        "latest_edge": latest_edge,
        "newly_occurred_changes": newly_occurred,
        "historical_backfills_and_corrections": historical_backfills,
        "stat_corrections_by_game_id": stat_corrections_by_game_id,
        "game_stats_revision_sha256_by_gid": current_game_rev_by_gid,
    }


def query_changes_ledger(
    ledger: Mapping[str, Any],
    *,
    tier: str,
    current_generation_id: str,
    club_registry: ClubRegistry,
    since_generation_id: Optional[str] = None,
    domain: Optional[str] = None,
    club: Optional[str] = None,
    limit: int = 50,
    cursor: Optional[str] = None,
    revoked_channels_override: Mapping[str, Iterable[str]] | None = None,
    visibility_override: Mapping[str, str] | None = None,
    deleted_keys_override: Iterable[str] = (),
) -> Dict[str, Any]:
    """Filter and paginate changes_ledger by tier, domain, club, and validated since_generation_id."""
    allowed_vis = _VISIBLE_TIERS_MAP.get(tier, ("public_safe",))
    target_oid: Optional[str] = None
    if club:
        res = club_registry.resolve_search(str(club).strip())
        target_oid = res.organization_id

    deleted_keys: Set[str] = {
        str(k).strip() for k in (ledger.get("current_deleted_keys") or ()) if str(k).strip()
    } | {str(k).strip() for k in (deleted_keys_override or ()) if str(k).strip()}

    ledger_revoked: Dict[str, Set[str]] = {}
    for k, chs in (ledger.get("current_revoked_channels") or {}).items():
        if isinstance(k, str) and isinstance(chs, (list, tuple, set)):
            ledger_revoked[k] = {str(c).strip() for c in chs if str(c).strip()}
    for k, chs in (revoked_channels_override or {}).items():
        if isinstance(k, str):
            ledger_revoked.setdefault(k, set()).update(str(c).strip() for c in chs if str(c).strip())

    ledger_vis: Dict[str, str] = {}
    for k, v in (ledger.get("current_item_visibility") or {}).items():
        if isinstance(k, str) and isinstance(v, str) and v.strip():
            ledger_vis[k] = v.strip().lower()
    for k, v in (visibility_override or {}).items():
        if isinstance(k, str) and isinstance(v, str) and v.strip():
            ledger_vis[k] = v.strip().lower()

    def _keep(item: Mapping[str, Any]) -> bool:
        i_dom = str(item.get("domain") or "").strip()
        i_id = str(item.get("item_id") or "").strip()
        i_key = f"{i_dom}:{i_id}"
        i_orgs = [str(o).strip() for o in (item.get("organization_ids") or ()) if str(o).strip()]
        if i_key in deleted_keys or any(f"org:{i_dom}:{o}" in deleted_keys for o in i_orgs):
            return False
        rev_chs: Set[str] = set(ledger_revoked.get(i_key, ()))
        for o in i_orgs:
            rev_chs.update(ledger_revoked.get(f"org:{i_dom}:{o}", ()))
        if tier == "public" and ("mcp_public" in rev_chs or "public_site" in rev_chs):
            return False
        if tier == "club_media" and "club_media" in rev_chs:
            return False
        eff_vis = ledger_vis.get(i_key) or str(item.get("visibility") or "internal_full").lower()
        if eff_vis not in allowed_vis:
            return False
        if domain and i_dom != str(domain).strip():
            return False
        if target_oid and target_oid not in i_orgs:
            return False
        return True

    lim = max(1, min(200, int(limit or 50)))
    off = 0
    if cursor:
        try:
            off = max(0, int(str(cursor).strip()))
        except ValueError:
            raise ValueError("INVALID_CHANGES_CURSOR") from None

    edges: List[Dict[str, Any]] = [
        dict(e) for e in (ledger.get("generation_edges") or ()) if isinstance(e, Mapping)
    ]
    latest_edge_raw = ledger.get("latest_edge")
    if isinstance(latest_edge_raw, Mapping):
        latest_edge = dict(latest_edge_raw)
    else:
        latest_edge = {
            "from_generation_id": ledger.get("prior_generation_id"),
            "to_generation_id": current_generation_id,
            "prior_observed_until": ledger.get("prior_observed_until"),
            "current_observed_until": ledger.get("current_observed_until"),
            "newly_occurred_changes": list(ledger.get("newly_occurred_changes") or ()),
            "historical_backfills_and_corrections": list(ledger.get("historical_backfills_and_corrections") or ()),
        }
    latest_edge["to_generation_id"] = current_generation_id
    all_edges = [*edges, latest_edge]

    raw_since = str(since_generation_id or "").strip() or None
    effective_since = raw_since or ledger.get("prior_generation_id")
    effective_prior_obs = ledger.get("prior_observed_until")

    if raw_since and raw_since == current_generation_id:
        selected_newly: List[Dict[str, Any]] = []
        selected_backfills: List[Dict[str, Any]] = []
        effective_prior_obs = ledger.get("current_observed_until") or ledger.get("prior_observed_until")
    elif raw_since is not None:
        match_idx = next(
            (i for i, e in enumerate(all_edges) if str(e.get("from_generation_id") or "") == raw_since),
            None,
        )
        if match_idx is None:
            raise ValueError(f"UNKNOWN_SINCE_GENERATION_ID:{raw_since}")
        effective_prior_obs = all_edges[match_idx].get("prior_observed_until") or ledger.get("prior_observed_until")
        selected_newly = []
        selected_backfills = []
        merged_by_entity: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for edge in all_edges[match_idx:]:
            for x in (
                *(edge.get("newly_occurred_changes") or ()),
                *(edge.get("historical_backfills_and_corrections") or ()),
            ):
                if not isinstance(x, Mapping):
                    continue
                ekey = (
                    str(x.get("domain") or "").strip(),
                    str(x.get("item_id") or x.get("change_id") or "").strip(),
                )
                merged_by_entity[ekey] = dict(x)
        for x in merged_by_entity.values():
            if not _keep(x):
                continue
            if str(x.get("change_kind") or "") == "NEWLY_OCCURRED":
                selected_newly.append(x)
            else:
                selected_backfills.append(x)
    else:
        selected_newly = [dict(x) for x in (ledger.get("newly_occurred_changes") or ()) if isinstance(x, Mapping) and _keep(x)]
        selected_backfills = [dict(x) for x in (ledger.get("historical_backfills_and_corrections") or ()) if isinstance(x, Mapping) and _keep(x)]

    def _enrich_item_grade(item: Dict[str, Any]) -> Dict[str, Any]:
        if not (
            item.get("evidence_grade")
            and item.get("source_badge")
            and item.get("epistemic_status")
        ):
            g, b, ep = classify_evidence_grade_and_badge(item, domain=item.get("domain"))
            item.setdefault("evidence_grade", g)
            item.setdefault("source_badge", b)
            item.setdefault("epistemic_status", ep)
        return item

    newly_page = [_enrich_item_grade(x) for x in selected_newly[off : off + lim]]
    backfill_page = [_enrich_item_grade(x) for x in selected_backfills[off : off + lim]]
    all_corrections = [
        {**x, "change_kind": "STAT_CORRECTION", "classification": "STAT_CORRECTION"}
        for x in backfill_page
        if str(x.get("change_kind") or "") == "STAT_CORRECTION"
        or str(x.get("change_type") or "") == "CORRECTION"
        or x.get("is_stat_correction") is True
    ]
    total_corr_cnt = sum(
        1 for x in selected_backfills
        if str(x.get("change_kind") or "") == "STAT_CORRECTION"
        or str(x.get("change_type") or "") == "CORRECTION"
        or x.get("is_stat_correction") is True
    )
    has_more = (off + lim) < max(len(selected_newly), len(selected_backfills))
    next_cursor = str(off + lim) if has_more else None

    return {
        "since_generation_id": effective_since,
        "current_generation_id": current_generation_id,
        "prior_observed_until": effective_prior_obs,
        "generation_kind": ledger.get("generation_kind") or "INCREMENTAL",
        "uid_redirect_map": dict(ledger.get("uid_redirect_map") or {}),
        "suppressed_anchor_bindings_count": int(ledger.get("suppressed_anchor_bindings_count") or 0),
        "newly_occurred_changes": newly_page,
        "historical_backfills_and_corrections": backfill_page,
        "corrections": all_corrections,
        "total_newly_occurred": len(selected_newly),
        "total_historical_backfills": len(selected_backfills),
        "total_corrections": total_corr_cnt,
        "next_cursor": next_cursor,
        "truncated": has_more,
    }
