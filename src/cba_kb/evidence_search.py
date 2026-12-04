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
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .club_registry import _CLUB_SPECS, ClubRegistry
from .mcp_auth import TIER_RANK

_CJK_SEQ_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOK_RE = re.compile(r"[a-z0-9_]+")
_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_VISIBLE_TIERS_MAP: Dict[str, Tuple[str, ...]] = {
    "public": ("public_safe",),
    "club_media": ("public_safe", "club_media"),
    "club_scout": ("public_safe", "club_media", "internal_full"),
    "owner": ("public_safe", "club_media", "internal_full"),
}

_FTS5_AVAILABLE: Optional[bool] = None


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


def _doc_visibility(row: Mapping[str, Any]) -> str:
    raw_vis = str(row.get("visibility") or "").strip().lower()
    if raw_vis in ("public_safe", "club_media", "internal_full"):
        return raw_vis
    vp = row.get("visibility_policy")
    if isinstance(vp, Mapping):
        if vp.get("public_export_allowed") is True:
            return "public_safe"
        if vp.get("public_export_allowed") is False:
            return "internal_full"
    rights = row.get("rights")
    if isinstance(rights, Mapping):
        if rights.get("public_export_allowed") is True:
            return "public_safe"
        if rights.get("public_export_allowed") is False:
            return "internal_full"
    return "internal_full"


def tier_can_access_doc(doc: Mapping[str, Any], tier: str) -> bool:
    """Pre-scoring tier admissibility check for evidence documents."""
    if tier not in TIER_RANK:
        return False
    vis = str(doc.get("visibility") or "internal_full").strip().lower()
    allowed_vis = _VISIBLE_TIERS_MAP.get(tier, ("public_safe",))
    if vis not in allowed_vis:
        return False
    ep = str(doc.get("epistemic_status") or "").strip().upper()
    if tier == "public":
        if ep in ("NEEDS_SOURCE", "INTERNAL_CLUE"):
            return False
        sk = str(doc.get("source_kind") or "").strip().lower()
        if sk in ("unreferenced_encyclopedia", "internal_memo", "internal_note"):
            return False
    return True


