"""REQ-240 P0-3: PUBLIC_SAFE static HTML preview site builder (stdlib only).

Builds a self-contained static HTML preview site (`index.html`, `persons/<slug>.html`,
`assets/style.css`) strictly from `public_safe`-verified club and person cards.

Fail-closed guarantee:
All input cards and metadata are validated (visibility == "public_safe" and
`verify_public_safe_card_text(...)`) and all HTML/CSS payloads are rendered in
memory BEFORE creating `output_dir` or writing any file. Any violation raises
`ValueError("PUBLIC_SITE_VISIBILITY_VIOLATION: ...")` and leaves 0 partial
output files on disk.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .kc_visibility import project_public_bio, validate_card_visibility, verify_public_safe_card_text
from .person_registry import CHRONICLER_ROLES, format_role_zh

_SLUG_SAFE_RE = re.compile(r"[^a-z0-9_-]+")
_URL_RE = re.compile(r"https?://[^\s<>\"')，。；：！？（）【】、]+")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(((?:https?://|\.\./clubs/)[^)\s]+)\)")
_INLINE_FN_REF_RE = re.compile(r"\[(\d+)\](?!\()")
_PUBLIC_SITE_INTERNAL_TOKEN_RE = re.compile(
    r"(?:\b[\w.-]+\.(?:csv|jsonl)\b|\bteam_staff_snapshots\b|\bclub_announcement:)",
    re.IGNORECASE,
)
_DETAILS_OPEN_RE = re.compile(
    r'^<details(?:\s+class="(audit-drawer|gamelog-drawer)")?\s*>$'
)
_SUMMARY_LINE_RE = re.compile(r"^<summary>(.*)</summary>$")
_INTERNAL_CLUE_MARKER = "[internal_clue_only"
_TILDE_FENCE_MARKER = "~~~"
_COACH_ROLES_SET = frozenset({
    "COACH", "HEAD_COACH", "ASSISTANT_COACH", "ACTING_HEAD_COACH", "STAFF",
    "主教练", "助理教练", "教练", "执行教练",
})
_HIDDEN_INFOBOX_SENTINELS = frozenset({"", "0", "0 cm", "0 kg", "unassigned", "unknown", "-", "none", "n/a"})


def _fail_visibility(reason: str) -> None:
    raise ValueError(f"PUBLIC_SITE_VISIBILITY_VIOLATION: {reason}")


def _verify_public_text_strict(text: str, *, label: str) -> None:
    if not isinstance(text, str):
        _fail_visibility(f"{label}:non_string_text")
    try:
        verify_public_safe_card_text(text)
    except ValueError as exc:
        _fail_visibility(f"{label}:{exc}")
    lowered = text.lower()
    if _INTERNAL_CLUE_MARKER in lowered:
        _fail_visibility(f"{label}:internal_clue_only_marker")
    if _TILDE_FENCE_MARKER in text:
        _fail_visibility(f"{label}:tilde_fenced_code_block")
    if _PUBLIC_SITE_INTERNAL_TOKEN_RE.search(text):
        _fail_visibility(f"{label}:internal_table_or_snapshot_token")


def _validate_card_payload(card: Any, *, label: str) -> Tuple[str, List[Dict[str, str]]]:
    if not isinstance(card, Mapping):
        _fail_visibility(f"{label}:card_must_be_mapping")

    raw_visibility = card.get("visibility")
    try:
        visibility = validate_card_visibility(raw_visibility)  # type: ignore[arg-type]
    except ValueError:
        _fail_visibility(f"{label}:invalid_visibility={raw_visibility!r}")
    if visibility != "public_safe":
        _fail_visibility(f"{label}:visibility={visibility!r} is not 'public_safe'")

    markdown = card.get("markdown")
    if not isinstance(markdown, str):
        _fail_visibility(f"{label}:missing_markdown")
    _verify_public_text_strict(markdown, label=f"{label}.markdown")

    # Validate display fields and citations defensively as well.
    for field_name in ("club_name", "person_name", "organization_id", "person_uid", "title"):
        val = card.get(field_name)
        if isinstance(val, str) and val:
            _verify_public_text_strict(val, label=f"{label}.{field_name}")

    citations = _extract_and_validate_citations(card, markdown=markdown, label=label)
    return markdown, citations


def _extract_and_validate_citations(
    card: Mapping[str, Any], *, markdown: str, label: str
) -> List[Dict[str, str]]:
    result: List[Dict[str, str]] = []
    seen_urls: set[str] = set()

    raw_citations = card.get("citations")
    if isinstance(raw_citations, Sequence) and not isinstance(raw_citations, (str, bytes)):
        for idx, item in enumerate(raw_citations):
            c_pub = ""
            c_date = ""
            c_kind = ""
            if isinstance(item, Mapping):
                c_label = str(item.get("label") or item.get("title") or "").strip()
                c_url = str(item.get("url") or item.get("canonical_url") or "").strip()
                c_pub = str(item.get("publisher") or "").strip()
                c_date = str(item.get("published_at") or item.get("published_date") or "").strip()
                c_cap = str(item.get("captured_at") or "").strip()
                c_kind = str(item.get("source_kind") or "").strip()
                c_sha = str(item.get("evidence_sha256") or item.get("raw_sha256") or "").strip()
                c_page = item.get("source_page")
            elif isinstance(item, str):
                c_label = item.strip()
                c_url = item.strip() if item.strip().startswith(("http://", "https://")) else ""
                c_cap = ""
                c_sha = ""
                c_page = None
            else:
                continue

            if c_label:
                _verify_public_text_strict(c_label, label=f"{label}.citations[{idx}].label")
            if c_url:
                _verify_public_text_strict(c_url, label=f"{label}.citations[{idx}].url")
            if c_pub:
                _verify_public_text_strict(c_pub, label=f"{label}.citations[{idx}].publisher")
            if not c_label and not c_url:
                continue
            if c_url:
                seen_urls.add(c_url)
            entry: Dict[str, Any] = {"label": c_label or c_url, "url": c_url}
            if c_pub:
                entry["publisher"] = c_pub
            if c_date:
                entry["published_at"] = c_date
            if c_cap:
                entry["captured_at"] = c_cap
            if c_kind:
                entry["source_kind"] = c_kind
            if c_sha and _HEX64_RE.fullmatch(c_sha):
                entry["evidence_sha256"] = c_sha.lower()
            if c_page is not None and str(c_page).strip().isdigit():
                entry["source_page"] = int(str(c_page).strip())
            result.append(entry)

    if not result:
        for match in _URL_RE.finditer(markdown):
            url = match.group(0).rstrip(".,;:")
            if url not in seen_urls:
                seen_urls.add(url)
                result.append({"label": url, "url": url})

    return result


def _derive_slug(card: Mapping[str, Any], *, index: int, used: set[str]) -> str:
    raw = card.get("slug") or card.get("person_uid") or card.get("player_uid") or f"person-{index + 1}"
    if not isinstance(raw, str):
        raw = f"person-{index + 1}"
    if "/" in raw or "\\" in raw or ".." in raw:
        _fail_visibility(f"person_cards[{index}]:unsafe_slug={raw!r}")
    candidate = _SLUG_SAFE_RE.sub("-", raw.strip().lower()).strip("-_")
    if not candidate:
        candidate = f"person-{index + 1}"
    slug = candidate
    suffix = 2
    while slug in used:
        slug = f"{candidate}-{suffix}"
        suffix += 1
    used.add(slug)
    return slug


def _safe_json_ld(payload: Mapping[str, Any]) -> str:
    # Escape closing script sequences inside JSON-LD blocks.
    return json.dumps(payload, ensure_ascii=False, indent=2).replace("</", "<\\/")


_REDACTED_LINK_RE = re.compile(
    r"(?:<redacted-[a-z0-9_-]*>?|&lt;redacted-[a-z0-9_-]*(?:&gt;)?)",
    re.IGNORECASE,
)



_HTML_TAG_TOKEN_RE = re.compile(
    r"""(<!--[\s\S]*?-->|<script\b[^>]*>[\s\S]*?</script>|<style\b[^>]*>[\s\S]*?</style>|<[a-zA-Z][a-zA-Z0-9:-]*(?:\s+(?:[^>"']|"[^"]*"|'[^']*')*)?\s*/?>)""",
    re.IGNORECASE,
)
_TAG_HEAD_RE = re.compile(r"^<[a-zA-Z][a-zA-Z0-9:-]*")
_LEX_ATTR_RE = re.compile(
    r"""(\s+)([a-zA-Z_:][\w:.-]*)(?:(\s*=\s*)(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?"""
)


def _rebase_relative_links_deeper(html_text: str) -> str:
    """Lexically rebase real href/src attributes inside HTML start tags (preserving text & all other attributes)."""
    def _rewrite_start_tag(tok: str) -> str:
        head_m = _TAG_HEAD_RE.match(tok)
        if not head_m:
            return tok
        out: List[str] = [head_m.group(0)]
        pos = head_m.end()
        end_limit = len(tok) - (2 if tok.endswith("/>") else 1)
        while pos < end_limit:
            m = _LEX_ATTR_RE.match(tok, pos, end_limit)
            if not m:
                out.append(tok[pos:end_limit])
                pos = end_limit
                break
            ws, name, eq_part, dq_val, sq_val, uq_val = m.groups()
            if eq_part is not None and name.lower() in ("href", "src"):
                if dq_val is not None:
                    quote, val = '"', dq_val
                elif sq_val is not None:
                    quote, val = "'", sq_val
                else:
                    quote, val = "", uq_val or ""
                stripped = val.strip()
                lower = stripped.lower()
                if stripped and not lower.startswith(
                    ("http://", "https://", "//", "#", "mailto:", "tel:", "data:", "javascript:", "/")
                ):
                    out.append(f"{ws}{name}{eq_part}{quote}../{stripped}{quote}")
                else:
                    out.append(m.group(0))
            else:
                out.append(m.group(0))
            pos = m.end()
        out.append(tok[end_limit:])
        return "".join(out)

    def _repl_tag(match: re.Match) -> str:
        tok = match.group(0)
        if tok.lower().startswith(("<!--", "<script", "<style")):
            return tok
        return _rewrite_start_tag(tok)

    return _HTML_TAG_TOKEN_RE.sub(_repl_tag, html_text)


def _assert_no_redacted_links(text: str, *, label: str) -> None:
    """Fail closed if any redacted placeholder appears in exported site text."""
    if not isinstance(text, str) or not text or "redacted-" not in text.lower():
        return
    if _REDACTED_LINK_RE.search(text):
        raise ValueError(f"PUBLIC_SITE_REDACTED_DEAD_LINK:{label}")


def _build_person_entity_links(
    validated_persons: Sequence[Mapping[str, Any]],
    *,
    href_prefix: str = "persons/",
    exclude_slug: Optional[str] = None,
) -> List[Tuple[str, str]]:
    """Collect unambiguous name/alias variants per person, longest first."""
    variant_to_slugs: Dict[str, set[str]] = {}
    variant_pairs: List[Tuple[str, str]] = []
    for p in validated_persons:
        slug = str(p.get("slug") or "").strip()
        if not slug:
            continue
        p_sub = p.get("person") if isinstance(p.get("person"), Mapping) else {}
        bio = p.get("bio_profile") if isinstance(p.get("bio_profile"), Mapping) else {}
        candidates: List[str] = []
        for raw_v in (
            p.get("person_name"),
            p_sub.get("player_name"),
            bio.get("canonical_name"),
            bio.get("full_name_zh"),
            *(p_sub.get("aliases") or ()),
        ):
            sv = str(raw_v or "").strip()
            if sv and len(sv) >= 2 and sv not in candidates:
                candidates.append(sv)
        for v in candidates:
            variant_to_slugs.setdefault(v, set()).add(slug)
            if exclude_slug is None or slug != exclude_slug:
                variant_pairs.append((v, f"{href_prefix}{slug}.html"))

    deduped: List[Tuple[str, str]] = []
    seen: set[Tuple[str, str]] = set()
    for v, href in variant_pairs:
        if len(variant_to_slugs.get(v, ())) != 1:
            continue
        pair = (v, href)
        if pair not in seen:
            seen.add(pair)
            deduped.append(pair)
    return deduped


_HTML_TAG_SPLIT_RE = re.compile(r"(<a\b[^>]*>.*?</a>|<[^>]+>)")


@lru_cache(maxsize=64)
def _compile_entity_link_matcher(
    entity_links: Tuple[Tuple[str, str], ...],
) -> Tuple[Optional[re.Pattern[str]], Dict[str, str]]:
    ordered = sorted(
        [(name, href) for name, href in entity_links if name],
        key=lambda pair: len(pair[0]),
        reverse=True,
    )
    if not ordered:
        return None, {}
    href_by_esc_name: Dict[str, str] = {}
    patterns: List[str] = []
    for name, href in ordered:
        esc_name = html.escape(name)
        if esc_name in href_by_esc_name:
            continue
        href_by_esc_name[esc_name] = html.escape(href, quote=True)
        has_dot = ("·" in esc_name) or ("•" in esc_name)
        if has_dot:
            patterns.append(re.escape(esc_name))
        else:
            patterns.append(
                r"(?<![\u4e00-\u9fff][·•])(?<![·•])"
                + re.escape(esc_name)
                + r"(?![·•][\u4e00-\u9fff])(?![·•])"
            )
    if not patterns:
        return None, {}
    return re.compile("|".join(patterns)), href_by_esc_name


def _apply_entity_links(
    escaped_html: str, entity_links: Sequence[Tuple[str, str]]
) -> str:
    """Link plain-text entity names in escaped HTML without touching existing tags or splitting · compound names."""
    if not entity_links or not escaped_html:
        return escaped_html
    pat, href_by_esc_name = _compile_entity_link_matcher(tuple(entity_links))
    if pat is None:
        return escaped_html

    def _replace(match: re.Match[str]) -> str:
        esc_name = match.group(0)
        return f'<a href="{href_by_esc_name[esc_name]}">{esc_name}</a>'

    # Split HTML into tags / anchor blocks vs plain text segments.
    parts = _HTML_TAG_SPLIT_RE.split(escaped_html)
    out_parts: List[str] = []
    for part in parts:
        if not part or part.startswith("<"):
            out_parts.append(part)
        else:
            out_parts.append(pat.sub(_replace, part))
    return "".join(out_parts)


def _replace_inline_fn_refs(
    escaped_html: str,
    *,
    max_citation_index: int,
    seen_fnrefs: set[int],
    citation_index_map: Optional[Mapping[int, int]] = None,
) -> str:
    if max_citation_index <= 0:
        return escaped_html
    parts = re.split(r"(<a\b[^>]*>.*?</a>|<[^>]+>)", escaped_html)
    out: List[str] = []
    for part in parts:
        if not part or part.startswith("<"):
            out.append(part)
            continue

        def _sub_fn(m: re.Match[str]) -> str:
            raw_idx = int(m.group(1))
            if raw_idx < 1 or raw_idx > max_citation_index:
                return m.group(0)
            idx = citation_index_map.get(raw_idx, raw_idx) if citation_index_map else raw_idx
            if idx not in seen_fnrefs:
                seen_fnrefs.add(idx)
                return f'<sup class="cite-ref"><a class="fn-ref" href="#fn-{idx}" id="fnref-{idx}">[{idx}]</a></sup>'
            return f'<sup class="cite-ref"><a class="fn-ref" href="#fn-{idx}">[{idx}]</a></sup>'

        out.append(_INLINE_FN_REF_RE.sub(_sub_fn, part))
    return "".join(out)


def _format_inline_markdown(
    text: str,
    entity_links: Sequence[Tuple[str, str]],
    *,
    max_citation_index: int = 0,
    seen_fnrefs: Optional[set[int]] = None,
    citation_index_map: Optional[Mapping[int, int]] = None,
) -> str:
    """Convert inline markdown links, bare URLs, entity links, and `[k]` footnote refs safely."""
    tokens: List[str] = []
    pos = 0
    for match in _MD_LINK_RE.finditer(text):
        if match.start() > pos:
            tokens.append(_format_bare_urls(text[pos : match.start()], entity_links))
        label = html.escape(match.group(1))
        url = html.escape(match.group(2), quote=True)
        if url.startswith("../"):
            tokens.append(f'<a href="{url}">{label}</a>')
        else:
            tokens.append(
                f'<a href="{url}" target="_blank" rel="noopener noreferrer">{label}</a>'
            )
        pos = match.end()
    if pos < len(text):
        tokens.append(_format_bare_urls(text[pos:], entity_links))
    rendered = "".join(tokens)
    if max_citation_index > 0 and seen_fnrefs is not None:
        rendered = _replace_inline_fn_refs(
            rendered,
            max_citation_index=max_citation_index,
            seen_fnrefs=seen_fnrefs,
            citation_index_map=citation_index_map,
        )
    return rendered


def _format_bare_urls(
    text: str, entity_links: Sequence[Tuple[str, str]]
) -> str:
    tokens: List[str] = []
    pos = 0
    for match in _URL_RE.finditer(text):
        if match.start() > pos:
            plain = html.escape(text[pos : match.start()])
            tokens.append(_apply_entity_links(plain, entity_links))
        raw_url = match.group(0)
        trailing = ""
        while raw_url and raw_url[-1] in ".,;:":
            trailing = raw_url[-1] + trailing
            raw_url = raw_url[:-1]
        esc_url = html.escape(raw_url, quote=True)
        tokens.append(
            f'<a href="{esc_url}" target="_blank" rel="noopener noreferrer">{esc_url}</a>'
        )
        if trailing:
            tokens.append(html.escape(trailing))
        pos = match.end()
    if pos < len(text):
        plain = html.escape(text[pos:])
        tokens.append(_apply_entity_links(plain, entity_links))
    return "".join(tokens)


def _markdown_to_html(
    markdown: str,
    *,
    entity_links: Sequence[Tuple[str, str]] = (),
    max_citation_index: int = 0,
    seen_fnrefs: Optional[set[int]] = None,
    strip_references_section: bool = False,
    strip_deck: bool = False,
    citation_index_map: Optional[Mapping[int, int]] = None,
) -> str:
    lines = markdown.splitlines()
    blocks: List[str] = []
    in_list = False
    in_table = False
    skipping_refs = False
    fnref_tracker = seen_fnrefs if seen_fnrefs is not None else set()
    _deck_line_re = re.compile(r'^<p\s+class="deck">(.*?)</p>$', flags=re.S)

    def _close_open() -> None:
        nonlocal in_list, in_table
        if in_list:
            blocks.append("</ul>")
            in_list = False
        if in_table:
            blocks.append("</tbody></table>")
            in_table = False

    def _fmt(s: str) -> str:
        return _format_inline_markdown(
            s,
            entity_links,
            max_citation_index=max_citation_index,
            seen_fnrefs=fnref_tracker,
            citation_index_map=citation_index_map,
        )

    for raw_line in lines:
        stripped = raw_line.strip()
        if strip_references_section:
            if stripped == "## 参考资料":
                _close_open()
                skipping_refs = True
                continue
            if skipping_refs:
                if stripped.startswith("## ") or stripped.startswith("<details") or stripped == "end_marker: true":
                    skipping_refs = False
                else:
                    continue

        if not stripped:
            _close_open()
            continue
        if stripped == "end_marker: true":
            _close_open()
            continue

        det_match = _DETAILS_OPEN_RE.fullmatch(stripped)
        if det_match:
            _close_open()
            cls_name = det_match.group(1)
            blocks.append(f'<details class="{cls_name}">' if cls_name else "<details>")
            continue
        if stripped == "</details>":
            _close_open()
            blocks.append("</details>")
            continue
        deck_match = _deck_line_re.fullmatch(stripped)
        if deck_match:
            _close_open()
            if not strip_deck:
                blocks.append(f'<p class="deck">{_fmt(deck_match.group(1).strip())}</p>')
            continue
        sum_match = _SUMMARY_LINE_RE.fullmatch(stripped)
        if sum_match:
            _close_open()
            blocks.append(f"<summary>{html.escape(sum_match.group(1))}</summary>")
            continue

        if stripped.startswith("#### "):
            _close_open()
            blocks.append(f"<h4>{_fmt(stripped[5:])}</h4>")
        elif stripped.startswith("### "):
            _close_open()
            blocks.append(f"<h3>{_fmt(stripped[4:])}</h3>")
        elif stripped.startswith("## "):
            _close_open()
            blocks.append(f"<h2>{_fmt(stripped[3:])}</h2>")
        elif stripped.startswith("# "):
            _close_open()
            blocks.append(f"<h1>{_fmt(stripped[2:])}</h1>")
        elif stripped.startswith("- ") or stripped.startswith("* "):
            if in_table:
                blocks.append("</tbody></table>")
                in_table = False
            if not in_list:
                blocks.append("<ul>")
                in_list = True
            item_text = stripped[2:]
            if item_text.startswith("overall_verification_status:"):
                item_text = f"综合核验状态：{item_text.split(':', 1)[1].strip()}"
            blocks.append(f"<li>{_fmt(item_text)}</li>")
        elif stripped.startswith("|") and stripped.endswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if all(set(c) <= {"-", ":", " "} and c for c in cells):
                continue
            if in_list:
                blocks.append("</ul>")
                in_list = False
            if not in_table:
                blocks.append('<table class="wiki-table"><thead><tr>')
                for cell in cells:
                    blocks.append(f"<th>{_fmt(cell)}</th>")
                blocks.append("</tr></thead><tbody>")
                in_table = True
            else:
                blocks.append("<tr>")
                for cell in cells:
                    blocks.append(f"<td>{_fmt(cell)}</td>")
                blocks.append("</tr>")
        else:
            _close_open()
            blocks.append(f"<p>{_fmt(stripped)}</p>")

    _close_open()
    return "\n".join(blocks)


def _citation_dedup_key(cite: Mapping[str, Any], fallback_idx: int) -> Tuple[str, str]:
    raw_label = str(cite.get("label") or cite.get("title") or "").strip()
    published_at = str(cite.get("published_at") or cite.get("published_date") or "").strip()[:10]
    if raw_label:
        norm_title = re.sub(r"\s+", " ", raw_label).strip().casefold()
        return ("title_date", f"{norm_title}|{published_at.casefold()}")
    url = str(cite.get("url") or "").strip()
    if url:
        return ("url", url.rstrip("/").casefold())
    return ("fallback", str(fallback_idx))


def _deduplicate_citations_with_remap(
    citations: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[int, int]]:
    # F10: Pre-scan distinct non-empty dates per normalized title.
    # An undated citation can merge with a dated one ONLY when that title has a single unique date.
    dates_by_title: Dict[str, set[str]] = {}
    for cite in citations:
        raw_label = str(cite.get("label") or cite.get("title") or "").strip()
        if not raw_label:
            continue
        norm_title = re.sub(r"\s+", " ", raw_label).strip().casefold()
        pub_date = str(cite.get("published_at") or cite.get("published_date") or "").strip()[:10]
        if pub_date:
            dates_by_title.setdefault(norm_title, set()).add(pub_date.casefold())

    deduped: List[Dict[str, Any]] = []
    key_to_new_idx: Dict[Tuple[str, str], int] = {}
    title_only_to_idx: Dict[str, int] = {}
    index_map: Dict[int, int] = {}
    for orig_idx, cite in enumerate(citations, start=1):
        key = _citation_dedup_key(cite, orig_idx)
        raw_label = str(cite.get("label") or cite.get("title") or "").strip()
        norm_title = re.sub(r"\s+", " ", raw_label).strip().casefold() if raw_label else ""
        pub_date = str(cite.get("published_at") or cite.get("published_date") or "").strip()[:10]
        single_date_for_title = len(dates_by_title.get(norm_title, set())) == 1
        new_idx = key_to_new_idx.get(key)
        if new_idx is None and norm_title and not pub_date and single_date_for_title:
            new_idx = title_only_to_idx.get(norm_title)
        if new_idx is None and norm_title and pub_date and single_date_for_title:
            new_idx = key_to_new_idx.get(("title_date", f"{norm_title}|"))
        if new_idx is None:
            new_idx = len(deduped) + 1
            key_to_new_idx[key] = new_idx
            if norm_title and norm_title not in title_only_to_idx and (not pub_date or single_date_for_title):
                title_only_to_idx[norm_title] = new_idx
            deduped.append(dict(cite))
        else:
            kept = deduped[new_idx - 1]
            for fld in ("url", "source_id", "evidence_sha256", "raw_sha256", "source_page", "source_kind", "publisher", "published_at", "published_date"):
                if cite.get(fld) and not kept.get(fld):
                    kept[fld] = cite[fld]
            if norm_title and pub_date and single_date_for_title:
                key_to_new_idx.pop(("title_date", f"{norm_title}|"), None)
                key_to_new_idx[("title_date", f"{norm_title}|{pub_date.casefold()}")] = new_idx
        index_map[orig_idx] = new_idx
    return deduped, index_map


def _render_footnotes_section(
    citations: Sequence[Mapping[str, Any]],
    *,
    has_inline_refs: bool = False,
    is_wiki_v241: bool = False,
    source_links: Optional[Mapping[int, Tuple[str, Optional[str]]]] = None,
) -> Tuple[str, str]:
    if not citations:
        return "", ""
    inline_refs: List[str] = []
    items: List[str] = []
    seen_fn_keys: set[tuple[str, str]] = set()
    for idx, cite in enumerate(citations, start=1):
        raw_label = str(cite.get("label") or cite.get("title") or cite.get("url") or f"Source {idx}").strip()
        publisher = str(cite.get("publisher") or "").strip()
        published_at = str(cite.get("published_at") or cite.get("published_date") or "").strip()
        captured_at = str(cite.get("captured_at") or "").strip()
        parts = [raw_label] if raw_label else []
        if publisher and publisher not in raw_label:
            parts.append(publisher)
        if published_at:
            parts.append(f"发布于 {published_at[:10]}")
        elif captured_at:
            parts.append(f"检索于 {captured_at[:10]}")
        label = html.escape(" · ".join(parts) if parts else f"Source {idx}")
        url = str(cite.get("url") or "").strip()
        dedup_fn_key = _citation_dedup_key(cite, idx)
        if dedup_fn_key in seen_fn_keys:
            continue
        seen_fn_keys.add(dedup_fn_key)
        inline_refs.append(
            f'<sup><a class="fn-ref" href="#fn-{idx}" id="fnref-{idx}">[{idx}]</a></sup>'
        )
        src_html_href, pdf_href = (source_links or {}).get(idx, (None, None))
        extra_links: List[str] = []
        if src_html_href:
            extra_links.append(f'<a class="src-chip" href="{html.escape(src_html_href, quote=True)}">[本地溯源页]</a>')
        if pdf_href:
            extra_links.append(f'<a class="src-chip" href="{html.escape(pdf_href, quote=True)}" target="_blank">[原件 PDF]</a>')
        if url:
            esc_url = html.escape(url, quote=True)
            title_html = f'<a href="{esc_url}" target="_blank" rel="noopener noreferrer">{label}</a>'
        else:
            title_html = label
        extras_html = (" " + " ".join(extra_links)) if extra_links else ""
        items.append(
            f'<li id="fn-{idx}">'
            f'<span class="fn-num">[{idx}]</span> '
            f'{title_html}{extras_html} '
            f'<a class="fn-back" href="#fnref-{idx}" aria-label="Back to reference">&#8617;</a>'
            f"</li>"
        )
    ref_bar = (
        ""
        if (has_inline_refs or is_wiki_v241)
        else '<p class="citation-refs">Sources: ' + " ".join(inline_refs) + "</p>"
    )
    heading = "参考资料" if (is_wiki_v241 or has_inline_refs) else "References"
    section = (
        '<section class="footnotes" id="footnotes">\n'
        f"  <h2>{heading}</h2>\n"
        '  <ol class="sources-grid">\n    '
        + "\n    ".join(items)
        + "\n  </ol>\n</section>"
    )
    return ref_bar, section


def _render_style_css() -> str:
    return """/* CBA-KB PUBLIC_SAFE Swiss Editorial Grid x Wiki 2.0 */
:root {
  --bg: #f4f5f3;
  --surface: #ffffff;
  --ink: #111412;
  --text: #111412;
  --muted: #5b625c;
  --accent: #1367a8;
  --vermilion: #e94435;
  --highlight: #dff55c;
  --border: #d8dcd6;
  --badge-bg: #e8f5e9;
  --badge-fg: #1b5e20;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #111412;
    --surface: #181c19;
    --ink: #f0f2ee;
    --text: #f0f2ee;
    --muted: #9da69e;
    --accent: #5ba8e8;
    --vermilion: #f26457;
    --highlight: #dff55c;
    --border: #2a312c;
    --badge-bg: #1e3524;
    --badge-fg: #9ce0ac;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Microsoft YaHei", "Segoe UI", sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.65;
}
header.site-header {
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: 1rem 1.5rem;
}
.site-header-inner, main.container, footer.site-footer {
  max-width: 960px;
  margin: 0 auto;
}
.site-header-inner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
}
.site-brand {
  font-weight: 700;
  font-size: 1.1rem;
  color: var(--text);
  text-decoration: none;
}
.badge-public {
  display: inline-block;
  padding: 0.15rem 0.55rem;
  border-radius: 999px;
  font-size: 0.78rem;
  font-weight: 600;
  background: var(--badge-bg);
  color: var(--badge-fg);
}
main.container {
  padding: 1.5rem;
}
article.card-body, section.entity-index, section.footnotes {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 1.5rem;
  margin-bottom: 1.25rem;
}
h1, h2, h3, h4 {
  margin-top: 1.25rem;
  margin-bottom: 0.5rem;
  line-height: 1.3;
}
h1:first-child { margin-top: 0; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
a.entity-link { font-weight: 500; }
.meta-bar {
  font-size: 0.88rem;
  color: var(--muted);
  margin-bottom: 1rem;
}
.breadcrumb {
  font-size: 0.9rem;
  margin-bottom: 1rem;
}
.wiki-table {
  width: 100%;
  border-collapse: collapse;
  margin: 1rem 0;
  font-size: 0.92rem;
}
.wiki-table th, .wiki-table td {
  border: 1px solid var(--border);
  padding: 0.45rem 0.65rem;
  text-align: left;
}
.wiki-table th { background: #f1f4f9; }
.entity-list {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem 1rem;
  list-style: none;
  padding: 0;
  margin: 0.5rem 0 0;
}
.footnotes ol { padding-left: 1.25rem; }
.fn-ref { font-size: 0.8em; }
.fn-back { margin-left: 0.35rem; font-size: 0.85em; }
.wiki-infobox {
  float: right;
  width: 280px;
  margin: 0 0 1rem 1.5rem;
  background: #f9fafc;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0.85rem 1rem;
  font-size: 0.9rem;
}
.wiki-infobox h3 {
  margin: 0 0 0.6rem;
  font-size: 1rem;
  text-align: center;
  border-bottom: 1px solid var(--border);
  padding-bottom: 0.4rem;
}
.wiki-infobox table {
  width: 100%;
  border-collapse: collapse;
}
.wiki-infobox th, .wiki-infobox td {
  padding: 0.25rem 0.35rem;
  vertical-align: top;
  border-bottom: 1px solid #edf0f5;
  text-align: left;
}
.wiki-infobox th {
  color: var(--muted);
  font-weight: 600;
  white-space: nowrap;
  width: 40%;
}
.audit-drawer, .gamelog-drawer {
  margin: 1rem 0;
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 0.55rem 0.85rem;
  background: #fafbfd;
}
.audit-drawer summary, .gamelog-drawer summary {
  cursor: pointer;
  font-weight: 600;
  color: var(--muted);
}
.related-persons {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 1.25rem 1.5rem;
  margin-bottom: 1.25rem;
}
.relation-badge {
  display: inline-block;
  margin-left: 0.3rem;
  padding: 0.08rem 0.45rem;
  border-radius: 999px;
  font-size: 0.75rem;
  background: #eef2ff;
  color: #3730a3;
}
.squad-navbox {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0.85rem 1.25rem;
  margin-bottom: 1.25rem;
}
.squad-navbox summary {
  cursor: pointer;
  font-weight: 600;
}
@media (max-width: 720px) {
  .wiki-infobox, aside.wiki-infobox { float: none; width: 100%; margin: 0 0 1rem 0; }
  .masthead { grid-template-columns: 1fr; }
}
.masthead {
  border-top: 8px solid var(--ink);
  padding-top: 1.1rem;
  margin-bottom: 1.1rem;
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 1.25rem;
  align-items: start;
}
.masthead .kicker { font-size: 0.78rem; font-weight: 700; letter-spacing: 0.08em; color: var(--vermilion); }
.headline-mark { background: var(--highlight); color: #111412; padding: 0 0.25rem; }
.deck { font-size: 1.02rem; color: var(--muted); margin: 0.45rem 0 0.9rem; }
.verdict { background: #111412; color: #f4f5f3; padding: 0.85rem 1rem; border-radius: 6px; margin-bottom: 0.75rem; }
.verdict .verdict-num { font-size: 1.55rem; font-weight: 800; color: var(--highlight); line-height: 1.1; }
.signal-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 0.75rem; margin: 0.85rem 0 1.25rem; }
.signal-card { background: var(--surface); border: 1px solid var(--border); border-top: 3px solid var(--ink); padding: 0.7rem 0.9rem; }
.signal-card .signal-label { font-size: 0.76rem; color: var(--muted); }
.signal-card .signal-val { font-size: 1.15rem; font-weight: 800; }
.filters { display: flex; flex-wrap: wrap; gap: 0.45rem; margin: 0.75rem 0 1rem; }
.filter-pill { border: 1px solid var(--border); background: var(--surface); color: var(--text); padding: 0.25rem 0.75rem; border-radius: 999px; font-size: 0.82rem; cursor: pointer; }
.filter-pill.active { background: var(--ink); color: var(--bg); border-color: var(--ink); }
.hidden { display: none !important; }
section.footnotes { border-top: 8px solid var(--ink); }
.sources-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 0.75rem 1.5rem; padding-left: 1.25rem; }
.src-chip { font-size: 0.76rem; padding: 0.1rem 0.4rem; border: 1px solid var(--border); border-radius: 4px; margin-left: 0.25rem; }
footer.site-footer {
  padding: 0 1.5rem 2rem;
  font-size: 0.85rem;
  color: var(--muted);
}
"""


def _is_displayable_infobox_value(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return val > 0
    text = str(val).strip()
    if not text:
        return False
    if text.casefold() in _HIDDEN_INFOBOX_SENTINELS:
        return False
    if "unassigned" in text.casefold():
        return False
    return True


def _verify_mapping_values_public_safe(
    data: Any, *, label: str
) -> None:
    """Recursively verify every string value inside a bio/registration mapping."""
    if isinstance(data, str):
        if data:
            _verify_public_text_strict(data, label=label)
    elif isinstance(data, Mapping):
        for k, v in data.items():
            if k in ("evidence_refs",):
                continue
            _verify_mapping_values_public_safe(v, label=f"{label}.{k}")
    elif isinstance(data, Sequence) and not isinstance(data, (bytes, bytearray)):
        for idx, item in enumerate(data):
            _verify_mapping_values_public_safe(item, label=f"{label}[{idx}]")


def _is_chronicler_person(person: Mapping[str, Any]) -> bool:
    bio = person.get("bio_profile")
    if hasattr(bio, "to_dict") and callable(bio.to_dict):
        bio = bio.to_dict()
    bio_map = bio if isinstance(bio, Mapping) else {}
    role = str(
        person.get("entity_role")
        or bio_map.get("current_role")
        or ""
    ).strip().upper()
    return role in CHRONICLER_ROLES


def _render_external_ids_html(person: Mapping[str, Any]) -> str:
    ext = person.get("external_entity_ids")
    if not isinstance(ext, Mapping):
        ext = {}
    items: List[str] = []
    for label, key in (
        ("Wikidata", "wikidata_qid"),
        ("国籍", "nationality"),
        ("出生地", "birth_place"),
        ("FIBA 编号", "fiba_id"),
        ("RealGM 编号", "realgm_id"),
        ("Proballers 编号", "proballers_id"),
        ("Basketball-Reference 编号", "basketball_reference_id"),
    ):
        val = str(ext.get(key) or "").strip()
        if val:
            items.append(f"<li><strong>{label}</strong>：{html.escape(val)}</li>")
    body = "<ul>" + "".join(items) + "</ul>" if items else "<p>暂无已核验跨库外部编号记录。</p>"
    return f'<section class="external-ids"><h2>跨库外部编号 / 国籍出生地</h2>{body}</section>'


def _render_roster_events_html(events: Sequence[Mapping[str, Any]]) -> str:
    items: List[str] = []
    for ev in events or ():
        if not isinstance(ev, Mapping):
            continue
        edate = html.escape(str(ev.get("event_date") or "待核实"))
        etype = html.escape(str(ev.get("event_type") or "注册事件"))
        summary = html.escape(str(ev.get("summary") or etype))
        items.append(f"<li><span>{edate}</span> · <strong>{etype}</strong>：{summary}</li>")
    body = "<ul>" + "".join(items) + "</ul>" if items else "<p>暂无已核验注册及人员事件记录。</p>"
    return f'<section class="roster-events"><h2>注册及人员事件时间线</h2>{body}</section>'


_INJURY_CODE_LABELS_ZH: Dict[str, str] = {
    "SEASON_ENDING_OUT": "赛季报销",
    "OUT_INDEFINITE": "无限期伤停",
    "OUT_WEEKS": "阶段伤停",
    "DAY_TO_DAY": "每日观察",
    "RETURNED_TO_PLAY": "伤愈复出",
}

_ABSENCE_FLAG_LABELS_ZH: Dict[str, str] = {
    "NONE": "正常出勤",
    "RECENT_DNP": "近期缺阵（1–2场）",
    "LONG_ABSENCE_WARNING": "连续缺阵预警（≥3场）",
}


def _render_availability_status_html(avail: Optional[Mapping[str, Any]]) -> str:
    if not isinstance(avail, Mapping) or not avail:
        return ""
    field_specs: List[Tuple[str, str, Any, str]] = [
        ("team_completed_games", "俱乐部已完赛场次", avail.get("team_completed_games"), f"{avail.get('team_completed_games')} 场"),
        ("player_games_played", "球员实际出场场次", avail.get("player_games_played"), f"{avail.get('player_games_played')} 场"),
        ("consecutive_team_games_missed", "连续缺席俱乐部场次", avail.get("consecutive_team_games_missed"), f"{avail.get('consecutive_team_games_missed')} 场"),
        (
            "absence_flag",
            "出勤状态标记",
            avail.get("absence_flag"),
            _ABSENCE_FLAG_LABELS_ZH.get(str(avail.get("absence_flag") or ""), "待核实"),
        ),
        (
            "last_played_game_id",
            "最近出场场次编号",
            avail.get("last_played_game_id"),
            str(avail.get("last_played_game_id")) if avail.get("last_played_game_id") is not None else "暂无出场",
        ),
        (
            "last_played_game_date",
            "最近出场日期",
            avail.get("last_played_game_date"),
            str(avail.get("last_played_game_date")) if avail.get("last_played_game_date") is not None else "暂无出场",
        ),
        (
            "days_since_last_game",
            "距最近出场自然日",
            avail.get("days_since_last_game"),
            f"{avail.get('days_since_last_game')} 天" if avail.get("days_since_last_game") is not None else "暂无出场",
        ),
        (
            "rolling_window_start_date",
            "近期滚动窗口起始日",
            avail.get("rolling_window_start_date"),
            str(avail.get("rolling_window_start_date")) if avail.get("rolling_window_start_date") is not None else "暂无样本",
        ),
        (
            "rolling_window_end_date",
            "近期滚动窗口截止日",
            avail.get("rolling_window_end_date"),
            str(avail.get("rolling_window_end_date")) if avail.get("rolling_window_end_date") is not None else "暂无样本",
        ),
        (
            "active_injury_status",
            "当前有效伤停状态",
            avail.get("active_injury_status"),
            _INJURY_CODE_LABELS_ZH.get(str(avail.get("active_injury_status") or ""), "无活跃伤停")
            if avail.get("active_injury_status") is not None
            else "无活跃伤停",
        ),
        (
            "active_injury_epistemic_basis",
            "伤停认识论依据",
            avail.get("active_injury_epistemic_basis"),
            _INJURY_BASIS_LABELS_ZH.get(str(avail.get("active_injury_epistemic_basis") or ""), "无活跃伤停")
            if avail.get("active_injury_epistemic_basis") is not None
            else "无活跃伤停",
        ),
    ]
    enum_zh_fields = {"absence_flag", "active_injury_status", "active_injury_epistemic_basis"}
    lis: List[str] = []
    for fk, label_zh, raw_val, disp_zh in field_specs:
        is_null = "true" if raw_val is None else "false"
        encoded_val = disp_zh if (raw_val is not None and fk in enum_zh_fields) else raw_val
        attr_val = "" if raw_val is None else html.escape(str(encoded_val), quote=True)
        lis.append(
            f'<li data-field="{fk}" data-is-null="{is_null}" data-value="{attr_val}">'
            f"<strong>{html.escape(label_zh)}</strong>：{html.escape(str(disp_zh))}</li>"
        )
    return '<section class="availability-status"><h2>赛季出勤与连续缺阵核查</h2><ul>' + "".join(lis) + "</ul></section>"

_INJURY_BASIS_LABELS_ZH: Dict[str, str] = {
    "OFFICIAL_MEDICAL_NOTICE": "联赛官方伤情通报",
    "CLUB_OFFICIAL_ANNOUNCEMENT": "俱乐部官方通报",
    "COACH_OR_PRESS_STATEMENT": "主帅/发布会声明",
    "TIER_AB_MEDIA_REPORT": "权威媒体报道",
}

_INJURY_RESOLUTION_LABELS_ZH: Dict[str, str] = {
    "SUPERSEDED_BY_APPEARANCE": "已复出出场（自动销假）",
    "ACTIVE": "当前有效",
}


def _render_injury_events_html(
    events: Sequence[Mapping[str, Any]],
    *,
    entity_links: Sequence[Tuple[str, str]] = (),
) -> str:
    items: List[str] = []
    for ev in events or ():
        if not isinstance(ev, Mapping):
            continue
        edate = html.escape(str(ev.get("event_date") or "待核实"))
        raw_code = str(ev.get("availability_code") or "").strip().upper()
        code_zh = _INJURY_CODE_LABELS_ZH.get(raw_code, "出勤动态")
        raw_basis = str(ev.get("epistemic_basis") or "").strip().upper()
        basis_zh = _INJURY_BASIS_LABELS_ZH.get(raw_basis, "已归档来源")
        raw_res = str(ev.get("resolution_status") or "").strip().upper()
        res_zh = _INJURY_RESOLUTION_LABELS_ZH.get(raw_res, "")
        raw_sum = str(ev.get("summary_zh") or ev.get("summary") or code_zh).strip()
        esc_sum = html.escape(raw_sum)
        if entity_links:
            esc_sum = _apply_entity_links(esc_sum, entity_links)
        res_tag = f"（{html.escape(res_zh)}）" if res_zh else ""
        items.append(
            f"<li><span>{edate}</span> · <strong>{html.escape(code_zh)}</strong>"
            f"［{html.escape(basis_zh)}］{res_tag}：{esc_sum}</li>"
        )
    if not items:
        return ""
    return '<section class="injury-events"><h2>伤停与出勤动态时间线</h2><ul>' + "".join(items) + "</ul></section>"



def _render_wiki_infobox(
    person: Mapping[str, Any],
    *,
    entity_links: Sequence[Tuple[str, str]] = (),
) -> str:
    bio = person.get("bio_profile")
    if hasattr(bio, "to_dict") and callable(bio.to_dict):
        bio = bio.to_dict()
    bio_map = bio if isinstance(bio, Mapping) else {}
    reg_map = person.get("registration_profile") if isinstance(person.get("registration_profile"), Mapping) else {}
    p_sub = person.get("person") if isinstance(person.get("person"), Mapping) else {}

    rows: List[Tuple[str, str]] = []
    name = str(bio_map.get("canonical_name") or person.get("person_name") or "").strip()

    def _add(label: str, raw_val: Any, suffix: str = "") -> None:
        if not _is_displayable_infobox_value(raw_val):
            return
        disp = f"{raw_val}{suffix}" if suffix else str(raw_val).strip()
        if disp.casefold() in _HIDDEN_INFOBOX_SENTINELS:
            return
        rows.append((label, disp))

    if _is_chronicler_person(person):
        _add("英文名", bio_map.get("english_name"))
        _add("所属机构/媒体", bio_map.get("media_outlet") or bio_map.get("organization_name") or bio_map.get("current_club"))
        rows.append(("身份", "媒体记录者"))
    else:
        _add("英文名", bio_map.get("english_name") or reg_map.get("player_name_en"))
        from .game_analytics import validate_calendar_birth_date

        _infobox_bday_ref = person.get("observed_until") or bio_map.get("observed_until")
        _add(
            "出生日期",
            validate_calendar_birth_date(
                bio_map.get("birth_date") or person.get("birth_date"),
                reference_date=_infobox_bday_ref,
            ),
        )
        from .mcp_domains.roster_and_origins import format_person_origins

        _html_origins = format_person_origins(p_sub, bio_map, tier="public")
        _add("籍贯", _html_origins.get("native_place"))
        _add("出生地", _html_origins.get("birth_place"))
        _add("输送单位", _html_origins.get("supplying_unit"))
        _add("国籍", bio_map.get("nationality"))
        from .common import coerce_int_metric

        h_cm = coerce_int_metric(bio_map.get("height_cm"), suffix="cm")
        if h_cm is not None:
            rows.append(("身高", f"{h_cm} cm"))
        w_kg = coerce_int_metric(bio_map.get("weight_kg"), suffix="kg")
        if w_kg is not None:
            rows.append(("体重", f"{w_kg} kg"))
        _add("位置", bio_map.get("position") or reg_map.get("position"))
        _add("球衣号码", bio_map.get("jersey_number") or reg_map.get("jersey_number"))
        cur_club_val = p_sub.get("current_club")
        if cur_club_val is None and "current_club" not in p_sub:
            cur_club_val = reg_map.get("current_club") or bio_map.get("current_club")
        if cur_club_val:
            _add("现效力球队", cur_club_val)
        else:
            as_of_s = str(person.get("observed_until") or bio_map.get("observed_until") or "").strip()[:10]
            as_of_part = f"（截至 {as_of_s}）" if as_of_s else ""
            rows.append(("当季注册状态", f"2026-2027 赛季注册公示{as_of_part}未见在册"))
            last_s = str(p_sub.get("last_registered_season") or reg_map.get("last_registered_season") or "").strip()
            last_c = str(p_sub.get("last_registered_club") or reg_map.get("last_registered_club") or "").strip()
            if last_s or last_c:
                rows.append(("最近一次 CBA 注册", f"{last_s} {last_c}".strip()))
        raw_role = bio_map.get("current_role") or person.get("entity_role")
        _add("角色", format_role_zh(raw_role) if raw_role else None)
        _add("青训/选秀来源", bio_map.get("draft_or_youth_origin"))
        honors = bio_map.get("honors")
        if isinstance(honors, Sequence) and not isinstance(honors, (str, bytes)):
            clean_honors = [str(h).strip() for h in honors if _is_displayable_infobox_value(h)]
            if clean_honors:
                rows.append(("主要荣誉", "、".join(clean_honors)))

    if not rows:
        return ""

    _LINKABLE_INFOBOX_KEYS = {"现效力球队", "最近一次 CBA 注册", "所属机构/媒体"}
    tr_html = "\n".join(
        f"      <tr><th>{html.escape(k)}</th><td>"
        f"{_apply_entity_links(html.escape(v), entity_links) if (entity_links and k in _LINKABLE_INFOBOX_KEYS) else html.escape(v)}"
        f"</td></tr>"
        for k, v in rows
    )
    return (
        '<aside class="wiki-infobox">\n'
        f"  <h3>{html.escape(name or '人物档案')}</h3>\n"
        "  <table>\n"
        "    <tbody>\n"
        f"{tr_html}\n"
        "    </tbody>\n"
        "  </table>\n"
        "</aside>"
    )


def _extract_person_meta(card: Mapping[str, Any]) -> Dict[str, Any]:
    bio = card.get("bio_profile")
    if hasattr(bio, "to_dict") and callable(bio.to_dict):
        bio = bio.to_dict()
    bio_map = bio if isinstance(bio, Mapping) else {}
    reg_map = card.get("registration_profile") if isinstance(card.get("registration_profile"), Mapping) else {}
    person_sub = card.get("person") if isinstance(card.get("person"), Mapping) else {}

    uid = str(
        card.get("person_uid")
        or bio_map.get("person_uid")
        or person_sub.get("person_uid")
        or card.get("player_uid")
        or person_sub.get("player_uid")
        or ""
    ).strip()
    name = str(
        card.get("person_name")
        or card.get("canonical_name")
        or bio_map.get("canonical_name")
        or person_sub.get("player_name")
        or uid
    ).strip()
    slug = str(card.get("slug") or "").strip()
    role = str(
        card.get("entity_role")
        or bio_map.get("current_role")
        or person_sub.get("entity_role")
        or ""
    ).strip()
    club = str(
        bio_map.get("current_club")
        or reg_map.get("current_club")
        or person_sub.get("current_club")
        or ""
    ).strip()
    origin = str(bio_map.get("draft_or_youth_origin") or "").strip()
    alma_mater = str(
        bio_map.get("alma_mater")
        or bio_map.get("school")
        or bio_map.get("university")
        or bio_map.get("college")
        or ""
    ).strip()
    story_ids = {
        str(st.get("story_id")).strip()
        for st in (card.get("projected_stories") or ())
        if isinstance(st, Mapping) and st.get("story_id")
    }
    return {
        "person_uid": uid,
        "person_name": name,
        "slug": slug,
        "is_coach": role.upper() in _COACH_ROLES_SET or role in _COACH_ROLES_SET or "COACH" in role.upper() or "教练" in role,
        "club": club,
        "origin": origin,
        "alma_mater": alma_mater,
        "story_ids": story_ids,
    }


def compute_related_persons(
    target_person: Mapping[str, Any],
    all_persons: Sequence[Mapping[str, Any]],
    *,
    story_records: Sequence[Mapping[str, Any]] = (),
    max_related: int = 8,
) -> List[Dict[str, Any]]:
    """Compute top-N relationship-driven related persons with Chinese relation labels (REQ-241 P0-4)."""
    t_meta = _extract_person_meta(target_person)
    t_story_ids = set(t_meta["story_ids"])
    story_participants_map: Dict[str, set[str]] = {}
    for st in story_records or ():
        if not isinstance(st, Mapping):
            continue
        sid = str(st.get("story_id") or st.get("title") or "").strip()
        if not sid:
            continue
        p_tokens: set[str] = set()
        for p in st.get("participants") or ():
            if not isinstance(p, Mapping):
                continue
            for k in ("person_uid", "display_name"):
                v = str(p.get(k) or "").strip()
                if v:
                    p_tokens.add(v)
        story_participants_map[sid] = p_tokens
        if (t_meta["person_uid"] and t_meta["person_uid"] in p_tokens) or (
            t_meta["person_name"] and t_meta["person_name"] in p_tokens
        ):
            t_story_ids.add(sid)

    scored: List[Dict[str, Any]] = []
    seen_targets: set[str] = set()
    for other in all_persons or ():
        if not isinstance(other, Mapping):
            continue
        o_meta = _extract_person_meta(other)
        if (
            (t_meta["person_uid"] and o_meta["person_uid"] == t_meta["person_uid"])
            or (t_meta["slug"] and o_meta["slug"] == t_meta["slug"])
            or (t_meta["person_name"] and o_meta["person_name"] == t_meta["person_name"])
        ):
            continue
        dedup_k = o_meta["person_uid"] or o_meta["slug"] or o_meta["person_name"]
        if not dedup_k or dedup_k in seen_targets:
            continue
        seen_targets.add(dedup_k)

        o_story_ids = set(o_meta["story_ids"])
        for sid, p_tokens in story_participants_map.items():
            if (o_meta["person_uid"] and o_meta["person_uid"] in p_tokens) or (
                o_meta["person_name"] and o_meta["person_name"] in p_tokens
            ):
                o_story_ids.add(sid)

        shared_stories = t_story_ids & o_story_ids
        score = 0
        relation_label = ""
        if shared_stories:
            score += 50 * len(shared_stories)
            relation_label = "共同经历"
        if t_meta["is_coach"] != o_meta["is_coach"] and (
            t_meta["club"] and o_meta["club"] and t_meta["club"] == o_meta["club"]
        ):
            score += 30
            if not relation_label:
                relation_label = "同期教练与球员"
        if (
            t_meta["alma_mater"]
            and o_meta["alma_mater"]
            and t_meta["alma_mater"] == o_meta["alma_mater"]
        ):
            score += 25
            if not relation_label:
                relation_label = "大学校友"
        if t_meta["origin"] and o_meta["origin"] and t_meta["origin"] == o_meta["origin"]:
            score += 20
            if not relation_label:
                relation_label = "同届选秀" if "选秀" in t_meta["origin"] else "青训同梯队"
        if t_meta["club"] and o_meta["club"] and t_meta["club"] == o_meta["club"]:
            score += 10
            if not relation_label:
                relation_label = "同队队友"
        if score == 0:
            continue

        scored.append(
            {
                "person_uid": o_meta["person_uid"],
                "person_name": o_meta["person_name"],
                "slug": o_meta["slug"],
                "relation_label": relation_label,
                "score": score,
            }
        )

    scored.sort(key=lambda item: (-item["score"], item["person_name"], item["slug"]))
    return scored[: max(0, int(max_related))]


_BARE_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(((?:https?://|\.\./clubs/)[^)\s]+)\)")
_UPPER_ORG_ID_RE = re.compile(r"ORG-CBA-[A-Za-z0-9_-]+")
_REDACTED_TAG_RE = re.compile(r"(?:<redacted-[^>]*>|&lt;redacted-[^&]*&gt;)", re.IGNORECASE)


def _normalize_public_html(raw_html: str) -> str:
    """Normalize markdown link artifacts out of PUBLIC_SAFE HTML output.

    REQ-261 C1: Trailing enum `.replace()` masks for internal tokens are physically removed;
    all Chinese display labels must be generated upstream in the single PublishedProjectionView.
    """
    text = raw_html.replace("未公示 (UNKNOWN)", "未公示")
    text = _REDACTED_TAG_RE.sub("已脱敏", text)
    text = re.sub(r'href="\[?https?://[^"\]]+\]\((https?://[^)"\s]+)\)"', r'href="\1"', text)
    text = re.sub(r'href="[^"\s]+\]\((https?://[^)"\s]+)"', r'href="\1"', text)
    text = _BARE_MD_LINK_RE.sub(
        lambda m: f'<a href="{html.escape(m.group(2), quote=True)}" target="_blank" rel="noopener noreferrer">{html.escape(m.group(1))}</a>',
        text,
    )
    text = re.sub(r"\[?(<a\b[^>]*>.*?</a>)\]\(https?://[^)\s\"'<>]+\)", r"\1", text)
    text = re.sub(r"\]\(https?://[^)\s\"'<>]+\)", "", text)
    text = re.sub(r"\]\(https?://[^)\s\"'<>]+(?=</a>)", "", text)
    return text


def _render_html_document(
    *,
    title: str,
    site_title: str,
    css_href: str,
    home_href: str,
    json_ld: Mapping[str, Any],
    body_html: str,
    observed_until: str,
    breadcrumb_html: str = "",
    meta_description: str = "",
) -> str:
    esc_title = html.escape(title)
    esc_site = html.escape(site_title)
    esc_css = html.escape(css_href, quote=True)
    esc_home = html.escape(home_href, quote=True)
    esc_obs = html.escape(observed_until)
    meta_obs = f" | Observed until: {esc_obs}" if esc_obs else ""
    desc_tag = (
        f'  <meta name="description" content="{html.escape(meta_description, quote=True)}">\n'
        if meta_description
        else ""
    )
    return _normalize_public_html(
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"{desc_tag}"
        f"  <title>{esc_title}</title>\n"
        f'  <link rel="stylesheet" href="{esc_css}">\n'
        '  <script type="application/ld+json">\n'
        f"{_safe_json_ld(json_ld)}\n"
        "  </script>\n"
        "</head>\n"
        "<body>\n"
        '  <header class="site-header">\n'
        '    <div class="site-header-inner">\n'
        f'      <a class="site-brand" href="{esc_home}">{esc_site}</a>\n'
        '      <span class="badge-public">PUBLIC_SAFE</span>\n'
        "    </div>\n"
        "  </header>\n"
        '  <main class="container">\n'
        f"    {breadcrumb_html}\n"
        f'    <div class="meta-bar">Visibility: PUBLIC_SAFE{meta_obs}</div>\n'
        f"    {body_html}\n"
        "  </main>\n"
        '  <footer class="site-footer">\n'
        f"    <p>{esc_site} &middot; PUBLIC_SAFE static preview{meta_obs}</p>\n"
        "  </footer>\n"
        "</body>\n"
        "</html>\n"
    )


def _build_sitemap_xml(
    *,
    base_url: Optional[str],
    person_slugs: Sequence[str],
    observed_until: str,
) -> str:
    prefix = (base_url.rstrip("/") + "/") if base_url else ""
    lastmod_tag = f"<lastmod>{html.escape(observed_until[:10])}</lastmod>" if observed_until else ""
    urls = [f"{prefix}index.html", *(f"{prefix}persons/{slug}.html" for slug in person_slugs)]
    entries = "\n".join(
        f"  <url><loc>{html.escape(u)}</loc>{lastmod_tag}</url>"
        for u in urls
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{entries}\n"
        "</urlset>\n"
    )


def _build_llms_txt(
    *,
    site_title: str,
    club_name: str,
    observed_until: str,
    validated_persons: Sequence[Mapping[str, Any]],
    base_url: Optional[str],
) -> str:
    prefix = (base_url.rstrip("/") + "/") if base_url else ""
    lines: List[str] = [
        f"# {site_title}",
        "",
        f"- Club: {club_name}",
        f"- Visibility: PUBLIC_SAFE",
    ]
    if observed_until:
        lines.append(f"- Observed Until: {observed_until}")
    lines.extend([
        "",
        "## Core Pages",
        f"- [{club_name}]({prefix}index.html)",
        "",
        "## Persons",
    ])
    for p in validated_persons:
        lead = str(p.get("lead_plain_text") or "").strip()
        suffix = f" — {lead}" if lead else ""
        lines.append(f"- [{p['person_name']}]({prefix}persons/{p['slug']}.html){suffix}")
    return "\n".join(lines) + "\n"


def _count_broken_internal_links(
    *,
    index_html: str,
    rendered_persons: Sequence[Tuple[Dict[str, Any], str]],
    valid_rel_paths: set[str],
) -> int:
    broken = 0
    for href in re.findall(r'href="([^"#]+)"', index_html):
        if href.startswith(("http://", "https://", "mailto:", "assets/")):
            continue
        if href not in valid_rel_paths:
            broken += 1
    for _person, p_html in rendered_persons:
        for href in re.findall(r'href="([^"#]+)"', p_html):
            if href.startswith(("http://", "https://", "mailto:", "../assets/")):
                continue
            if href == "../index.html":
                resolved = "index.html"
            elif href.startswith("../"):
                resolved = href[3:]
            else:
                resolved = f"persons/{href}"
            if resolved not in valid_rel_paths:
                broken += 1
    return broken


def build_public_site(
    *,
    club_card: Mapping[str, Any],
    person_cards: Sequence[Mapping[str, Any]],
    output_dir: str | Path,
    site_title: Optional[str] = None,
    observed_until: Optional[str] = None,
    base_url: Optional[str] = None,
    story_records: Optional[Sequence[Mapping[str, Any]]] = None,
    active_person_uids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Build a PUBLIC_SAFE static HTML preview site with fail-closed validation.

    Validates every card (club + all persons), `sitemap.xml`, and `llms.txt`
    BEFORE creating `output_dir` or writing any file. Raises
    `ValueError("PUBLIC_SITE_VISIBILITY_VIOLATION: ...")` on any visibility/
    redaction failure, leaving 0 partial output files.
    """
    if not isinstance(person_cards, Sequence) or isinstance(person_cards, (str, bytes)):
        _fail_visibility("person_cards:must_be_sequence")

    if site_title is not None:
        _verify_public_text_strict(str(site_title), label="site_title")
    if observed_until is not None:
        _verify_public_text_strict(str(observed_until), label="observed_until")
    clean_base_url: Optional[str] = None
    if base_url is not None and str(base_url).strip():
        clean_base_url = str(base_url).strip()
        _verify_public_text_strict(clean_base_url, label="base_url")

    # 1. Fail-closed validation of ALL inputs before touching the filesystem.
    club_md, club_citations = _validate_card_payload(club_card, label="club_card")
    _assert_no_redacted_links(club_md, label="club_card")
    club_is_wiki_v241 = str(club_card.get("card_style") or "").strip() == "wiki_v241"

    validated_persons: List[Dict[str, Any]] = []
    used_slugs: set[str] = set()
    for idx, pcard in enumerate(person_cards):
        p_md, p_citations = _validate_card_payload(pcard, label=f"person_cards[{idx}]")
        _assert_no_redacted_links(p_md, label=f"person_cards[{idx}]")
        slug = _derive_slug(pcard, index=idx, used=used_slugs)
        person_sub = pcard.get("person") if isinstance(pcard.get("person"), Mapping) else {}
        bio_raw = pcard.get("bio_profile")
        if hasattr(bio_raw, "to_dict") and callable(bio_raw.to_dict):
            bio_map = project_public_bio(bio_raw.to_dict())
        elif isinstance(bio_raw, Mapping):
            bio_map = project_public_bio(bio_raw)
        else:
            bio_map = None
        person_name = str(
            pcard.get("person_name")
            or pcard.get("canonical_name")
            or (bio_map.get("canonical_name") if bio_map else None)
            or person_sub.get("player_name")
            or pcard.get("person_uid")
            or slug
        ).strip()
        person_uid = str(
            pcard.get("person_uid")
            or (bio_map.get("person_uid") if bio_map else None)
            or person_sub.get("person_uid")
            or pcard.get("player_uid")
            or person_sub.get("player_uid")
            or slug
        ).strip()
        lead_plain = str(pcard.get("lead_plain_text") or "").strip()
        if not lead_plain and isinstance(pcard.get("lead_paragraph"), Mapping):
            lead_plain = str(pcard["lead_paragraph"].get("lead_plain_text") or "").strip()
        if lead_plain:
            _verify_public_text_strict(lead_plain, label=f"person_cards[{idx}].lead_plain_text")
        if bio_map is not None:
            _verify_mapping_values_public_safe(
                bio_map, label=f"person_cards[{idx}].bio_profile"
            )
        reg_map = (
            dict(pcard["registration_profile"])
            if isinstance(pcard.get("registration_profile"), Mapping)
            else None
        )
        if reg_map is not None:
            _verify_mapping_values_public_safe(
                reg_map, label=f"person_cards[{idx}].registration_profile"
            )
        overseas_raw = pcard.get("overseas_tenures")
        if isinstance(overseas_raw, Sequence) and not isinstance(overseas_raw, (str, bytes)):
            _verify_mapping_values_public_safe(
                overseas_raw, label=f"person_cards[{idx}].overseas_tenures"
            )
        youth_raw = pcard.get("youth_national_tenures")
        if isinstance(youth_raw, Sequence) and not isinstance(youth_raw, (str, bytes)):
            _verify_mapping_values_public_safe(
                youth_raw, label=f"person_cards[{idx}].youth_national_tenures"
            )
        validated_persons.append(
            {
                "person_uid": person_uid,
                "person_name": person_name,
                "slug": slug,
                "markdown": p_md,
                "citations": p_citations,
                "observed_until": str(pcard.get("observed_until") or "").strip(),
                "card_style": str(pcard.get("card_style") or "").strip(),
                "bio_profile": bio_map,
                "registration_profile": reg_map,
                "entity_role": str(pcard.get("entity_role") or "").strip(),
                "lead_plain_text": lead_plain,
                "projected_stories": list(pcard.get("projected_stories") or ()),
                "person": dict(person_sub) if person_sub else {},
                "birth_date": pcard.get("birth_date"),
                "external_entity_ids": dict(pcard.get("external_entity_ids") or {}) if isinstance(pcard.get("external_entity_ids"), Mapping) else {},
                "roster_change_events": list(pcard.get("roster_change_events") or ()),
                "availability_status": dict(pcard.get("availability_status") or {}) if isinstance(pcard.get("availability_status"), Mapping) else None,
                "injury_events": list(pcard.get("injury_events") or ()),
            }
        )

    club_name = str(
        club_card.get("club_name") or club_card.get("canonical_name") or club_card.get("organization_id") or "Club Panorama"
    ).strip()
    navbox_club_name = str(club_card.get("short_name") or club_name).strip()
    org_id = str(club_card.get("organization_id") or "").strip()
    resolved_site_title = (site_title or f"{club_name} | PUBLIC_SAFE").strip()
    resolved_observed_until = str(
        observed_until or club_card.get("observed_until") or ""
    ).strip()

    # 2. Render all HTML, CSS, sitemap.xml, and llms.txt in memory before any disk I/O.
    club_entity_links = _build_person_entity_links(validated_persons, href_prefix="persons/")
    club_seen_fnrefs: set[int] = set()
    club_body_html = _markdown_to_html(
        club_md,
        entity_links=club_entity_links,
        max_citation_index=len(club_citations),
        seen_fnrefs=club_seen_fnrefs,
        strip_references_section=bool(club_citations and club_is_wiki_v241),
    )
    club_ref_bar, club_footnotes_html = _render_footnotes_section(
        club_citations,
        has_inline_refs=bool(club_seen_fnrefs),
        is_wiki_v241=club_is_wiki_v241,
    )
    club_article_html = (
        '<article class="card-body">\n'
        f"{club_body_html}\n"
        f"{club_ref_bar}\n"
        "</article>"
    )

    roster_persons = [p for p in validated_persons if not _is_chronicler_person(p)]
    active_uid_set = (
        {str(u).strip() for u in active_person_uids if str(u).strip()}
        if active_person_uids is not None
        else None
    )
    navbox_persons = (
        [p for p in roster_persons if p.get("person_uid") in active_uid_set]
        if active_uid_set is not None
        else roster_persons
    )
    person_directory_items = "\n".join(
        f'    <li><a href="persons/{html.escape(p["slug"], quote=True)}.html">'
        f'{html.escape(p["person_name"])}</a></li>'
        for p in roster_persons
    )
    person_directory_html = (
        '<section class="entity-index">\n'
        "  <h2>成员索引</h2>\n"
        '  <ul class="entity-list">\n'
        f"{person_directory_items}\n"
        "  </ul>\n"
        "</section>"
        if roster_persons
        else ""
    )

    club_json_ld: Dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "SportsTeam",
        "name": club_name,
    }
    if org_id:
        club_json_ld["identifier"] = org_id.lower()
    if resolved_observed_until:
        club_json_ld["dateModified"] = resolved_observed_until
        club_json_ld["additionalProperty"] = [
            {
                "@type": "PropertyValue",
                "name": "observed_until",
                "value": resolved_observed_until,
            }
        ]

    index_html = _render_html_document(
        title=f"{club_name} - {resolved_site_title}",
        site_title=resolved_site_title,
        css_href="assets/style.css",
        home_href="index.html",
        json_ld=club_json_ld,
        body_html="\n".join(
            part for part in (club_article_html, person_directory_html, club_footnotes_html) if part
        ),
        observed_until=resolved_observed_until,
        meta_description=f"{club_name} 公开百科与跨赛季阵容档案",
    )

    rendered_persons: List[Tuple[Dict[str, Any], str]] = []
    stories_for_rel = list(story_records or ())
    for person in validated_persons:
        p_obs = resolved_observed_until or person["observed_until"]
        p_is_wiki_v241 = person["card_style"] == "wiki_v241"
        co_entity_links: List[Tuple[str, str]] = [(club_name, "../index.html")]
        co_entity_links.extend(
            _build_person_entity_links(
                validated_persons,
                href_prefix="",
                exclude_slug=person["slug"],
            )
        )
        p_dedup_cites, p_cite_map = _deduplicate_citations_with_remap(person["citations"])
        p_seen_fnrefs: set[int] = set()
        p_body_html = _markdown_to_html(
            person["markdown"],
            entity_links=co_entity_links,
            max_citation_index=len(person["citations"]),
            seen_fnrefs=p_seen_fnrefs,
            strip_references_section=bool(p_dedup_cites and p_is_wiki_v241),
            citation_index_map=p_cite_map,
        )
        p_ref_bar, p_footnotes_html = _render_footnotes_section(
            p_dedup_cites,
            has_inline_refs=bool(p_seen_fnrefs),
            is_wiki_v241=p_is_wiki_v241,
        )
        infobox_html = _render_wiki_infobox(person, entity_links=co_entity_links)
        p_lead_plain = str(person.get("lead_plain_text") or "").strip()
        p_masthead = (
            '<header class="masthead">\n'
            f'  <div><span class="kicker">CBA 人物档案</span><h1>{html.escape(person["person_name"])}</h1>'
            + (f'<p class="deck">{html.escape(p_lead_plain)}</p>' if p_lead_plain else "")
            + "</div>\n"
            f"  {infobox_html}\n"
            "</header>"
        )
        p_ext_html = _render_external_ids_html(person)
        p_rce_html = _render_roster_events_html(person.get("roster_change_events") or ())
        p_avail_html = _render_availability_status_html(person.get("availability_status"))
        p_inj_html = _render_injury_events_html(person.get("injury_events") or (), entity_links=co_entity_links)
        p_article_html = (
            '<article class="card-body">\n'
            f"{p_masthead}\n"
            f"{p_body_html}\n"
            f"{p_ext_html}\n"
            f"{p_rce_html}\n"
            + (f"{p_avail_html}\n" if p_avail_html else "")
            + (f"{p_inj_html}\n" if p_inj_html else "")
            + f"{p_ref_bar}\n"
            "</article>"
        )

        related_list = compute_related_persons(
            person,
            validated_persons,
            story_records=stories_for_rel,
            max_related=8,
        )
        related_items = "\n".join(
            f'    <li><a href="{html.escape(rel["slug"], quote=True)}.html">'
            f'{html.escape(rel["person_name"])}</a>'
            f'<span class="relation-badge">{html.escape(rel["relation_label"])}</span></li>'
            for rel in related_list
        )
        related_html = (
            '<section class="related-persons">\n'
            "  <h2>关联人物</h2>\n"
            '  <ul class="entity-list">\n'
            f"{related_items}\n"
            "  </ul>\n"
            "</section>"
            if related_list
            else ""
        )

        is_chron = _is_chronicler_person(person)
        navbox_items = "\n".join(
            f'      <li><a href="{html.escape(other["slug"], quote=True)}.html">'
            f'{html.escape(other["person_name"])}</a></li>'
            for other in navbox_persons
            if other["slug"] != person["slug"]
        )
        navbox_html = (
            '<nav class="squad-navbox">\n'
            "  <details>\n"
            f"    <summary>{html.escape(navbox_club_name)} 完整阵容导航（{len(navbox_persons)}人）</summary>\n"
            '    <ul class="entity-list">\n'
            f'      <li><a href="../index.html">{html.escape(club_name)}</a></li>\n'
            f"{navbox_items}\n"
            "    </ul>\n"
            "  </details>\n"
            "</nav>"
        ) if (not is_chron and navbox_persons) else ""

        breadcrumb_html = (
            '<nav class="breadcrumb">'
            f'<a href="../index.html">&larr; {html.escape(club_name)}</a>'
            "</nav>"
        )

        bio_map = person.get("bio_profile") or {}
        meta_desc = person["lead_plain_text"] or f"{person['person_name']} — {club_name}"
        affiliation_obj: Dict[str, Any] = (
            {
                "@type": "Organization",
                "name": str(bio_map.get("media_outlet") or bio_map.get("organization_name") or "媒体机构"),
            }
            if is_chron
            else {
                "@type": "SportsTeam",
                "name": club_name,
            }
        )
        person_json_ld: Dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "Person",
            "name": person["person_name"],
            "identifier": person["person_uid"],
            "affiliation": affiliation_obj,
            "description": meta_desc,
        }
        raw_job_title = str(
            bio_map.get("current_role")
            or bio_map.get("position")
            or person.get("entity_role")
            or ""
        ).strip()
        job_title = format_role_zh(raw_job_title) if raw_job_title else ""
        if _is_displayable_infobox_value(job_title):
            person_json_ld["jobTitle"] = job_title
        birth_date = str(bio_map.get("birth_date") or person.get("birth_date") or "").strip()
        if _is_displayable_infobox_value(birth_date):
            person_json_ld["birthDate"] = birth_date
        from .common import coerce_int_metric

        h_cm = coerce_int_metric(bio_map.get("height_cm"), suffix="cm")
        if h_cm is not None:
            person_json_ld["height"] = {
                "@type": "QuantitativeValue",
                "value": h_cm,
                "unitCode": "CMT",
            }
        w_kg = coerce_int_metric(bio_map.get("weight_kg"), suffix="kg")
        if w_kg is not None:
            person_json_ld["weight"] = {
                "@type": "QuantitativeValue",
                "value": w_kg,
                "unitCode": "KGM",
            }
        if person["citations"]:
            person_json_ld["citation"] = [
                c.get("url") or c.get("label")
                for c in person["citations"]
                if c.get("url") or c.get("label")
            ]
        _p_bday_ld = str(bio_map.get("birth_date") or person.get("birth_date") or "").strip()
        if _is_displayable_infobox_value(_p_bday_ld):
            person_json_ld["birthDate"] = _p_bday_ld
        if p_obs:
            person_json_ld["dateModified"] = p_obs
            person_json_ld["additionalProperty"] = [
                {
                    "@type": "PropertyValue",
                    "name": "observed_until",
                    "value": p_obs,
                }
            ]
        p_article_html = re.sub(r'<a href="\.\./clubs/[^"]+">([^<]+)</a>', r"\1", p_article_html)
        person_html = _render_html_document(
            title=f"{person['person_name']} - {resolved_site_title}",
            site_title=resolved_site_title,
            css_href="../assets/style.css",
            home_href="../index.html",
            json_ld=person_json_ld,
            body_html="\n".join(
                part
                for part in (p_article_html, related_html, navbox_html, p_footnotes_html)
                if part
            ),
            observed_until=p_obs,
            breadcrumb_html=breadcrumb_html,
            meta_description=meta_desc,
        )
        rendered_persons.append((person, person_html))

    css_text = _render_style_css()
    sitemap_xml = _build_sitemap_xml(
        base_url=clean_base_url,
        person_slugs=[p["slug"] for p in validated_persons],
        observed_until=resolved_observed_until,
    )
    llms_txt = _build_llms_txt(
        site_title=resolved_site_title,
        club_name=club_name,
        observed_until=resolved_observed_until,
        validated_persons=validated_persons,
        base_url=clean_base_url,
    )
    _verify_public_text_strict(index_html, label="index.html")
    _assert_no_redacted_links(index_html, label="index.html")
    for person, person_html in rendered_persons:
        _verify_public_text_strict(person_html, label=f"persons/{person['slug']}.html")
        _assert_no_redacted_links(person_html, label=f"persons/{person['slug']}.html")
    _verify_public_text_strict(sitemap_xml, label="sitemap.xml")
    _assert_no_redacted_links(sitemap_xml, label="sitemap.xml")
    _verify_public_text_strict(llms_txt, label="llms.txt")
    _assert_no_redacted_links(llms_txt, label="llms.txt")

    valid_rel_paths = {"index.html", *(f"persons/{p['slug']}.html" for p in validated_persons)}
    broken_links_count = _count_broken_internal_links(
        index_html=index_html,
        rendered_persons=rendered_persons,
        valid_rel_paths=valid_rel_paths,
    )
    if broken_links_count > 0:
        raise ValueError(f"PUBLIC_SITE_BROKEN_INTERNAL_LINKS:{broken_links_count}")

    # 3. Write files only after all validation & rendering succeeded.
    out_root = Path(output_dir)
    assets_dir = out_root / "assets"
    persons_dir = out_root / "persons"
    assets_dir.mkdir(parents=True, exist_ok=True)
    persons_dir.mkdir(parents=True, exist_ok=True)

    index_path = out_root / "index.html"
    css_path = assets_dir / "style.css"
    sitemap_path = out_root / "sitemap.xml"
    llms_txt_path = out_root / "llms.txt"
    index_path.write_text(index_html, encoding="utf-8")
    css_path.write_text(css_text, encoding="utf-8")
    sitemap_path.write_text(sitemap_xml, encoding="utf-8")
    llms_txt_path.write_text(llms_txt, encoding="utf-8")

    person_pages: List[Dict[str, str]] = []
    for person, person_html in rendered_persons:
        p_path = persons_dir / f"{person['slug']}.html"
        p_path.write_text(person_html, encoding="utf-8")
        p_dir = persons_dir / str(person["slug"])
        p_dir.mkdir(parents=True, exist_ok=True)
        (p_dir / "index.html").write_text(_rebase_relative_links_deeper(person_html), encoding="utf-8")
        person_pages.append(
            {
                "person_uid": person["person_uid"],
                "person_name": person["person_name"],
                "slug": person["slug"],
                "path": str(p_path),
                "relative_url": f"persons/{person['slug']}.html",
            }
        )

    return {
        "status": "BUILT",
        "visibility": "public_safe",
        "output_dir": str(out_root),
        "site_title": resolved_site_title,
        "observed_until": resolved_observed_until,
        "index_path": str(index_path),
        "css_path": str(css_path),
        "sitemap_path": str(sitemap_path),
        "llms_txt_path": str(llms_txt_path),
        "broken_links_count": broken_links_count,
        "broken_internal_links": broken_links_count,
        "person_pages": person_pages,
        "page_count": 1 + len(person_pages),
    }


_HEX64_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_FORBIDDEN_SOURCE_FILENAMES = (".env", ".credentials", "mcp_acl", "secret", "token", "key")
_PUBLIC_REDISTRIBUTABLE_SOURCE_KINDS = frozenset({
    "official_notice",
    "league_notice",
    "official_roster",
    "cba_official_roster",
    "official_bulletin",
    "public_domain",
    "cc0",
    "cc_by",
})


def _load_verified_evidence_file(
    evidence_sha256: Optional[str],
    search_dirs: Sequence[Path],
) -> Optional[Tuple[Path, bytes]]:
    """Resolve and read a local evidence file, verifying its actual SHA-256 content digest."""
    sha = str(evidence_sha256 or "").strip().lower()
    if not _HEX64_RE.fullmatch(sha):
        return None
    for base in search_dirs:
        try:
            base_res = base.resolve()
        except OSError:
            continue
        if not base_res.is_dir():
            continue
        for ext in (".pdf", ".txt", ".md", ".html", ".json"):
            cand = base_res / f"{sha}{ext}"
            if not cand.exists() or cand.is_symlink():
                continue
            try:
                cand_res = cand.resolve()
            except OSError:
                continue
            if base_res not in cand_res.parents:
                continue
            low_name = cand_res.name.lower()
            if any(bad in low_name for bad in _FORBIDDEN_SOURCE_FILENAMES):
                continue
            if not cand_res.is_file():
                continue
            try:
                with cand_res.open("rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            if hashlib.sha256(data).hexdigest().lower() != sha:
                continue
            return cand_res, data
    return None


def _resolve_safe_evidence_file(
    evidence_sha256: Optional[str],
    search_dirs: Sequence[Path],
) -> Optional[Path]:
    """Resolve a local evidence file strictly by hex64 content digest inside whitelisted dirs."""
    verified = _load_verified_evidence_file(evidence_sha256, search_dirs)
    return verified[0] if verified is not None else None


def _source_slug_for_citation(cite: Mapping[str, Any]) -> str:
    key = _citation_dedup_key(cite, 0)
    raw_id = f"{key[0]}|{key[1]}|{cite.get('evidence_sha256') or ''}"
    digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12]
    return f"src-{digest}"


def build_multi_club_public_site(
    *,
    club_entries: Sequence[Mapping[str, Any]],
    person_cards: Sequence[Mapping[str, Any]],
    output_dir: str | Path,
    site_title: Optional[str] = None,
    observed_until: Optional[str] = None,
    base_url: Optional[str] = None,
    story_records: Optional[Sequence[Mapping[str, Any]]] = None,
    freshness_notice: Optional[str] = None,
    local_archive_viewer: bool = True,
    evidence_search_dirs: Optional[Sequence[Path | str]] = None,
    reusable_person_html: Optional[Mapping[str, Path | str]] = None,
) -> Dict[str, Any]:
    """Build a multi-club PUBLIC_SAFE static site with a shared lifetime `persons/pers-*.html` pool."""
    if not isinstance(club_entries, Sequence) or isinstance(club_entries, (str, bytes)) or not club_entries:
        _fail_visibility("club_entries:must_be_non_empty_sequence")
    if not isinstance(person_cards, Sequence) or isinstance(person_cards, (str, bytes)):
        _fail_visibility("person_cards:must_be_sequence")

    if site_title is not None:
        _verify_public_text_strict(str(site_title), label="site_title")
    if observed_until is not None:
        _verify_public_text_strict(str(observed_until), label="observed_until")
    if freshness_notice is not None:
        _verify_public_text_strict(str(freshness_notice), label="freshness_notice")
    clean_base_url: Optional[str] = None
    if base_url is not None and str(base_url).strip():
        clean_base_url = str(base_url).strip()
        _verify_public_text_strict(clean_base_url, label="base_url")

    resolved_site_title = (site_title or "CBA-KB | PUBLIC_SAFE").strip()
    resolved_observed_until = str(observed_until or "").strip()
    clean_freshness = str(freshness_notice or "").strip()
    if clean_freshness:
        resolved_observed_until = (
            f"{resolved_observed_until} · {clean_freshness}"
            if resolved_observed_until
            else clean_freshness
        )

    # 1. Validate & deduplicate all person cards globally (shared lifetime person pool)
    validated_persons: List[Dict[str, Any]] = []
    seen_person_uids: set[str] = set()
    used_slugs: set[str] = set()
    for idx, pcard in enumerate(person_cards):
        p_md, p_citations = _validate_card_payload(pcard, label=f"person_cards[{idx}]")
        _assert_no_redacted_links(p_md, label=f"person_cards[{idx}]")
        person_sub = pcard.get("person") if isinstance(pcard.get("person"), Mapping) else {}
        bio_raw = pcard.get("bio_profile")
        if hasattr(bio_raw, "to_dict") and callable(bio_raw.to_dict):
            bio_map = project_public_bio(bio_raw.to_dict())
        elif isinstance(bio_raw, Mapping):
            bio_map = project_public_bio(bio_raw)
        else:
            bio_map = None
        person_uid = str(
            pcard.get("person_uid")
            or (bio_map.get("person_uid") if bio_map else None)
            or person_sub.get("person_uid")
            or person_sub.get("player_uid")
            or ""
        ).strip()
        if person_uid and person_uid in seen_person_uids:
            continue
        if person_uid:
            seen_person_uids.add(person_uid)
        slug = _derive_slug(pcard, index=idx, used=used_slugs)
        person_name = str(
            pcard.get("person_name")
            or pcard.get("canonical_name")
            or (bio_map.get("canonical_name") if bio_map else None)
            or person_sub.get("player_name")
            or person_uid
            or slug
        ).strip()
        if not person_uid:
            person_uid = slug
        reg_raw = pcard.get("registration_profile")
        reg_map = dict(reg_raw) if isinstance(reg_raw, Mapping) else None
        lead_plain = str(pcard.get("lead_plain_text") or "").strip()
        if not lead_plain and isinstance(pcard.get("lead_paragraph"), Mapping):
            lead_plain = str(pcard["lead_paragraph"].get("lead_plain_text") or "").strip()
        if lead_plain:
            _verify_public_text_strict(lead_plain, label=f"person_cards[{idx}].lead_plain_text")
        if bio_map is not None:
            _verify_mapping_values_public_safe(bio_map, label=f"person_cards[{idx}].bio_profile")
        if reg_map is not None:
            _verify_mapping_values_public_safe(reg_map, label=f"person_cards[{idx}].registration_profile")
        overseas_raw = pcard.get("overseas_tenures")
        if isinstance(overseas_raw, Sequence) and not isinstance(overseas_raw, (str, bytes)):
            _verify_mapping_values_public_safe(overseas_raw, label=f"person_cards[{idx}].overseas_tenures")
        youth_raw = pcard.get("youth_national_tenures")
        if isinstance(youth_raw, Sequence) and not isinstance(youth_raw, (str, bytes)):
            _verify_mapping_values_public_safe(youth_raw, label=f"person_cards[{idx}].youth_national_tenures")

        validated_persons.append(
            {
                "person_uid": person_uid,
                "person_name": person_name,
                "slug": slug,
                "markdown": p_md,
                "citations": p_citations,
                "observed_until": str(pcard.get("observed_until") or "").strip(),
                "card_style": str(pcard.get("card_style") or "").strip(),
                "bio_profile": bio_map,
                "registration_profile": reg_map,
                "entity_role": str(pcard.get("entity_role") or "").strip(),
                "lead_plain_text": lead_plain,
                "projected_stories": list(pcard.get("projected_stories") or ()),
                "person": dict(person_sub) if person_sub else {},
                "birth_date": pcard.get("birth_date"),
                "external_entity_ids": dict(pcard.get("external_entity_ids") or {}) if isinstance(pcard.get("external_entity_ids"), Mapping) else {},
                "roster_change_events": list(pcard.get("roster_change_events") or ()),
                "availability_status": dict(pcard.get("availability_status") or {}) if isinstance(pcard.get("availability_status"), Mapping) else None,
                "injury_events": list(pcard.get("injury_events") or ()),
            }
        )

    # 2. Validate club entries & map club tokens -> org_slug / active navbox roster
    from .club_registry import ClubRegistry
    _club_reg_links = ClubRegistry.builtin()
    validated_clubs: List[Dict[str, Any]] = []
    used_org_slugs: set[str] = set()
    club_lookup_by_token: Dict[str, Dict[str, Any]] = {}
    roster_persons = [p for p in validated_persons if not _is_chronicler_person(p)]

    for idx, entry in enumerate(club_entries):
        club_card = entry.get("club_card")
        if not isinstance(club_card, Mapping):
            _fail_visibility(f"club_entries[{idx}]:missing_club_card")
        club_md, club_citations = _validate_card_payload(club_card, label=f"club_entries[{idx}]")
        _assert_no_redacted_links(club_md, label=f"club_entries[{idx}]")
        org_id = str(club_card.get("organization_id") or "").strip()
        club_name = str(
            club_card.get("club_name") or club_card.get("canonical_name") or org_id or f"Club {idx + 1}"
        ).strip()
        short_name = str(club_card.get("short_name") or club_name).strip()
        raw_slug = str(entry.get("org_slug") or org_id or short_name or f"club-{idx + 1}").strip().lower()
        org_slug = _SLUG_SAFE_RE.sub("-", raw_slug).strip("-_") or f"club-{idx + 1}"
        if org_slug in used_org_slugs:
            raise ValueError(f"PUBLIC_SITE_DUPLICATE_ORG_SLUG:{org_slug}")
        used_org_slugs.add(org_slug)
        active_uids = entry.get("active_person_uids")
        if active_uids is not None:
            active_set = {str(u).strip() for u in active_uids if str(u).strip()}
            nav_members = [p for p in roster_persons if p["person_uid"] in active_set]
        else:
            nav_members = list(roster_persons)

        historical = set(entry.get("historical_person_uids") or ())
        _spec_c = _club_reg_links.get_spec(org_id) if org_id else None
        club_status = str(
            club_card.get("club_status")
            or entry.get("status")
            or (_spec_c.status if _spec_c else "ACTIVE")
        ).strip().upper()
        c_info = {
            "organization_id": org_id,
            "club_name": club_name,
            "short_name": short_name,
            "club_status": club_status,
            "org_slug": org_slug,
            "club_md": club_md,
            "club_citations": club_citations,
            "club_deck": str(club_card.get("club_deck") or "").strip(),
            "club_infobox": list(club_card.get("club_infobox") or ()),
            "championship_count": int(club_card.get("championship_count") or 0),
            "seasons": list(club_card.get("seasons") or ()),
            "club_is_wiki_v241": str(club_card.get("card_style") or "").strip() == "wiki_v241",
            "observed_until": str(resolved_observed_until or club_card.get("observed_until") or "").strip(),
            "nav_members": nav_members,
            "historical_members": [
                p for p in roster_persons if p["person_uid"] in historical
            ],
            "roster_change_events": list(club_card.get("roster_change_events") or ()),
        }
        validated_clubs.append(c_info)
        for tok in (org_id, club_name, short_name, org_slug):
            if tok:
                club_lookup_by_token[tok.casefold()] = c_info

    # 3. Render club pages at clubs/<org_slug>/index.html
    _club_by_oid = {c_info["organization_id"]: c_info for c_info in validated_clubs if c_info.get("organization_id")}
    _all_linkable_club_names = _club_reg_links.iter_linkable_names()
    club_entity_links = _build_person_entity_links(validated_persons, href_prefix="../../persons/")

    evidence_dirs: List[Path] = [Path(d) for d in (evidence_search_dirs or ())]
    sources_registry: Dict[str, Dict[str, Any]] = {}
    raw_pdfs_to_copy: Dict[str, bytes] = {}

    def _register_source_entry(cite: Mapping[str, Any], entity_label: str) -> Tuple[str, Optional[str]]:
        slug = _source_slug_for_citation(cite)
        sha = str(cite.get("evidence_sha256") or cite.get("raw_sha256") or "").strip().lower()
        spage = cite.get("source_page")
        page_frag = f"#page={int(spage)}" if isinstance(spage, int) or (isinstance(spage, str) and spage.strip().isdigit()) else ""
        entry = sources_registry.get(slug)
        if entry is None:
            verified_file = _load_verified_evidence_file(sha, evidence_dirs) if sha else None
            pdf_rel: Optional[str] = None
            text_excerpt = ""
            if verified_file is not None:
                matched_file, verified_bytes = verified_file
                if matched_file.suffix.lower() == ".pdf" and local_archive_viewer:
                    pdf_name = f"{sha[:12]}.pdf"
                    pdf_rel = f"sources/raw/{pdf_name}"
                    raw_pdfs_to_copy[pdf_name] = verified_bytes
                elif matched_file.suffix.lower() in (".txt", ".md", ".html", ".json"):
                    kind_low = str(cite.get("source_kind") or "").strip().lower()
                    redist_status = str(cite.get("redistribution_status") or "").strip().lower()
                    is_public_redistributable = (
                        kind_low in _PUBLIC_REDISTRIBUTABLE_SOURCE_KINDS
                        or cite.get("public_redistributable") is True
                        or redist_status in {"public_redistributable", "open_license", "official_public_notice"}
                    )
                    if local_archive_viewer or is_public_redistributable:
                        text_excerpt = verified_bytes.decode("utf-8", errors="replace")[:4000]
            entry = {
                "slug": slug,
                "cite": dict(cite),
                "pdf_rel": pdf_rel,
                "page_frag": page_frag,
                "text_excerpt": text_excerpt,
                "entities": [],
            }
            sources_registry[slug] = entry
        if entity_label and entity_label not in entry["entities"]:
            entry["entities"].append(entity_label)
        pdf_href_rel = f"{entry['pdf_rel']}{page_frag or entry['page_frag']}" if entry.get("pdf_rel") else None
        return slug, pdf_href_rel

    rendered_clubs: List[Tuple[Dict[str, Any], str]] = []
    for c_info in validated_clubs:
        c_dedup_cites, c_cite_map = _deduplicate_citations_with_remap(c_info["club_citations"])
        c_source_links: Dict[int, Tuple[str, Optional[str]]] = {}
        for c_idx, c_item in enumerate(c_dedup_cites, start=1):
            s_slug, p_rel = _register_source_entry(c_item, c_info["club_name"])
            c_source_links[c_idx] = (
                f"../../sources/{s_slug}.html",
                f"../../{p_rel}" if p_rel else None,
            )
        c_seen_fnrefs: set[int] = set()
        other_club_links: List[Tuple[str, str]] = []
        for cname, oid in _all_linkable_club_names:
            _eff_oid = oid if oid in _club_by_oid else ("ORG-CBA-NINGBO" if oid == "ORG-CBA-BAYI" and "ORG-CBA-NINGBO" in _club_by_oid else None)
            if _eff_oid is not None and _eff_oid != c_info.get("organization_id") and cname in c_info["club_md"]:
                other_club_links.append((cname, f"../../clubs/{_club_by_oid[_eff_oid]['org_slug']}/index.html"))
        c_body_html = _markdown_to_html(
            c_info["club_md"],
            entity_links=[*[pair for pair in club_entity_links if pair[0] in c_info["club_md"]], *other_club_links],
            max_citation_index=len(c_info["club_citations"]),
            seen_fnrefs=c_seen_fnrefs,
            strip_references_section=bool(c_dedup_cites and c_info["club_is_wiki_v241"]),
            strip_deck=True,
            citation_index_map=c_cite_map,
        )
        c_ref_bar, c_footnotes_html = _render_footnotes_section(
            c_dedup_cites,
            has_inline_refs=bool(c_seen_fnrefs),
            is_wiki_v241=c_info["club_is_wiki_v241"],
            source_links=c_source_links,
        )
        # Editorial Club Masthead + 5-slot Infobox + Signal Row + Season Filter Pills
        c_ib_rows = "".join(
            f"<tr><th>{html.escape(str(k))}</th><td>{html.escape(str(v))}</td></tr>"
            for k, v in (c_info.get("club_infobox") or ())
        )
        c_infobox_html = (
            '<aside class="wiki-infobox">\n'
            f'  <div class="verdict"><div class="verdict-num">{len(c_info["nav_members"])}</div><div>当季在册人数</div></div>\n'
            f'  <h3>{html.escape(c_info["club_name"])}</h3>\n'
            f'  <table><tbody>{c_ib_rows}</tbody></table>\n'
            "</aside>"
            if c_ib_rows
            else ""
        )
        c_deck_html = f'<p class="deck">{html.escape(c_info["club_deck"])}</p>' if c_info.get("club_deck") else ""
        c_masthead = (
            '<header class="masthead">\n'
            f'  <div><span class="kicker">CBA 俱乐部百科 2.0</span><h1>{html.escape(c_info["club_name"])}</h1>{c_deck_html}</div>\n'
            f"  {c_infobox_html}\n"
            "</header>"
        )
        c_seasons = c_info.get("seasons") or []
        c_champ_n = int(c_info.get("championship_count") or 0)
        c_champ_card = (
            f'  <div class="signal-card"><div class="signal-label">CBA 总冠军</div><div class="signal-val">{c_champ_n} 次</div></div>\n'
            if c_champ_n > 0
            else ""
        )
        c_signal_row = (
            '<section class="signal-row">\n'
            f'  <div class="signal-card"><div class="signal-label">当季在册</div><div class="signal-val">{len(c_info["nav_members"])}</div></div>\n'
            f'  <div class="signal-card"><div class="signal-label">覆盖赛季</div><div class="signal-val">{len(c_seasons)}</div></div>\n'
            f'  <div class="signal-card"><div class="signal-label">历年在档</div><div class="signal-val">{len(c_info["nav_members"]) + len(c_info["historical_members"])}</div></div>\n'
            f"{c_champ_card}"
            "</section>"
        )
        c_pills = "".join(
            f'<button type="button" class="filter-pill" data-season="{html.escape(str(s), quote=True)}" '
            f'onclick="filterSeason(this, \'{html.escape(str(s), quote=True)}\')">{html.escape(str(s))}</button>'
            for s in reversed(c_seasons)
        )
        c_filters_html = (
            '<div class="filters" role="group" aria-label="赛季筛选">\n'
            '  <button type="button" class="filter-pill active" onclick="filterSeason(this, \'ALL\')">全部赛季</button>\n'
            f"  {c_pills}\n"
            "</div>\n"
            "<script>\n"
            "function filterSeason(btn, season) {\n"
            "  document.querySelectorAll('.filters .filter-pill').forEach(b => b.classList.remove('active'));\n"
            "  btn.classList.add('active');\n"
            "  const body = document.querySelector('article.card-body');\n"
            "  if (!body) return;\n"
            "  const children = Array.from(body.children);\n"
            "  const blocks = [];\n"
            "  let cur = null;\n"
            "  for (const el of children) {\n"
            "    const tag = el.tagName;\n"
            "    if (tag === 'H3') {\n"
            "      const m = (el.textContent || '').trim().match(/^(\\d{4}-\\d{4})\\b/);\n"
            "      if (m) {\n"
            "        cur = { season: m[1], els: [el] };\n"
            "        blocks.push(cur);\n"
            "        continue;\n"
            "      }\n"
            "      cur = null;\n"
            "    } else if (tag === 'H1' || tag === 'H2') {\n"
            "      cur = null;\n"
            "    } else if (cur) {\n"
            "      cur.els.push(el);\n"
            "    }\n"
            "  }\n"
            "  for (const blk of blocks) {\n"
            "    const show = (season === 'ALL' || blk.season === season);\n"
            "    for (const el of blk.els) {\n"
            "      el.classList.toggle('hidden', !show);\n"
            "    }\n"
            "  }\n"
            "}\n"
            "</script>"
            if c_seasons
            else ""
        )
        _nav_seen_uids: set[str] = set()
        _all_club_nav_members: List[Dict[str, Any]] = []
        for _nm in (*c_info["nav_members"], *c_info["historical_members"]):
            _nuid = str(_nm.get("person_uid") or _nm.get("slug") or "")
            if _nuid and _nuid not in _nav_seen_uids:
                _nav_seen_uids.add(_nuid)
                _all_club_nav_members.append(_nm)
        c_nav_items = "\n".join(
            f'      <li><a href="../../persons/{html.escape(p["slug"], quote=True)}.html">'
            f'{html.escape(p["person_name"])}</a></li>'
            for p in _all_club_nav_members
        )
        c_navbox_html = (
            '<nav class="squad-navbox">\n'
            "  <details open>\n"
            f'    <summary>当季在册成员导航（{len(c_info["nav_members"])}人）</summary>\n'
            '    <ul class="entity-list">\n'
            f"{c_nav_items}\n"
            "    </ul>\n"
            "  </details>\n"
            "</nav>"
            if c_nav_items
            else ""
        )
        c_events_html = _render_roster_events_html(c_info.get("roster_change_events") or ())
        c_article_html = (
            '<article class="card-body">\n'
            f"{c_masthead}\n"
            f"{c_signal_row}\n"
            f"{c_filters_html}\n"
            f"{c_body_html}\n"
            f"{c_events_html}\n"
            f"{c_ref_bar}\n"
            "</article>"
        )
        c_json_ld: Dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "SportsTeam",
            "name": c_info["club_name"],
        }
        if c_info["organization_id"]:
            c_json_ld["identifier"] = f"clubs/{c_info['org_slug']}/index.html"
        if c_info["observed_until"]:
            c_json_ld["dateModified"] = c_info["observed_until"]
        breadcrumb_html = '<nav class="breadcrumb"><a href="../../index.html">&larr; 返回总览</a></nav>'
        club_html = _render_html_document(
            title=f"{c_info['club_name']} - {resolved_site_title}",
            site_title=resolved_site_title,
            css_href="../../assets/style.css",
            home_href="../../index.html",
            json_ld=c_json_ld,
            body_html="\n".join(part for part in (c_article_html, c_navbox_html, c_footnotes_html) if part),
            observed_until=c_info["observed_until"],
            breadcrumb_html=breadcrumb_html,
            meta_description=f"{c_info['club_name']} 公开百科与跨赛季阵容档案",
        )
        _verify_public_text_strict(club_html, label=f"clubs/{c_info['org_slug']}/index.html")
        _assert_no_redacted_links(club_html, label=f"clubs/{c_info['org_slug']}/index.html")
        rendered_clubs.append((c_info, club_html))

    # 4. Render shared lifetime person pages at persons/<slug>.html
    rendered_persons: List[Tuple[Dict[str, Any], str]] = []
    reused_person_uids: List[str] = []
    stories_for_rel = list(story_records or ())
    shared_person_links = _build_person_entity_links(validated_persons, href_prefix="")
    _base_valid_paths = {
        "index.html",
        *(f"clubs/{c['org_slug']}/index.html" for c in validated_clubs),
        *(f"clubs/{c['org_slug']}.html" for c in validated_clubs),
        *(f"persons/{p['slug']}.html" for p in validated_persons),
    }
    for person in validated_persons:
        _reuse_src = (reusable_person_html or {}).get(person["person_uid"])
        if _reuse_src is not None:
            _reuse_path = Path(_reuse_src)
            if _reuse_path.is_file() and not _reuse_path.is_symlink():
                _p_dedup_cites, _ = _deduplicate_citations_with_remap(person["citations"])
                for _p_item in _p_dedup_cites:
                    _register_source_entry(_p_item, person["person_name"])
                _cand_html = _reuse_path.read_text(encoding="utf-8")
                _cur_valid = _base_valid_paths | {
                    *(f"sources/{slug}.html" for slug in sources_registry),
                    *(f"sources/raw/{pdf_name}" for pdf_name in raw_pdfs_to_copy),
                }
                _links_ok = True
                for _href in re.findall(r'href="([^"#]+)"', _cand_html):
                    if _href.startswith(("http://", "https://", "mailto:", "../assets/")):
                        continue
                    _res_href = _href[3:] if _href.startswith("../") else f"persons/{_href}"
                    if _res_href not in _cur_valid:
                        _links_ok = False
                        break
                if _links_ok:
                    _verify_public_text_strict(_cand_html, label=f"persons/{person['slug']}.html")
                    _assert_no_redacted_links(_cand_html, label=f"persons/{person['slug']}.html")
                    rendered_persons.append((person, _cand_html))
                    reused_person_uids.append(str(person["person_uid"]))
                    continue
        p_obs = resolved_observed_until or person["observed_until"]
        p_is_wiki_v241 = person["card_style"] == "wiki_v241"
        p_sub = person.get("person") or {}
        reg_map = person.get("registration_profile") or {}
        bio_map = person.get("bio_profile") or {}
        cur_club_str = str(
            reg_map.get("current_club")
            or p_sub.get("current_club")
            or bio_map.get("current_club")
            or ""
        ).strip()
        cur_club_info = club_lookup_by_token.get(cur_club_str.casefold()) if cur_club_str else None
        if cur_club_info is None:
            # Check if person is in any club's nav_members
            for c_info in validated_clubs:
                if any(m["person_uid"] == person["person_uid"] for m in c_info["nav_members"]):
                    cur_club_info = c_info
                    break

        co_entity_links: List[Tuple[str, str]] = []
        _seen_link_tokens: set[str] = set()
        for cname, oid in _all_linkable_club_names:
            _eff_oid = oid if oid in _club_by_oid else ("ORG-CBA-NINGBO" if oid == "ORG-CBA-BAYI" and "ORG-CBA-NINGBO" in _club_by_oid else None)
            if _eff_oid is not None and cname not in _seen_link_tokens:
                _seen_link_tokens.add(cname)
                co_entity_links.append((cname, f"../clubs/{_club_by_oid[_eff_oid]['org_slug']}/index.html"))
        for c_info in validated_clubs:
            if c_info["club_name"] not in _seen_link_tokens:
                _seen_link_tokens.add(c_info["club_name"])
                co_entity_links.append((c_info["club_name"], f"../clubs/{c_info['org_slug']}/index.html"))
            if c_info["short_name"] != c_info["club_name"] and c_info["short_name"] not in _seen_link_tokens:
                _seen_link_tokens.add(c_info["short_name"])
                co_entity_links.append((c_info["short_name"], f"../clubs/{c_info['org_slug']}/index.html"))
        co_entity_links.sort(key=lambda pair: len(pair[0]), reverse=True)
        body = person["markdown"]
        co_entity_links.extend(
            (name, href) for name, href in shared_person_links
            if href != f'{person["slug"]}.html' and name in body
        )

        p_dedup_cites, p_cite_map = _deduplicate_citations_with_remap(person["citations"])
        p_source_links: Dict[int, Tuple[str, Optional[str]]] = {}
        for p_idx, p_item in enumerate(p_dedup_cites, start=1):
            s_slug, p_rel = _register_source_entry(p_item, person["person_name"])
            p_source_links[p_idx] = (
                f"../sources/{s_slug}.html",
                f"../{p_rel}" if p_rel else None,
            )
        p_seen_fnrefs: set[int] = set()
        p_body_html = _markdown_to_html(
            person["markdown"],
            entity_links=co_entity_links,
            max_citation_index=len(person["citations"]),
            seen_fnrefs=p_seen_fnrefs,
            strip_references_section=bool(p_dedup_cites and p_is_wiki_v241),
            citation_index_map=p_cite_map,
        )
        p_ref_bar, p_footnotes_html = _render_footnotes_section(
            p_dedup_cites,
            has_inline_refs=bool(p_seen_fnrefs),
            is_wiki_v241=p_is_wiki_v241,
            source_links=p_source_links,
        )
        infobox_html = _render_wiki_infobox(person, entity_links=co_entity_links)
        p_lead_plain = str(person.get("lead_plain_text") or "").strip()
        p_masthead = (
            '<header class="masthead">\n'
            f'  <div><span class="kicker">CBA 人物档案</span><h1>{html.escape(person["person_name"])}</h1>'
            + (f'<p class="deck">{html.escape(p_lead_plain)}</p>' if p_lead_plain else "")
            + "</div>\n"
            f"  {infobox_html}\n"
            "</header>"
        )
        p_ext_html = _render_external_ids_html(person)
        p_rce_html = _render_roster_events_html(person.get("roster_change_events") or ())
        p_avail_html = _render_availability_status_html(person.get("availability_status"))
        p_inj_html = _render_injury_events_html(person.get("injury_events") or (), entity_links=co_entity_links)
        p_article_html = (
            '<article class="card-body">\n'
            f"{p_masthead}\n"
            f"{p_ext_html}\n"
            f"{p_rce_html}\n"
            + (f"{p_avail_html}\n" if p_avail_html else "")
            + (f"{p_inj_html}\n" if p_inj_html else "")
            + f"{p_body_html}\n"
            f"{p_ref_bar}\n"
            "</article>"
        )

        related_list = compute_related_persons(
            person,
            validated_persons,
            story_records=stories_for_rel,
            max_related=8,
        )
        related_items = "\n".join(
            f'    <li><a href="{html.escape(rel["slug"], quote=True)}.html">'
            f'{html.escape(rel["person_name"])}</a>'
            f'<span class="relation-badge">{html.escape(rel["relation_label"])}</span></li>'
            for rel in related_list
        )
        related_html = (
            '<section class="related-persons">\n'
            "  <h2>关联人物</h2>\n"
            '  <ul class="entity-list">\n'
            f"{related_items}\n"
            "  </ul>\n"
            "</section>"
            if related_list
            else ""
        )

        is_chron = _is_chronicler_person(person)
        nav_members = cur_club_info["nav_members"] if cur_club_info is not None else []
        navbox_items = "\n".join(
            f'      <li><a href="{html.escape(other["slug"], quote=True)}.html">'
            f'{html.escape(other["person_name"])}</a></li>'
            for other in nav_members
            if other["slug"] != person["slug"]
        )
        navbox_html = (
            '<nav class="squad-navbox">\n'
            "  <details>\n"
            f"    <summary>{html.escape(cur_club_info['short_name'])} 当季在册阵容导航（{len(nav_members)}人）</summary>\n"
            '    <ul class="entity-list">\n'
            f'      <li><a href="../clubs/{html.escape(cur_club_info["org_slug"], quote=True)}/index.html">{html.escape(cur_club_info["club_name"])}</a></li>\n'
            f"{navbox_items}\n"
            "    </ul>\n"
            "  </details>\n"
            "</nav>"
        ) if (not is_chron and cur_club_info is not None and nav_members) else ""

        if cur_club_info is not None:
            breadcrumb_html = (
                '<nav class="breadcrumb">'
                '<a href="../index.html">总览</a> / '
                f'<a href="../clubs/{html.escape(cur_club_info["org_slug"], quote=True)}/index.html">{html.escape(cur_club_info["club_name"])}</a>'
                "</nav>"
            )
            meta_desc = person["lead_plain_text"] or f"{person['person_name']} — {cur_club_info['club_name']}"
        else:
            breadcrumb_html = '<nav class="breadcrumb"><a href="../index.html">&larr; 返回总览</a></nav>'
            meta_desc = person["lead_plain_text"] or person["person_name"]

        person_json_ld: Dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "Person",
            "name": person["person_name"],
            "identifier": person["person_uid"],
            "description": meta_desc,
        }
        if is_chron:
            person_json_ld["affiliation"] = {
                "@type": "Organization",
                "name": str(bio_map.get("media_outlet") or bio_map.get("organization_name") or "媒体机构"),
            }
        elif cur_club_str or cur_club_info is not None:
            person_json_ld["affiliation"] = {
                "@type": "SportsTeam",
                "name": cur_club_str or cur_club_info["club_name"],
            }
        raw_job_title = str(
            bio_map.get("current_role") or bio_map.get("position") or person.get("entity_role") or ""
        ).strip()
        job_title = format_role_zh(raw_job_title) if raw_job_title else ""
        if _is_displayable_infobox_value(job_title):
            person_json_ld["jobTitle"] = job_title
        if p_obs:
            person_json_ld["dateModified"] = p_obs
        person_html = _render_html_document(
            title=f"{person['person_name']} - {resolved_site_title}",
            site_title=resolved_site_title,
            css_href="../assets/style.css",
            home_href="../index.html",
            json_ld=person_json_ld,
            body_html="\n".join(part for part in (p_article_html, related_html, navbox_html, p_footnotes_html) if part),
            observed_until=p_obs,
            breadcrumb_html=breadcrumb_html,
            meta_description=meta_desc,
        )
        _verify_public_text_strict(person_html, label=f"persons/{person['slug']}.html")
        _assert_no_redacted_links(person_html, label=f"persons/{person['slug']}.html")
        rendered_persons.append((person, person_html))

    # 5. Render unified portal root index.html + local sources/*.html
    club_cards_list_html = "\n".join(
        f'    <li><a href="clubs/{html.escape(c["org_slug"], quote=True)}/index.html">{html.escape(c["club_name"])}</a>'
        + (
            f'（历史解散球队 · 历年在档 {len(c["historical_members"])} 人）</li>'
            if c.get("club_status") == "HISTORICAL_DISSOLVED" and len(c["nav_members"]) == 0
            else f'（当季在册 {len(c["nav_members"])} 人）</li>'
        )
        for c in validated_clubs
    )
    person_pool_items = "\n".join(
        f'    <li><a href="persons/{html.escape(p["slug"], quote=True)}.html">{html.escape(p["person_name"])}</a></li>'
        for p in validated_persons
    )
    portal_body = (
        '<article class="card-body">\n'
        '<header class="masthead">\n'
        f'  <div><span class="kicker">CBA-KB 公开百科</span><h1><span class="headline-mark">{html.escape(resolved_site_title)}</span></h1>'
        f'  <p class="deck">公开百科门户 · 覆盖 {len(validated_clubs)} 支俱乐部 · 共享人物档案 {len(validated_persons)} 人</p></div>\n'
        f'  <div class="verdict"><div class="verdict-num">{len(validated_persons)}</div><div>在档人物档案</div></div>\n'
        "</header>\n"
        '<section class="signal-row">\n'
        f'  <div class="signal-card"><div class="signal-label">覆盖俱乐部</div><div class="signal-val">{len(validated_clubs)}</div></div>\n'
        f'  <div class="signal-card"><div class="signal-label">共享人物池</div><div class="signal-val">{len(validated_persons)}</div></div>\n'
        f'  <div class="signal-card"><div class="signal-label">溯源凭证</div><div class="signal-val">{len(sources_registry)}</div></div>\n'
        "</section>\n"
        '<div class="filters"><button type="button" class="filter-pill active">全部俱乐部</button></div>\n'
        "  <h2>俱乐部全景馆</h2>\n"
        f'  <ul class="entity-list">\n{club_cards_list_html}\n  </ul>\n'
        "  <h2>共享人物档案池</h2>\n"
        f'  <ul class="entity-list">\n{person_pool_items}\n  </ul>\n'
        "</article>"
    )
    portal_json_ld = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": resolved_site_title,
        "dateModified": resolved_observed_until or None,
    }
    index_html = _render_html_document(
        title=resolved_site_title,
        site_title=resolved_site_title,
        css_href="assets/style.css",
        home_href="index.html",
        json_ld=portal_json_ld,
        body_html=portal_body,
        observed_until=resolved_observed_until,
        meta_description=f"{resolved_site_title} — 多俱乐部共享人物池公开百科门户",
    )
    _verify_public_text_strict(index_html, label="index.html")
    _assert_no_redacted_links(index_html, label="index.html")

    css_text = _render_style_css()
    sitemap_xml = _build_sitemap_xml(
        base_url=clean_base_url,
        person_slugs=[p["slug"] for p in validated_persons],
        observed_until=resolved_observed_until,
    )
    llms_txt = _build_llms_txt(
        site_title=resolved_site_title,
        club_name=" / ".join(c["club_name"] for c in validated_clubs),
        observed_until=resolved_observed_until,
        validated_persons=validated_persons,
        base_url=clean_base_url,
    )
    _verify_public_text_strict(sitemap_xml, label="sitemap.xml")
    _assert_no_redacted_links(sitemap_xml, label="sitemap.xml")
    _verify_public_text_strict(llms_txt, label="llms.txt")
    _assert_no_redacted_links(llms_txt, label="llms.txt")

    valid_rel_paths = {
        "index.html",
        *(f"clubs/{c['org_slug']}/index.html" for c in validated_clubs),
        *(f"clubs/{c['org_slug']}.html" for c in validated_clubs),
        *(f"persons/{p['slug']}.html" for p in validated_persons),
        *(f"sources/{slug}.html" for slug in sources_registry),
        *(f"sources/raw/{pdf_name}" for pdf_name in raw_pdfs_to_copy),
    }
    broken_links_count = 0
    for href in re.findall(r'href="([^"#]+)"', index_html):
        if href.startswith(("http://", "https://", "mailto:", "assets/")):
            continue
        if href not in valid_rel_paths:
            broken_links_count += 1
    for c_info, c_html in rendered_clubs:
        for href in re.findall(r'href="([^"#]+)"', c_html):
            if href.startswith(("http://", "https://", "mailto:", "../../assets/")):
                continue
            resolved = href[6:] if href.startswith("../../") else f"clubs/{c_info['org_slug']}/{href}"
            if resolved not in valid_rel_paths:
                broken_links_count += 1
    for _person, p_html in rendered_persons:
        for href in re.findall(r'href="([^"#]+)"', p_html):
            if href.startswith(("http://", "https://", "mailto:", "../assets/")):
                continue
            resolved = href[3:] if href.startswith("../") else f"persons/{href}"
            if resolved not in valid_rel_paths:
                broken_links_count += 1
    if broken_links_count > 0:
        raise ValueError(f"PUBLIC_SITE_BROKEN_INTERNAL_LINKS:{broken_links_count}")

    # 6. Write files to disk
    out_root = Path(output_dir)
    assets_dir = out_root / "assets"
    persons_dir = out_root / "persons"
    assets_dir.mkdir(parents=True, exist_ok=True)
    persons_dir.mkdir(parents=True, exist_ok=True)

    index_path = out_root / "index.html"
    css_path = assets_dir / "style.css"
    sitemap_path = out_root / "sitemap.xml"
    llms_txt_path = out_root / "llms.txt"
    index_path.write_text(index_html, encoding="utf-8")
    css_path.write_text(css_text, encoding="utf-8")
    sitemap_path.write_text(sitemap_xml, encoding="utf-8")
    llms_txt_path.write_text(llms_txt, encoding="utf-8")

    for c_info, c_html in rendered_clubs:
        c_dir = out_root / "clubs" / c_info["org_slug"]
        c_dir.mkdir(parents=True, exist_ok=True)
        (c_dir / "index.html").write_text(c_html, encoding="utf-8")
        flat_club_html = c_html.replace('href="../../', 'href="../')
        (out_root / "clubs" / f"{c_info['org_slug']}.html").write_text(flat_club_html, encoding="utf-8")
        if c_info["org_slug"].startswith("org-cba-"):
            short_slug = c_info["org_slug"].removeprefix("org-cba-")
            if short_slug and short_slug not in used_org_slugs:
                short_dir = out_root / "clubs" / short_slug
                short_dir.mkdir(parents=True, exist_ok=True)
                (short_dir / "index.html").write_text(c_html, encoding="utf-8")

    # Write local provenance pages at sources/<slug>.html and raw PDFs (when local_archive_viewer=True)
    sources_dir = out_root / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)
    if local_archive_viewer and raw_pdfs_to_copy:
        raw_dir = sources_dir / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        for pdf_name, pdf_bytes in raw_pdfs_to_copy.items():
            (raw_dir / pdf_name).write_bytes(pdf_bytes)
    for s_slug, s_entry in sources_registry.items():
        c_item = s_entry["cite"]
        s_title = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1: \2", str(c_item.get("label") or c_item.get("title") or s_slug).strip())
        s_url = str(c_item.get("url") or "").strip()
        s_pub = str(c_item.get("publisher") or "官方/公开归档").strip()
        s_date = str(c_item.get("published_at") or c_item.get("published_date") or "未标注").strip()
        s_sha = str(c_item.get("evidence_sha256") or c_item.get("raw_sha256") or "未绑定").strip()
        s_pdf_rel = s_entry.get("pdf_rel")
        s_page_frag = s_entry.get("page_frag") or ""
        pdf_btn = (
            f'<p><a class="filter-pill active" href="../{html.escape(s_pdf_rel + s_page_frag, quote=True)}" target="_blank">打开本地原件 PDF ({html.escape(s_page_frag or "#page=1")})</a></p>'
            if (local_archive_viewer and s_pdf_rel)
            else ""
        )
        ext_link = (
            f'<p><a href="{html.escape(s_url, quote=True)}" target="_blank" rel="noopener noreferrer">源站外链 &#8599;</a></p>'
            if s_url
            else ""
        )
        _clean_excerpt = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1: \2", s_entry["text_excerpt"]) if s_entry.get("text_excerpt") else ""
        excerpt_html = (
            f'<section><h2>本地归档原文摘录</h2><pre style="white-space:pre-wrap;font-family:inherit;">{html.escape(_clean_excerpt)}</pre></section>'
            if _clean_excerpt
            else ""
        )
        entities_html = "、".join(html.escape(e) for e in s_entry.get("entities") or ()) or "全站档案"
        src_body = (
            '<article class="card-body">\n'
            '<header class="masthead">\n'
            f'  <div><span class="kicker">CBA 溯源档案</span><h1>{html.escape(s_title)}</h1>'
            f'  <p class="deck">来源方：{html.escape(s_pub)} · 发布日期：{html.escape(s_date)}</p></div>\n'
            '</header>\n'
            '<table class="wiki-table"><tbody>\n'
            f'  <tr><th>SHA-256 指纹</th><td><code>{html.escape(s_sha)}</code></td></tr>\n'
            f'  <tr><th>关联在档主体</th><td>{entities_html}</td></tr>\n'
            f'  <tr><th>本地原件直阅模式</th><td>{"开启 (local_archive_viewer=True)" if local_archive_viewer else "公网受限模式 (local_archive_viewer=False)"}</td></tr>\n'
            "</tbody></table>\n"
            f"{pdf_btn}\n{ext_link}\n{excerpt_html}\n"
            "</article>"
        )
        src_html = _render_html_document(
            title=f"{s_title} - 溯源凭证 - {resolved_site_title}",
            site_title=resolved_site_title,
            css_href="../assets/style.css",
            home_href="../index.html",
            json_ld={"@context": "https://schema.org", "@type": "CreativeWork", "name": s_title},
            body_html=src_body,
            observed_until=resolved_observed_until,
            breadcrumb_html='<nav class="breadcrumb"><a href="../index.html">&larr; 返回总览</a></nav>',
        )
        src_html = re.sub(r"\]\((https?://)", r" (\1", src_html)
        (sources_dir / f"{s_slug}.html").write_text(src_html, encoding="utf-8")

    person_pages: List[Dict[str, str]] = []
    for person, person_html in rendered_persons:
        p_path = persons_dir / f"{person['slug']}.html"
        p_path.write_text(person_html, encoding="utf-8")
        p_dir = persons_dir / str(person["slug"])
        p_dir.mkdir(parents=True, exist_ok=True)
        (p_dir / "index.html").write_text(_rebase_relative_links_deeper(person_html), encoding="utf-8")
        person_pages.append(
            {
                "person_uid": person["person_uid"],
                "person_name": person["person_name"],
                "slug": person["slug"],
                "path": str(p_path),
                "relative_url": f"persons/{person['slug']}.html",
            }
        )

    return {
        "status": "BUILT",
        "visibility": "public_safe",
        "output_dir": str(out_root),
        "site_title": resolved_site_title,
        "observed_until": resolved_observed_until,
        "index_path": str(index_path),
        "css_path": str(css_path),
        "sitemap_path": str(sitemap_path),
        "reused_person_uids": reused_person_uids,
        "reused_person_count": len(reused_person_uids),
        "llms_txt_path": str(llms_txt_path),
        "broken_links_count": broken_links_count,
        "broken_internal_links": broken_links_count,
        "person_pages": person_pages,
        "club_pages": [f"clubs/{c['org_slug']}/index.html" for c in validated_clubs],
        "page_count": 1 + len(rendered_clubs) + len(person_pages),
    }