def build_evidence_corpus_records(
    *,
    stories: Sequence[Mapping[str, Any]] = (),
    official_events_rows: Sequence[Mapping[str, Any]] = (),
    evidence_files: Mapping[str, bytes] | None = None,
    club_honors: Mapping[str, Any] | None = None,
) -> List[Dict[str, Any]]:
    """Build tier-tagged, paragraph-indexed evidence corpus records for sharded MCP search/read."""
    ev_by_sha: Dict[str, str] = {}
    if evidence_files:
        for rel_path, blob in evidence_files.items():
            norm = rel_path.replace("\\", "/")
            if norm.startswith("evidence/") and norm.endswith(".txt"):
                sha = Path(norm).stem.lower()
                try:
                    ev_by_sha[sha] = blob.decode("utf-8", errors="replace")
                except Exception:
                    continue

    docs_by_id: Dict[str, Dict[str, Any]] = {}
    seen_shas: Set[str] = set()

    for idx, st in enumerate(stories or ()):
        if not isinstance(st, Mapping):
            continue
        c_src = st.get("canonical_source") if isinstance(st.get("canonical_source"), Mapping) else {}
        src_id = str(c_src.get("source_id") or st.get("story_id") or f"story-{idx}").strip()
        raw_sha = str(c_src.get("raw_sha256") or st.get("raw_sha256") or "").strip().lower()
        vis = _doc_visibility(st)
        src_kind = str(c_src.get("source_kind") or "").strip()
        if vis == "internal_full":
            ep_status = "INTERNAL_CLUE"
        elif src_kind.lower() in ("official_press_release", "club_official", "league_official"):
            ep_status = "CLUB_OFFICIAL"
        else:
            ep_status = "ATTRIBUTED_STATEMENT"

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

        docs_by_id[src_id] = {
            "schema": "cba-kb.evidence-doc.v1",
            "source_id": src_id,
            "story_id": st.get("story_id"),
            "title": str(c_src.get("title") or st.get("title") or src_id).strip(),
            "published_at": str(st.get("published_at") or st.get("occurred_date") or "").strip() or None,
            "occurred_at": str(st.get("occurred_at") or st.get("occurred_date") or "").strip() or None,
            "ingested_at": str(st.get("ingested_at") or "").strip() or None,
            "source_url": str(c_src.get("url") or "").strip() or None,
            "source_kind": src_kind or None,
            "publisher": str(c_src.get("publisher") or "").strip() or None,
            "raw_sha256": raw_sha or None,
            "visibility": vis,
            "epistemic_status": ep_status,
            "organization_ids": [str(x).strip() for x in (st.get("organization_ids") or ()) if str(x).strip()],
            "person_uids": [
                str(p.get("person_uid")).strip()
                for p in (st.get("participants") or ())
                if isinstance(p, Mapping) and p.get("person_uid")
            ],
            "paragraphs": paragraphs,
        }

    for ev_row in official_events_rows or ():
        if not isinstance(ev_row, Mapping):
            continue
        eid = str(ev_row.get("event_id") or "").strip()
        rev = str(ev_row.get("revision_id") or "1").strip()
        if not eid:
            continue
        src_id = f"event:{eid}:{rev}"
        raw_sha = str(ev_row.get("raw_sha256") or "").strip().lower()
        vis = _doc_visibility(ev_row)
        paras: List[str] = []
        if raw_sha and raw_sha in ev_by_sha:
            seen_shas.add(raw_sha)
            paras = _split_paragraphs(ev_by_sha[raw_sha])
        if not paras:
            paras = [str(x).strip() for x in (ev_row.get("title"), ev_row.get("summary"), ev_row.get("details")) if x and str(x).strip()]
        docs_by_id[src_id] = {
            "schema": "cba-kb.evidence-doc.v1",
            "source_id": src_id,
            "title": str(ev_row.get("title") or ev_row.get("summary") or src_id).strip(),
            "published_at": str(ev_row.get("occurred_date") or "").strip() or None,
            "occurred_at": str(ev_row.get("occurred_date") or "").strip() or None,
            "source_url": str(ev_row.get("source_url") or "").strip() or None,
            "source_kind": "official_event",
            "raw_sha256": raw_sha or None,
            "visibility": vis,
            "epistemic_status": "FACT" if vis == "public_safe" else "INTERNAL_CLUE",
            "organization_ids": [str(x).strip() for x in (ev_row.get("organization_ids") or ()) if str(x).strip()],
            "person_uids": [str(x).strip() for x in (ev_row.get("person_uids") or ()) if str(x).strip()],
            "paragraphs": paras,
        }

    # Honors summaries (public_safe when source_url present)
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
                txt = " ".join(
                    str(item.get(k) or "").strip()
                    for k in ("season", "season_team_name", "award_name", "player_name", "team_name", "finals_mvp")
                    if item.get(k)
                )
                if txt:
                    docs_by_id[src_id] = {
                        "schema": "cba-kb.evidence-doc.v1",
                        "source_id": src_id,
                        "title": f"{oid} 荣誉记录",
                        "published_at": None,
                        "source_url": s_url or None,
                        "source_kind": "official_record",
                        "raw_sha256": r_sha or None,
                        "visibility": "public_safe" if s_url else "internal_full",
                        "epistemic_status": "FACT",
                        "organization_ids": [str(oid)],
                        "person_uids": [],
                        "paragraphs": [txt],
                    }

    # Remaining unlinked raw evidence files -> internal_full only (never leaked to public)
    for sha, text in sorted(ev_by_sha.items()):
        if sha in seen_shas:
            continue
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
                "visibility": "internal_full",
                "epistemic_status": "INTERNAL_CLUE",
                "organization_ids": [],
                "person_uids": [],
                "paragraphs": paras,
            }

    return [docs_by_id[k] for k in sorted(docs_by_id)]


def _build_domain_vocab(
    club_registry: ClubRegistry,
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
            if isinstance(sec_map, Mapping):
                for term, info in sec_map.items():
                    t_clean = str(term or "").strip()
                    if t_clean:
                        entities.add(t_clean)
                        if isinstance(info, Mapping) and info.get("organization_id"):
                            oid = str(info["organization_id"]).strip()
                            cand = club_registry.get_candidate(oid)
                            if cand is not None:
                                grp = synonym_groups.get(cand.canonical_name.casefold(), set())
                                synonym_groups.setdefault(t_clean.casefold(), set()).update(grp)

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
    parts = [p.strip() for p in re.split(r"[\s,，、;；]+", query.strip()) if p.strip()]
    if not parts:
        return []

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
    club_registry: ClubRegistry,
    persons: Sequence[Mapping[str, Any]] = (),
    pinyin_lookup: Mapping[str, Any] | None = None,
    limit: int = 10,
    cursor: Optional[str] = None,
) -> Dict[str, Any]:
    """Search evidence corpus with Pre-Scoring Tier Gate and stdlib FTS5/BM25 ranking."""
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
        for p_idx, p_txt in enumerate(paras):
            combined_txt = f"{doc.get('title') or ''} {p_txt}" if p_idx == 0 else p_txt
            toks = tokenize_zh_basketball(combined_txt, domain_entities=domain_entities)
            para_records.append(
                {
                    "doc": doc,
                    "paragraph_index": p_idx,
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

    ranked_all = sorted(
        scored_by_source.values(),
        key=lambda item: (-item[0], str(item[1]["doc"]["source_id"])),
    )
    total_matches = len(ranked_all)
    page_items = ranked_all[offset : offset + limit_int]
    next_cursor = str(offset + limit_int) if (offset + limit_int) < total_matches else None

    matches: List[Dict[str, Any]] = []
    for score, rec in page_items:
        doc = rec["doc"]
        p_txt = rec["text"]
        snippet = p_txt if len(p_txt) <= 220 else (p_txt[:217] + "...")
        matches.append(
            {
                "source_id": doc["source_id"],
                "title": doc.get("title"),
                "published_at": doc.get("published_at"),
                "epistemic_status": doc.get("epistemic_status") or "ATTRIBUTED_STATEMENT",
                "snippet": snippet,
                "paragraph_index": rec["paragraph_index"],
                "page_number": rec["paragraph_index"] + 1,
                "source_url": doc.get("source_url"),
                "score": round(float(score), 4),
            }
        )

    return {
        "query": q_clean,
        "matches": matches,
        "results": matches,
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
    page_number: Optional[int] = None,
    context_window: int = 1,
) -> Dict[str, Any]:
    """Read target paragraph/page plus surrounding context window from an evidence document."""
    sid = str(source_id or "").strip()
    if not sid:
        raise ValueError("SOURCE_ID_REQUIRED")

    target_doc: Optional[Mapping[str, Any]] = None
    for d in docs:
        if isinstance(d, Mapping) and str(d.get("source_id") or "").strip() == sid:
            target_doc = d
            break

    if target_doc is None or not tier_can_access_doc(target_doc, tier):
        raise ValueError(f"EVIDENCE_NOT_FOUND_OR_FORBIDDEN:{sid}")

    paras = [str(p) for p in (target_doc.get("paragraphs") or ()) if str(p).strip()]
    if not paras and target_doc.get("title"):
        paras = [str(target_doc["title"])]

    cw = max(0, min(5, int(context_window if context_window is not None else 1)))
    if paragraph_index is not None:
        idx = max(0, min(len(paras) - 1, int(paragraph_index))) if paras else 0
    elif page_number is not None:
        idx = max(0, min(len(paras) - 1, int(page_number) - 1)) if paras else 0
    else:
        idx = 0

    if paras:
        lo = max(0, idx - cw)
        hi = min(len(paras) - 1, idx + cw)
        out_paras = [{"paragraph_index": i, "text": paras[i]} for i in range(lo, hi + 1)]
    else:
        out_paras = []

    return {
        "source_id": sid,
        "title": target_doc.get("title"),
        "published_at": target_doc.get("published_at"),
        "epistemic_status": target_doc.get("epistemic_status") or "ATTRIBUTED_STATEMENT",
        "source_url": target_doc.get("source_url"),
        "paragraph_index": idx,
        "page_number": idx + 1,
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


def _classify_change_temporal(
    *,
    occurred_raw: Any,
    published_raw: Any,
    ingested_raw: Any,
    prev_observed_until: Optional[str],
    cur_observed_until: Optional[str],
) -> str:
    """Four-time classification: strictly separate NEWLY_OCCURRED from HISTORICAL_BACKFILL."""
    occ_day = _parse_iso_day(occurred_raw) or _parse_iso_day(published_raw)
    cur_obs = _parse_iso_day(cur_observed_until)
    prev_obs = _parse_iso_day(prev_observed_until)
    ing_day = _parse_iso_day(ingested_raw)

    if occ_day is None:
        # Undated records MUST never masquerade as newly occurred breaking news
        return "HISTORICAL_BACKFILL"
    if prev_obs is not None and occ_day < prev_obs:
        return "HISTORICAL_BACKFILL"
    anchor = cur_obs or ing_day
    if anchor is not None and (anchor - occ_day).days > 45:
        return "HISTORICAL_BACKFILL"
    return "NEWLY_OCCURRED"


def build_changes_ledger(
    *,
    previous_dir: Optional[Path],
    current_stories: Sequence[Mapping[str, Any]],
    current_master_rows: Sequence[Mapping[str, Any]],
    current_foreign_rows: Sequence[Mapping[str, Any]],
    current_official_events: Sequence[Mapping[str, Any]],
    current_observed_until: str,
    current_public_rights_generation: Optional[str],
    revocations: Sequence[Mapping[str, Any]] = (),
    deletions: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Build cross-generation changes ledger separating newly occurred vs historical backfills."""
    prior_generation_id: Optional[str] = None
    prior_observed_until: Optional[str] = None
    prior_rights_gen: Optional[str] = None
    prev_ledger: Optional[Mapping[str, Any]] = None
    revoked_generations: List[str] = []
    prior_story_ids: Set[str] = set()
    prior_master_keys: Set[str] = set()
    prior_foreign_keys: Set[str] = set()
    prior_event_keys: Set[Tuple[str, str]] = set()

    if previous_dir is not None and previous_dir.is_dir():
        prev_manifest_path = previous_dir / "shards" / "shard_manifest.json"
        if prev_manifest_path.is_file():
            try:
                blob = prev_manifest_path.read_bytes()
                prior_generation_id = f"gen-{hashlib.sha256(blob).hexdigest()[:12]}"
                p_man = json.loads(blob.decode("utf-8"))
                prior_rights_gen = p_man.get("public_rights_generation")
            except (OSError, ValueError):
                pass
        prev_cp = previous_dir / "staging" / "operational_checkpoint.json"
        if prev_cp.is_file():
            try:
                prior_observed_until = str(json.loads(prev_cp.read_text(encoding="utf-8")).get("observed_until") or "").strip() or None
            except (OSError, ValueError):
                pass
        prev_cl = previous_dir / "staging" / "changes_ledger.json"
        if prev_cl.is_file():
            try:
                prev_ledger = json.loads(prev_cl.read_text(encoding="utf-8"))
                if isinstance(prev_ledger, Mapping):
                    for rg in prev_ledger.get("revoked_generations") or ():
                        if isinstance(rg, str) and rg not in revoked_generations:
                            revoked_generations.append(rg)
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

        for st in _read_prev_jsonl("story_records.jsonl"):
            if st.get("story_id"):
                prior_story_ids.add(str(st["story_id"]))
        for mr in _read_prev_jsonl("master_rows.jsonl"):
            if mr.get("record_key"):
                prior_master_keys.add(str(mr["record_key"]))
        for fr in _read_prev_jsonl("foreign_rows.jsonl"):
            if fr.get("record_key"):
                prior_foreign_keys.add(str(fr["record_key"]))
        for ev in _read_prev_jsonl("official_events.jsonl"):
            if ev.get("event_id"):
                prior_event_keys.add((str(ev["event_id"]), str(ev.get("revision_id") or "")))

    revoked_since_prior = bool(
        revocations
        or deletions
        or (prior_generation_id and prior_rights_gen != current_public_rights_generation)
    )
    if prior_generation_id and revoked_since_prior and prior_generation_id not in revoked_generations:
        revoked_generations.append(prior_generation_id)

    newly_occurred: List[Dict[str, Any]] = []
    historical_backfills: List[Dict[str, Any]] = []

    def _append_change(entry: Dict[str, Any]) -> None:
        if entry["change_kind"] == "NEWLY_OCCURRED":
            newly_occurred.append(entry)
        else:
            historical_backfills.append(entry)

    if prior_generation_id is not None:
        for st in current_stories:
            if not isinstance(st, Mapping):
                continue
            sid = str(st.get("story_id") or "").strip()
            if not sid or sid in prior_story_ids:
                continue
            occ = st.get("occurred_at") or st.get("occurred_date")
            pub = st.get("published_at")
            ing = st.get("ingested_at")
            ck = _classify_change_temporal(
                occurred_raw=occ,
                published_raw=pub,
                ingested_raw=ing,
                prev_observed_until=prior_observed_until,
                cur_observed_until=current_observed_until,
            )
            _append_change(
                {
                    "change_id": f"story:{sid}",
                    "domain": "stories",
                    "item_id": sid,
                    "title": st.get("title"),
                    "organization_ids": list(st.get("organization_ids") or ()),
                    "occurred_at": occ or pub,
                    "ingested_at": ing,
                    "visibility": _doc_visibility(st),
                    "change_kind": ck,
                    "classification": ck,
                    "since_generation_id": prior_generation_id,
                }
            )

        for ev in current_official_events:
            if not isinstance(ev, Mapping):
                continue
            eid = str(ev.get("event_id") or "").strip()
            rev = str(ev.get("revision_id") or "").strip()
            if not eid or (eid, rev) in prior_event_keys:
                continue
            occ = ev.get("occurred_date")
            ing = ev.get("known_time") or ev.get("ingested_at")
            ck = _classify_change_temporal(
                occurred_raw=occ,
                published_raw=occ,
                ingested_raw=ing,
                prev_observed_until=prior_observed_until,
                cur_observed_until=current_observed_until,
            )
            _append_change(
                {
                    "change_id": f"event:{eid}:{rev}",
                    "domain": "official_events",
                    "item_id": eid,
                    "title": ev.get("title") or ev.get("summary"),
                    "organization_ids": list(ev.get("organization_ids") or ()),
                    "occurred_at": occ,
                    "ingested_at": ing,
                    "visibility": _doc_visibility(ev),
                    "change_kind": ck,
                    "classification": ck,
                    "since_generation_id": prior_generation_id,
                }
            )

        for dom_name, rows, prev_keys in (
            ("domestic_registrations", current_master_rows, prior_master_keys),
            ("foreign_registrations", current_foreign_rows, prior_foreign_keys),
        ):
            for r in rows:
                if not isinstance(r, Mapping):
                    continue
                rk = str(r.get("record_key") or "").strip()
                if not rk or rk in prev_keys:
                    continue
                occ = r.get("occurred_at") or r.get("effective_at") or r.get("published_at")
                ing = r.get("ingested_at")
                ck = _classify_change_temporal(
                    occurred_raw=occ,
                    published_raw=r.get("published_at"),
                    ingested_raw=ing,
                    prev_observed_until=prior_observed_until,
                    cur_observed_until=current_observed_until,
                )
                oid = str(r.get("organization_id") or "").strip()
                _append_change(
                    {
                        "change_id": f"{dom_name}:{rk}",
                        "domain": dom_name,
                        "item_id": rk,
                        "title": str(r.get("player_zh") or r.get("player") or r.get("canonical_name") or rk),
                        "organization_ids": [oid] if oid else [],
                        "occurred_at": occ,
                        "ingested_at": ing,
                        "visibility": "public_safe",
                        "change_kind": ck,
                        "classification": ck,
                        "since_generation_id": prior_generation_id,
                    }
                )

    if (
        previous_dir is not None
        and isinstance(prev_ledger, Mapping)
        and not newly_occurred
        and not historical_backfills
        and not revoked_since_prior
        and prior_observed_until == current_observed_until
        and prior_rights_gen == current_public_rights_generation
    ):
        return dict(prev_ledger)

    return {
        "schema": "cba-kb.changes-ledger.v1",
        "prior_generation_id": prior_generation_id,
        "prior_observed_until": prior_observed_until,
        "current_observed_until": current_observed_until,
        "prior_public_rights_generation": prior_rights_gen,
        "current_public_rights_generation": current_public_rights_generation,
        "revoked_since_prior": revoked_since_prior,
        "revoked_generations": revoked_generations,
        "newly_occurred_changes": newly_occurred,
        "historical_backfills_and_corrections": historical_backfills,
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
) -> Dict[str, Any]:
    """Filter and paginate changes_ledger by tier, domain, club, and since_generation_id."""
    allowed_vis = _VISIBLE_TIERS_MAP.get(tier, ("public_safe",))
    target_oid: Optional[str] = None
    if club:
        res = club_registry.resolve_search(str(club).strip())
        target_oid = res.organization_id

    def _keep(item: Mapping[str, Any]) -> bool:
        if str(item.get("visibility") or "internal_full").lower() not in allowed_vis:
            return False
        if domain and str(item.get("domain") or "") != str(domain).strip():
            return False
        if target_oid and target_oid not in (item.get("organization_ids") or ()):
            return False
        return True

    newly = [dict(x) for x in (ledger.get("newly_occurred_changes") or ()) if isinstance(x, Mapping) and _keep(x)]
    backfills = [dict(x) for x in (ledger.get("historical_backfills_and_corrections") or ()) if isinstance(x, Mapping) and _keep(x)]

    lim = max(1, min(200, int(limit or 50)))
    off = 0
    if cursor:
        try:
            off = max(0, int(str(cursor).strip()))
        except ValueError:
            raise ValueError("INVALID_CHANGES_CURSOR") from None

    newly_page = newly[off : off + lim]
    backfill_page = backfills[off : off + lim]
    has_more = (off + lim) < max(len(newly), len(backfills))
    next_cursor = str(off + lim) if has_more else None

    return {
        "since_generation_id": since_generation_id or ledger.get("prior_generation_id"),
        "current_generation_id": current_generation_id,
        "prior_observed_until": ledger.get("prior_observed_until"),
        "newly_occurred_changes": newly_page,
        "historical_backfills_and_corrections": backfill_page,
        "total_newly_occurred": len(newly),
        "total_historical_backfills": len(backfills),
        "next_cursor": next_cursor,
        "truncated": has_more,
    }
