"""REQ-262 (v2.6.2) Full-Corpus Semantic Invariant Gate & Anti-Goodhart Counter-Metrics (`INV-01`..`INV-10`).

Scans 100% of:
- `published_projection_view.json`
- `public_site/` HTML DOM (`persons/*.html`, `clubs/*/index.html`)
- `shards/` via `KnowledgeDataset.from_sharded_dir` (or attested shard members during atomic candidate build)

Fail-Closed: any `INV-01..10` violation > 0 or any Anti-Goodhart counter-metric dropping
below its baseline raises `ValueError("SEMANTIC_INVARIANT_GATE_FAILED:...")`.
"""
from __future__ import annotations

import hashlib
import html as _html
import json
import re
from collections import defaultdict
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import unquote, urlsplit

from .club_registry import ClubRegistry
from .mcp_auth import AuthContext
from .mcp_tools import KnowledgeDataset, stat_visible_to_tier

INVARIANT_REPORT_SCHEMA = "cba-kb.semantic-invariant-report.v1"

PRODUCTION_COUNTER_BASELINES: Dict[str, int] = {
    "enabled_invariants": 18,
    "ppv_persons_count": 330,
    "html_persons_count": 400,
    "active_20_clubs_registered_total": 250,
    "total_club_hyperlinks": 7300,
    "coach_discrepancy_count": 1,
    "overseas_tenures_count": 22,
    "pages_with_lead_stats_summary": 300,
    "html_career_stats_persons": 300,
    "mcp_sharded_career_stats_persons": 300,
    "pre2025_bound_registration_rows": 1050,
    "bio_positions_count": 300,
    "bio_int_heights_count": 300,
}

_BARE_ENUM_RE = re.compile(
    r"\b(?:PRO_CLUB|COLLEGE_NCAA|COACHING_OVERSEAS|DRAFT_ENTRY|NATIONAL_TEAM|ASSISTANT_COACH|HEAD_COACH|ACTING_HEAD_COACH)\b"
)
_PREDECESSOR_LINK_TARGETS = (
    "东莞马可波罗",
    "东莞新世纪",
    "东莞烈豹",
    "八一双鹿",
    "八一富邦",
    "佛山龙狮",
    "北京金隅",
)


class _DOMInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_a = 0
        self.text_outside_a: List[str] = []
        self.all_text: List[str] = []
        self.links: List[Tuple[str, str]] = []
        self._cur_href: Optional[str] = None
        self._cur_a_text: List[str] = []
        self._header_stack: List[bool] = []
        self._masthead_depth = 0
        self._rawtext_depth = 0
        self._text_buf: List[str] = []
        self.text_segments: List[str] = []
        self.body_deck_leak = False

    def _flush_text(self) -> None:
        if self._text_buf:
            self.text_segments.append("".join(self._text_buf))
            self._text_buf.clear()

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        self._flush_text()
        tag_l = tag.lower()
        attr_map = {str(k).lower(): (v or "") for k, v in attrs}
        if tag_l in ("script", "style"):
            self._rawtext_depth += 1
        elif tag_l == "header":
            cls_tokens = attr_map.get("class", "").split()
            is_masthead = "masthead" in cls_tokens
            self._header_stack.append(is_masthead)
            if is_masthead:
                self._masthead_depth += 1
        elif tag_l == "p":
            cls_tokens = attr_map.get("class", "").split()
            if "deck" in cls_tokens and self._masthead_depth == 0:
                self.body_deck_leak = True
        if tag_l == "a":
            self.in_a += 1
            self._cur_href = attr_map.get("href", "")
            self._cur_a_text = []

    def handle_endtag(self, tag: str) -> None:
        self._flush_text()
        tag_l = tag.lower()
        if tag_l in ("script", "style") and self._rawtext_depth > 0:
            self._rawtext_depth -= 1
        elif tag_l == "header" and self._header_stack:
            if self._header_stack.pop():
                self._masthead_depth -= 1
        if tag_l == "a" and self.in_a > 0:
            self.in_a -= 1
            if self.in_a == 0 and self._cur_href is not None:
                self.links.append((self._cur_href, "".join(self._cur_a_text).strip()))
                self._cur_href = None
                self._cur_a_text = []

    def handle_data(self, data: str) -> None:
        if self._rawtext_depth == 0:
            self._text_buf.append(data)
        self.all_text.append(data)
        if self.in_a == 0:
            self.text_outside_a.append(data)
        else:
            self._cur_a_text.append(data)

    def close(self) -> None:
        super().close()
        self._flush_text()


def _season_years(val: Any) -> Optional[Tuple[int, int]]:
    m = re.fullmatch(r"(\d{4})[-–](\d{4})", str(val or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _canon_oid(registry: ClubRegistry, oid: str) -> str:
    if not oid:
        return ""
    r = registry.resolve_strict(oid)
    if r.status == "RESOLVED" and r.organization_id:
        return r.organization_id
    return oid


def _clubs_equivalent(
    registry: ClubRegistry,
    a: Any,
    b: Any,
    *,
    season: Optional[str] = "2026-2027",
    club_oid_by_name: Optional[Mapping[str, str]] = None,
) -> bool:
    sa = str(a or "").strip()
    sb = str(b or "").strip()
    if not sa and not sb:
        return True
    if not sa or not sb:
        return False
    if sa.casefold() == sb.casefold():
        return True

    def _resolve_oid(tok: str) -> str:
        r = registry.resolve_strict(tok, season=season)
        if r.status == "RESOLVED" and r.organization_id:
            canon = _canon_oid(registry, r.organization_id)
            if club_oid_by_name and canon.casefold() in club_oid_by_name:
                return club_oid_by_name[canon.casefold()]
            return canon
        from .club_registry import _norm as _cr_norm
        if _cr_norm(tok) in registry._strict_sponsors:
            return ""
        if club_oid_by_name:
            mapped = club_oid_by_name.get(tok.casefold(), "")
            if mapped:
                return mapped
        return ""

    oa = _resolve_oid(sa)
    ob = _resolve_oid(sb)
    return bool(oa and ob and oa == ob)


_HEX64_PROOF_RE = re.compile(r"^[0-9a-f]{64}\Z")


def _verified_reduction_reasons(
    metric_key: str,
    revocations: Sequence[Mapping[str, Any]],
    deletions: Sequence[Mapping[str, Any]],
    unmerge_rows: Sequence[Mapping[str, Any]],
    registration_transitions: Sequence[Mapping[str, Any]],
    *,
    current_person_uids: Optional[Set[str]] = None,
    current_org_ids: Optional[Set[str]] = None,
    current_stat_uids: Optional[Set[str]] = None,
    removed_person_uids: Optional[Set[str]] = None,
    prior_person_orgs: Optional[Mapping[str, Set[str]]] = None,
    removed_stat_uids: Optional[Set[str]] = None,
    prior_stat_orgs: Optional[Mapping[str, Set[str]]] = None,
    removed_bound_targets: Optional[Set[str]] = None,
    removed_overseas_ids: Optional[Set[str]] = None,
) -> List[Dict[str, str]]:
    """Compute entity-bound, deduplicated verified reduction credits for a metric."""
    reasons: List[Dict[str, str]] = []
    seen_targets: Set[str] = set()

    def _proof(row: Mapping[str, Any]) -> str:
        for pk in ("authority_proof_sha256", "raw_sha256", "evidence_sha256"):
            val = str(row.get(pk) or "").strip().lower()
            if _HEX64_PROOF_RE.fullmatch(val):
                return val
        return ""

    def _add(kind: str, op_id: str, domain: str, record_id: str, proof: str, *, target_key: str = "") -> None:
        dedup_key = target_key or record_id or op_id
        if not dedup_key or dedup_key in seen_targets:
            return
        seen_targets.add(dedup_key)
        reasons.append({
            "type": kind,
            "operation_id": op_id,
            "domain": domain,
            "record_id": record_id,
            "proof_sha256": proof,
        })

    domain_allow: Dict[str, Set[str]] = {
        "ppv_persons_count": {"person", "persons", "*"},
        "html_persons_count": {"person", "persons", "*"},
        "pre2025_bound_registration_rows": {"registration", "master_rows", "person", "*"},
        "html_career_stats_persons": {"season_stats", "career_stats", "person", "*"},
        "mcp_sharded_career_stats_persons": {"season_stats", "career_stats", "person", "*"},
        "pages_with_lead_stats_summary": {"season_stats", "career_stats", "person", "*"},
        "active_20_clubs_registered_total": {"registration", "person", "master_rows", "*"},
        "valid_person_org_season_triples": {"registration", "person", "master_rows", "*"},
        "total_club_hyperlinks": {"registration", "person", "master_rows", "*"},
        "veteran_tenure_span_years": {"registration", "person", "master_rows", "*"},
        "overseas_tenures_count": {"overseas_tenures", "person", "*"},
        "coach_discrepancy_count": {"coach_role_facets", "staff", "person", "*"},
        "coach_discrepancy_and_overseas_total": {"overseas_tenures", "person", "*"},
        "unique_evidence_urls_total": {"official_events", "story", "season_stats", "registration", "person", "*"},
    }
    allowed_domains = domain_allow.get(metric_key)
    if not allowed_domains:
        return reasons

    cur_persons = current_person_uids if current_person_uids is not None else set()
    actual_removed_persons = set(removed_person_uids) if removed_person_uids is not None else set()
    person_orgs = prior_person_orgs or {}
    actual_removed_stats = set(removed_stat_uids) if removed_stat_uids is not None else set()
    stat_orgs = prior_stat_orgs or {}
    actual_removed_bound = set(removed_bound_targets) if removed_bound_targets is not None else set()
    actual_removed_overseas = set(removed_overseas_ids) if removed_overseas_ids is not None else set()

    for kind_label, ops in (("revocation", revocations), ("deletion", deletions)):
        for op in ops:
            if not isinstance(op, Mapping):
                continue
            proof = _proof(op)
            op_id = str(op.get("operation_id") or "").strip()
            dom = str(op.get("domain") or "").strip().lower()
            rec_id = str(op.get("record_id") or "").strip()
            org_id = str(op.get("organization_id") or "").strip()
            if not (proof and op_id and rec_id and dom in allowed_domains):
                continue
            if current_org_ids is not None and current_org_ids and org_id and org_id not in current_org_ids:
                continue
            if metric_key in {"ppv_persons_count", "html_persons_count"}:
                if rec_id == "*":
                    for uid in sorted(actual_removed_persons):
                        if org_id and org_id in person_orgs.get(uid, set()):
                            _add(kind_label, op_id, dom, uid, proof, target_key=f"person:{uid}")
                elif rec_id.startswith("PERS-") and rec_id not in cur_persons and rec_id in actual_removed_persons:
                    _add(kind_label, op_id, dom, rec_id, proof, target_key=f"person:{rec_id}")
            elif metric_key in {
                "html_career_stats_persons",
                "mcp_sharded_career_stats_persons",
                "pages_with_lead_stats_summary",
            }:
                if rec_id == "*":
                    for uid in sorted(actual_removed_stats):
                        if org_id and org_id in stat_orgs.get(uid, set()):
                            _add(kind_label, op_id, dom, uid, proof, target_key=f"stat:{uid}")
                elif (current_stat_uids is None or rec_id not in current_stat_uids) and rec_id in actual_removed_stats:
                    _add(kind_label, op_id, dom, rec_id, proof, target_key=f"stat:{rec_id}")
            elif metric_key == "pre2025_bound_registration_rows":
                if rec_id != "*" and rec_id in actual_removed_bound:
                    _add(kind_label, op_id, dom, rec_id, proof, target_key=f"bound:{rec_id}")
            elif metric_key in {"overseas_tenures_count", "coach_discrepancy_and_overseas_total"}:
                if rec_id != "*" and rec_id in actual_removed_overseas:
                    _add(kind_label, op_id, dom, rec_id, proof, target_key=f"overseas:{rec_id}")
            else:
                if rec_id != "*" and rec_id in actual_removed_persons:
                    _add(kind_label, op_id, dom, rec_id, proof, target_key=f"{dom}:{rec_id}")

    if metric_key == "pre2025_bound_registration_rows":
        for row in unmerge_rows:
            if not isinstance(row, Mapping):
                continue
            proof = _proof(row)
            op_id = str(row.get("operation_id") or "").strip()
            did = str(row.get("decision_id") or "").strip()
            st_u = str(row.get("status") or "").strip().upper()
            explicit_rk = str(row.get("record_key") or "").strip()
            if st_u in ("REVOKED", "UNMERGED") and (did or op_id) and explicit_rk in actual_removed_bound:
                _add(
                    "identity_unmerge",
                    op_id or did,
                    "identity_unmerge",
                    explicit_rk,
                    proof or "revoked_decision",
                    target_key=f"bound:{explicit_rk}",
                )
                continue
            if not (proof and op_id):
                continue
            if explicit_rk:
                if explicit_rk in actual_removed_bound:
                    _add("identity_unmerge", op_id, "identity_unmerge", explicit_rk, proof, target_key=f"bound:{explicit_rk}")
            else:
                fallback_rk = str(row.get("record_id") or row.get("link_id") or "").strip()
                if fallback_rk and fallback_rk in actual_removed_bound:
                    _add("identity_unmerge", op_id, "identity_unmerge", fallback_rk, proof, target_key=f"bound:{fallback_rk}")

    if metric_key in {
        "active_20_clubs_registered_total",
        "valid_person_org_season_triples",
        "total_club_hyperlinks",
        "veteran_tenure_span_years",
    }:
        for tr in registration_transitions:
            if not isinstance(tr, Mapping):
                continue
            reason = str(tr.get("reason") or "").strip().upper()
            rec_id = str(tr.get("record_id") or "").strip()
            if rec_id and reason in {
                "AUTHORITATIVE_ABSENCE",
                "REGISTRATION_CANCELLED",
                "SOURCE_DELETED",
                "REGISTRATION_RESTRICTED_OR_DELETED",
                "TEMPORAL_SUPERSEDED",
            }:
                _add("authoritative_transition", rec_id, "registration", rec_id, reason, target_key=f"reg:{rec_id}")

    return reasons


def run_semantic_invariants(
    output_dir: Path | str,
    *,
    counter_baselines: Optional[Mapping[str, int]] = None,
    fail_closed: bool = True,
    attestation_key: Optional[bytes] = None,
    revocations: Sequence[Mapping[str, Any]] = (),
    deletions: Sequence[Mapping[str, Any]] = (),
    unmerge_rows: Sequence[Mapping[str, Any]] = (),
    registration_transitions: Sequence[Mapping[str, Any]] = (),
    prior_dir: Optional[Path | str] = None,
    prior_person_uids: Optional[Set[str]] = None,
    prior_person_orgs: Optional[Mapping[str, Set[str]]] = None,
    prior_stat_orgs: Optional[Mapping[str, Set[str]]] = None,
    blocked_unmerge_targets: Optional[Set[str]] = None,
    allow_invariant_memo: bool = True,
    _out_loaded_shards: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run INV-01..INV-10 full-corpus checks and Anti-Goodhart counter-metric locks."""
    root = Path(output_dir)
    ppv_path = root / "published_projection_view.json"
    site_dir = root / "public_site"
    shards_dir = root / "shards"

    if not ppv_path.is_file():
        raise ValueError(f"SEMANTIC_INVARIANT_MISSING_PPV:{ppv_path}")
    if not site_dir.is_dir():
        raise ValueError(f"SEMANTIC_INVARIANT_MISSING_SITE:{site_dir}")

    ppv = json.loads(ppv_path.read_text(encoding="utf-8"))
    _shared_tar_cache: Dict[Path, Dict[str, bytes]] = {}
    if attestation_key is not None:
        from .club_sharding import _is_attested, _load_manifest_members, _local_manifest, _parse_manifest

        blob = _local_manifest(shards_dir)
        manifest = _parse_manifest(blob)
        if not _is_attested(manifest, attestation_key):
            raise ValueError("INVALID_ENGINE_SHARD_ATTESTATION")
        files = _load_manifest_members(
            shards_dir,
            manifest,
            None,
            attestation_key=attestation_key,
            archive_cache=_shared_tar_cache,
        )
        if _local_manifest(shards_dir) != blob:
            raise ValueError("SHARD_MANIFEST_CHANGED_DURING_LOAD")
        ds = KnowledgeDataset._from_file_map(files, audited_shards=True, from_engine_shard=True)
        if _out_loaded_shards is not None:
            _out_loaded_shards["files"] = files
            _out_loaded_shards["dataset"] = ds
    else:
        try:
            ds = KnowledgeDataset.from_sharded_dir(
                shards_dir,
                load_internal_overlay=False,
                _archive_cache=_shared_tar_cache,
            )
        except TypeError:
            ds = KnowledgeDataset.from_sharded_dir(shards_dir, load_internal_overlay=False)

    auth = AuthContext("public", "semantic-invariant-gate", "gate:public", True)
    registry = ClubRegistry(organizations=ds.organizations)

    invariants: Dict[str, Dict[str, Any]] = {
        f"INV-{i:02d}": {"violations": 0, "samples": []}
        for i in range(1, 19)
    }

    def _add_violation(inv_id: str, detail: str) -> None:
        bucket = invariants[inv_id]
        bucket["violations"] += 1
        if len(bucket["samples"]) < 10:
            bucket["samples"].append(detail)

    # Counter-metrics
    valid_triples: Set[Tuple[str, str, str]] = set()
    veteran_tenure_span_years = 0
    total_club_hyperlinks = 0
    pages_with_lead_stats_summary = 0
    html_career_stats_persons = 0
    html_pers_career_stats_persons = 0
    mcp_sharded_career_stats_persons = 0
    unique_evidence_urls: Set[str] = set()

    # 1. Scan HTML DOM first so per-person HTML state is available for INV-07 3-way parity
    from . import __version__ as _inv_pkg_ver
    from .refresh_stages.incremental_card_html_reuse import compute_stamp_invariant_html_sha256
    from .refresh_stages.incremental_invariant_memo import (
        compute_historical_season_digests,
        extract_reusable_historical_seasons,
        load_prior_invariant_memo,
        lookup_reusable_html_entry,
        save_invariant_memo,
        sha256_bytes,
    )

    _prior_inv_memo = load_prior_invariant_memo(
        prior_dir, current_engine_version=_inv_pkg_ver, allow_memo=allow_invariant_memo
    )
    _memo_html_entries: Dict[str, Dict[str, Any]] = {}
    _memo_reused_html_pages = 0

    person_htmls = sorted((site_dir / "persons").glob("*.html")) if (site_dir / "persons").is_dir() else []
    club_htmls = sorted((site_dir / "clubs").glob("*/index.html")) if (site_dir / "clubs").is_dir() else []
    html_by_uid: Dict[str, Dict[str, Any]] = {}
    _escaped_html_tag_re = re.compile(r"<\s*/?(?:p|div|span)\b[^>]*>", flags=re.I)

    for html_path in [*person_htmls, *club_htmls]:
        _rel_html_key = str(html_path.relative_to(site_dir))
        _raw_html_bytes = html_path.read_bytes()
        is_person_page = html_path.parent.name == "persons"
        _cached_html = lookup_reusable_html_entry(_prior_inv_memo, _rel_html_key, _raw_html_bytes)
        if _cached_html is not None:
            _memo_reused_html_pages += 1
            total_club_hyperlinks += int(_cached_html.get("club_hyperlinks") or 0)
            unique_evidence_urls.update(_cached_html.get("evidence_urls") or ())
            if is_person_page:
                if _cached_html.get("has_lead_stats"):
                    pages_with_lead_stats_summary += 1
                if _cached_html.get("has_stats_table"):
                    html_career_stats_persons += 1
                html_by_uid[html_path.stem.casefold()] = {
                    "current_club": _cached_html.get("current_club"),
                    "regular_seasons": set(_cached_html.get("regular_seasons") or ()),
                    "has_stats_table": bool(_cached_html.get("has_stats_table")),
                }
            _memo_html_entries[_rel_html_key] = _cached_html
            continue
        _v_before = sum(b["violations"] for b in invariants.values())
        _links_before = total_club_hyperlinks
        _page_ev_urls: Set[str] = set()
        raw_html = _raw_html_bytes.decode("utf-8")
        inspector = _DOMInspector()
        inspector.feed(raw_html)
        inspector.close()
        _has_escaped_tag = any(_escaped_html_tag_re.search(_seg) for _seg in inspector.text_segments)
        _body_deck_leak = bool(inspector.body_deck_leak)
        _rel_hrefs: List[str] = []
        for _raw_href in re.findall(r'href="([^"]+)"', raw_html):
            _href_u = _html.unescape(_raw_href).strip()
            if not _href_u or _href_u.startswith("#"):
                continue
            _parsed = urlsplit(_href_u)
            if _parsed.scheme.lower() in {"http", "https", "mailto", "javascript", "data"}:
                continue
            _rel_p = unquote(_parsed.path)
            if _rel_p:
                _rel_hrefs.append(_rel_p)
        outside_text = "\n".join(inspector.text_outside_a)
        all_text = "\n".join(inspector.all_text)
        is_person_page = html_path.parent.name == "persons"

        for href, _ in inspector.links:
            if "clubs/" in href and href.endswith("index.html"):
                total_club_hyperlinks += 1

        # INV-04: unlinked predecessor names on person pages
        if is_person_page:
            for pred in _PREDECESSOR_LINK_TARGETS:
                if pred in outside_text:
                    _add_violation("INV-04", f"{html_path.name}:unlinked:{pred}")

        # INV-05: English coach long sentences or bare UPPER_SNAKE_CASE enums in public prose
        if "League registration lists role as" in all_text:
            _add_violation("INV-05", f"{html_path.name}:english_coach_explanation")
        for m_enum in _BARE_ENUM_RE.finditer(all_text):
            _add_violation("INV-05", f"{html_path.name}:bare_enum:{m_enum.group(0)}")

        # INV-09: duplicate footnotes & dangling #fn-k inline refs
        fn_sec = re.search(r'<section[^>]*class="[^"]*footnotes[^"]*"[^>]*>(.*?)</section>', raw_html, re.S)
        defined_fn_ids: Set[str] = set()
        if fn_sec:
            defined_fn_ids = set(re.findall(r'id="fn-(\d+)"', fn_sec.group(1)))
            fn_links = re.findall(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', fn_sec.group(1), re.S)
            seen_fn: Set[Tuple[str, str]] = set()
            for href, lbl in fn_links:
                if href.startswith("#fnref-"):
                    continue
                clean_lbl = re.sub(r"<[^>]+>", "", lbl).strip()
                if href.startswith("http"):
                    unique_evidence_urls.add(href)
                    _page_ev_urls.add(href)
                if (href, clean_lbl) in seen_fn:
                    _add_violation("INV-09", f"{html_path.name}:dup_footnote:{href}")
                seen_fn.add((href, clean_lbl))
        referenced_fn_ids = set(re.findall(r'href="#fn-(\d+)"', raw_html))
        for ref_id in sorted(referenced_fn_ids - defined_fn_ids):
            _add_violation("INV-09", f"{html_path.name}:dangling_fn_ref:#fn-{ref_id}")

        if is_person_page:
            if "CBA常规赛累计出战" in raw_html:
                pages_with_lead_stats_summary += 1
            m_lead = re.search(r"CBA常规赛累计出战\d+场（(\d+)个赛季）", raw_html)
            reg_sec = re.search(r"<h3>常规赛</h3>\s*<table[^>]*>(.*?)</table>", raw_html, re.S)
            reg_seasons_in_html: Set[str] = set()
            if reg_sec:
                tbl_html = reg_sec.group(1)
                gp_col_idx: Optional[int] = None
                m_thead = re.search(r"<thead>(.*?)</thead>", tbl_html, re.S)
                if m_thead:
                    ths = [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th[^>]*>(.*?)</th>", m_thead.group(1), re.S)]
                    for idx_h, h_txt in enumerate(ths):
                        if h_txt in ("场次", "出场", "GP", "出场数", "G"):
                            gp_col_idx = idx_h
                            break
                tr_list = re.findall(r"<tr[^>]*>(.*?)</tr>", tbl_html, re.S)
                if tr_list:
                    for tr_html in tr_list:
                        if "<th" in tr_html:
                            continue
                        tds = [re.sub(r"<[^>]+>", "", d).strip() for d in re.findall(r"<td[^>]*>(.*?)</td>", tr_html, re.S)]
                        if not tds:
                            continue
                        if gp_col_idx is not None and gp_col_idx < len(tds):
                            gp_val = tds[gp_col_idx].replace(",", "").strip()
                            if gp_val in ("0", "0.0", "0.00"):
                                continue
                        for y1, y2 in re.findall(r"(20\d{2})[-–](\d{4})", " ".join(tds)):
                            if int(y2) == int(y1) + 1:
                                reg_seasons_in_html.add(f"{y1}-{y2}")
                else:
                    reg_seasons_in_html = {
                        f"{y1}-{y2}"
                        for y1, y2 in re.findall(r"(20\d{2})[-–](\d{4})", tbl_html)
                        if int(y2) == int(y1) + 1
                    }
            if m_lead and reg_seasons_in_html:
                lead_n = int(m_lead.group(1))
                if lead_n != len(reg_seasons_in_html):
                    _add_violation("INV-06", f"{html_path.name}:lead={lead_n}:table={len(reg_seasons_in_html)}")

            m_stats_tbl = re.search(r"<h3>(?:常规赛|季后赛|未标注阶段)</h3>\s*<table[^>]*>(.*?)</table>", raw_html, re.S)
            has_stats_table = bool(m_stats_tbl and re.search(r"20\d{2}[-–]\d{4}", m_stats_tbl.group(1)))
            if has_stats_table:
                html_career_stats_persons += 1

            # Extract infobox current_club (支持 现效力球队：<td>...</td> 与 无 <a> 或含 <a>)
            html_cur_club: Optional[str] = None
            m_cur = re.search(r"<tr><th>现效力球队</th><td>(.*?)</td></tr>", raw_html, re.S)
            if m_cur:
                html_cur_club = _html.unescape(re.sub(r"<[^>]+>", "", m_cur.group(1))).strip() or None
            else:
                # Also detect plain-text falsification such as 现效力球队：合成错误队
                m_plain = re.search(r"现效力球队[：:]\s*([^\s<]+)", all_text)
                if m_plain:
                    html_cur_club = m_plain.group(1).strip()

            html_by_uid[html_path.stem.casefold()] = {
                "current_club": html_cur_club,
                "regular_seasons": reg_seasons_in_html,
                "has_stats_table": has_stats_table,
            }
        _v_after = sum(b["violations"] for b in invariants.values())
        _p_entry: Dict[str, Any] = {
            "sha256": sha256_bytes(_raw_html_bytes),
            "stamp_invariant_sha256": compute_stamp_invariant_html_sha256(_raw_html_bytes),
            "violations": _v_after - _v_before,
            "club_hyperlinks": total_club_hyperlinks - _links_before,
            "evidence_urls": sorted(_page_ev_urls),
            "has_gamelog_drawer": "gamelog-drawer" in raw_html,
            "has_combine_kw": bool(re.search(r"\b(?:wingspan_cm|body_fat_pct|standing_reach_cm)\b", raw_html, re.IGNORECASE)),
            "has_grass_uid": bool(re.search(r"(?<![A-Za-z0-9_-])PERS-GRASS-[A-Za-z0-9_-]+(?![A-Za-z0-9_-])", raw_html, re.IGNORECASE)),
            "escaped_html_tag_literal": _has_escaped_tag,
            "body_deck_leak": _body_deck_leak,
            "rel_hrefs": sorted(set(_rel_hrefs)),
        }
        if is_person_page:
            _m_id_p = re.search(r'"identifier"\s*:\s*"(PERS-[^"]+)"', raw_html)
            _m_deck_p = re.search(r'<p class="deck">(.*?)</p>', raw_html, flags=re.S) or re.search(
                r'<article[^>]*class="[^"]*card-body[^"]*"[^>]*>.*?<p>(.*?)</p>', raw_html, flags=re.S
            )
            _lead_plain_p = _html.unescape(re.sub(r"<[^>]+>", "", _m_deck_p.group(1))).strip() if _m_deck_p else ""
            _m_reg_tbl_p = re.search(
                r'CBA 历年注册与合同记录.*?</h2[^>]*>\s*<table[^>]*>.*?<tbody>(.*?)</tbody>', raw_html, flags=re.S
            )
            _p_entry.update({
                "has_lead_stats": "CBA常规赛累计出战" in raw_html,
                "has_stats_table": bool(has_stats_table),
                "current_club": html_cur_club,
                "regular_seasons": sorted(reg_seasons_in_html),
                "jsonld_identifier": _m_id_p.group(1).strip() if _m_id_p else None,
                "present_tense_lead_unregistered": bool(
                    _lead_plain_p and "效力于" in _lead_plain_p and not re.search(r"曾[^。；]*效力于", _lead_plain_p)
                ),
                "html_reg_rows": len(re.findall(r"<tr\b", _m_reg_tbl_p.group(1))) if _m_reg_tbl_p else 0,
            })
        _memo_html_entries[_rel_html_key] = _p_entry

    # 2. Active 2026-2027 roster from PPV club_cards_by_org
    active_by_uid_from_clubs: Dict[str, List[str]] = defaultdict(list)
    club_cards_by_org = ppv.get("club_cards_by_org") or {}
    club_name_by_oid: Dict[str, str] = {}
    for c in ppv.get("clubs") or ():
        if isinstance(c, Mapping) and c.get("organization_id"):
            club_name_by_oid[str(c["organization_id"])] = str(c.get("display_club_name") or "")
    for oid, cc in club_cards_by_org.items():
        if isinstance(cc, Mapping):
            cname = str(cc.get("club") or club_name_by_oid.get(oid) or "").strip()
            for uid in cc.get("active_person_uids") or ():
                if uid and cname:
                    uid_s = str(uid)
                    if cname not in active_by_uid_from_clubs[uid_s]:
                        active_by_uid_from_clubs[uid_s].append(cname)

    ppv_persons_list = [p for p in (ppv.get("persons") or ()) if isinstance(p, Mapping) and p.get("person_uid")]
    ppv_by_uid: Dict[str, Mapping[str, Any]] = {str(p["person_uid"]): p for p in ppv_persons_list}

    _builtin_reg = ClubRegistry.builtin()
    club_oid_by_name: Dict[str, str] = {}
    for org in ds.organizations:
        if not isinstance(org, Mapping):
            continue
        raw_oid = str(org.get("organization_id") or "").strip()
        if not raw_oid:
            continue
        tokens = [
            str(tok or "").strip()
            for tok in (raw_oid, org.get("canonical_name"), org.get("short_name"), *(org.get("aliases") or ()))
            if str(tok or "").strip()
        ]
        c_oid = _canon_oid(_builtin_reg, raw_oid)
        if c_oid == raw_oid:
            for s_tok in tokens:
                r_tok = _builtin_reg.resolve_strict(s_tok, season="2026-2027")
                if r_tok.status == "RESOLVED" and r_tok.organization_id:
                    c_oid = _canon_oid(_builtin_reg, r_tok.organization_id)
                    break
        for s_tok in tokens:
            club_oid_by_name.setdefault(s_tok.casefold(), c_oid)
    for club in ppv.get("clubs") or ():
        if not isinstance(club, Mapping):
            continue
        raw_oid = str(club.get("organization_id") or "").strip()
        if not raw_oid:
            continue
        tokens = [
            str(tok or "").strip()
            for tok in (raw_oid, club.get("display_club_name"), club.get("club_name"), club.get("short_name"))
            if str(tok or "").strip()
        ]
        c_oid = club_oid_by_name.get(raw_oid.casefold()) or _canon_oid(registry, raw_oid)
        if c_oid == raw_oid:
            for s_tok in tokens:
                if s_tok.casefold() in club_oid_by_name:
                    c_oid = club_oid_by_name[s_tok.casefold()]
                    break
        for s_tok in tokens:
            club_oid_by_name.setdefault(s_tok.casefold(), c_oid)

    known_uids: Set[str] = {str(p.get("person_uid") or "").strip().casefold() for p in ds.persons if p.get("person_uid")}
    known_uids.update(str(p.get("person_uid") or "").strip().casefold() for p in ppv_persons_list if p.get("person_uid"))
    for pc in ppv.get("person_cards") or ():
        if isinstance(pc, Mapping):
            for k_slug in ("slug", "person_uid"):
                if pc.get(k_slug):
                    known_uids.add(str(pc[k_slug]).strip().casefold())
    prev_published_uids: Set[str] = set()
    content_index_path = root / "refresh_content_index.json"
    if content_index_path.is_file():
        try:
            ci_doc = json.loads(content_index_path.read_text(encoding="utf-8"))
            if isinstance(ci_doc, Mapping):
                if isinstance(ci_doc.get("persons"), Mapping):
                    for _k in ci_doc["persons"]:
                        if _k:
                            prev_published_uids.add(str(_k).strip().casefold())
                for _entry in ci_doc.values():
                    if not isinstance(_entry, Mapping):
                        continue
                    _epath = str(_entry.get("path") or "").replace("\\", "/").strip()
                    if _epath.startswith("persons/") and _epath.endswith(".html"):
                        _stem = Path(_epath).stem.strip().casefold()
                        if _stem:
                            prev_published_uids.add(_stem)
                    if str(_entry.get("domain") or "").strip().lower() == "person" and _entry.get("record_id"):
                        prev_published_uids.add(str(_entry["record_id"]).strip().casefold())
        except (ValueError, UnicodeDecodeError):
            pass

    for stem_cf in sorted(html_by_uid):
        if stem_cf not in known_uids and not stem_cf.startswith("pers-") and not re.fullmatch(r"person-\d+", stem_cf):
            _add_violation("INV-10", f"unknown_placeholder_html:{stem_cf}.html")

    valid_person_htmls_count = sum(1 for s in html_by_uid if s in known_uids)

    expected_html_persons = 0
    for p in ds.persons:
        p_uid_cf = str(p.get("person_uid") or "").strip().casefold()
        tenures_p = [t for t in (p.get("role_tenures") or ()) if isinstance(t, Mapping)]
        is_retired_only = (
            not str(p.get("current_club") or "").strip()
            and bool(tenures_p)
            and p_uid_cf not in prev_published_uids
            and all(
                str(t.get("season_end") or t.get("season") or "") < "2025-2026"
                and str(t.get("season_end") or t.get("season") or "")
                for t in tenures_p
            )
        )
        if not is_retired_only and not p_uid_cf.startswith("pers-grass-"):
            expected_html_persons += 1

    # INV-10: structural completeness & non-empty integrity
    if len(invariants) < 10:
        _add_violation("INV-10", f"missing_invariants:{len(invariants)}")
    if len(ppv_persons_list) < len(ds.persons):
        _add_violation("INV-10", f"ppv_persons_truncated:{len(ppv_persons_list)}<{len(ds.persons)}")
    if valid_person_htmls_count < expected_html_persons:
        _add_violation("INV-10", f"html_persons_truncated:{valid_person_htmls_count}<{expected_html_persons}")

    # Pre-index dossier cache, public season_stats UIDs, and 2026-2027 active roster clubs in O(M)
    _dossier_cache_pub: Dict[str, Dict[str, Any]] = {}

    def _get_pub_dossier(target_uid: str) -> Dict[str, Any]:
        cached_d = _dossier_cache_pub.get(target_uid)
        if cached_d is None:
            cached_d = ds.tool_get_person_dossier({"person_uid": target_uid}, auth)
            _dossier_cache_pub[target_uid] = cached_d
        return cached_d

    _public_stat_uids_all: Set[str] = {
        str(s.get("person_uid") or "").strip()
        for s in (getattr(ds, "season_stats", ()) or ())
        if isinstance(s, Mapping) and str(s.get("person_uid") or "").strip() and stat_visible_to_tier(s, "public")
    }
    _active_roster_clubs_2627: Dict[str, List[str]] = defaultdict(list)
    for _rl in ds.roster_ledger or ():
        if not isinstance(_rl, Mapping):
            continue
        _rl_uid = str(_rl.get("person_uid") or "").strip()
        if not _rl_uid or str(_rl.get("season") or "").strip() != "2026-2027":
            continue
        if str(_rl.get("status") or "").strip().upper() not in {"ACTIVE", "RETAINED", "JOINED", "REGISTERED"}:
            continue
        _r_club = str(_rl.get("organization_name") or _rl.get("club") or _rl.get("organization_id") or "").strip()
        if _r_club and _r_club not in _active_roster_clubs_2627[_rl_uid]:
            _active_roster_clubs_2627[_rl_uid].append(_r_club)

    # 3. Check every person in KnowledgeDataset (shards) against PPV and HTML
    for p in ds.persons:
        uid = str(p.get("person_uid") or "").strip()
        if not uid:
            continue

        # INV-01: overlapping or adjacent uncoalesced tenures (after normalizing legacy org IDs)
        by_org_role: Dict[Tuple[str, str], List[Tuple[int, int]]] = defaultdict(list)
        for t in p.get("role_tenures") or ():
            if not isinstance(t, Mapping):
                continue
            raw_oid = str(t.get("organization_id") or "").strip()
            res_oid = registry.resolve_strict(raw_oid) if raw_oid else None
            oid = (
                res_oid.organization_id
                if (res_oid is not None and res_oid.status == "RESOLVED" and res_oid.organization_id)
                else raw_oid
            )
            role = str(t.get("role") or "PLAYER").strip().upper()
            p1 = _season_years(t.get("season_start") or t.get("season"))
            p2 = _season_years(t.get("season_end") or t.get("season") or t.get("season_start"))
            if oid and p1 is not None and p2 is not None and not t.get("valid_from") and not t.get("valid_to"):
                s_yr, e_yr = p1[0], max(p1[1], p2[1])
                for yr in range(s_yr, e_yr):
                    valid_triples.add((uid, oid, f"{yr}-{yr+1}"))
                veteran_tenure_span_years += max(1, e_yr - s_yr)
                by_org_role[(oid, role)].append((s_yr, e_yr))
                # INV-02: pre-2015 Shenzhen relocation check
                t_name = str(t.get("organization_name") or "")
                if oid == "ORG-CBA-SHENZHEN" and e_yr <= 2015 and "深圳新世纪" in t_name and "东莞" not in t_name:
                    _add_violation("INV-02", f"{uid}:pre2015_shenzhen_name:{t_name}")
        for (oid, role), spans in by_org_role.items():
            if len(spans) <= 1:
                continue
            spans.sort()
            for i in range(1, len(spans)):
                if spans[i][0] <= spans[i - 1][1]:
                    _add_violation("INV-01", f"{uid}:{oid}:{role}:{spans[i-1]}~{spans[i]}")

        # INV-07: strict 3-way per-person HTML <-> MCP <-> PPV parity
        dossier = _get_pub_dossier(uid)
        summary = dossier.get("summary") or {}
        bio = dossier.get("bio") or {}
        mcp_club = summary.get("current_club")
        from .person_registry import CHRONICLER_ROLES as _INV_CHRONICLER_ROLES
        _p_roles_inv = {
            str(r).strip().upper()
            for r in (
                p.get("primary_role"),
                p.get("entity_role"),
                *(p.get("roles") or ()),
                summary.get("primary_role"),
                bio.get("current_role") if isinstance(bio, Mapping) else None,
            )
            if r
        }
        _is_chr_inv = bool(_p_roles_inv & _INV_CHRONICLER_ROLES)

        if isinstance(summary, Mapping) and isinstance(bio, Mapping) and bio:
            if not _clubs_equivalent(registry, mcp_club, bio.get("current_club"), club_oid_by_name=club_oid_by_name):
                _add_violation("INV-07", f"{uid}:summary_vs_bio_current_club")
        ppv_p = ppv_by_uid.get(uid)
        if ppv_p is None:
            _add_violation("INV-07", f"{uid}:missing_in_ppv")
        elif not _clubs_equivalent(registry, mcp_club, ppv_p.get("current_club"), club_oid_by_name=club_oid_by_name):
            _add_violation("INV-07", f"{uid}:mcp_vs_ppv_current_club")

        html_info = html_by_uid.get(uid.casefold())
        if html_info is None:
            tenures_p = [t for t in (p.get("role_tenures") or ()) if isinstance(t, Mapping)]
            is_retired_only = (
                mcp_club is None
                and uid.casefold() not in prev_published_uids
                and bool(tenures_p)
                and all(str(t.get("season_end") or "") < "2025-2026" and str(t.get("season_end") or "") for t in tenures_p)
            )
            if not is_retired_only and not uid.upper().startswith("PERS-GRASS-"):
                _add_violation("INV-07", f"{uid}:missing_in_html")
        elif _is_chr_inv:
            if html_info.get("current_club") is not None:
                _add_violation("INV-07", f"{uid}:chronicler_rendered_current_club")
        else:
            if not _clubs_equivalent(registry, mcp_club, html_info.get("current_club"), club_oid_by_name=club_oid_by_name):
                _add_violation("INV-07", f"{uid}:mcp_vs_html_current_club")

        has_public_stat_for_uid = uid in _public_stat_uids_all
        if html_info is not None and html_info.get("has_stats_table") and has_public_stat_for_uid:
            html_pers_career_stats_persons += 1
        cs_seasons = (dossier.get("career_stats") or {}).get("seasons") or []
        if cs_seasons:
            if html_info is not None:
                mcp_sharded_career_stats_persons += 1
                if not html_info.get("has_stats_table"):
                    _add_violation("INV-07", f"{uid}:html_missing_career_stats_table")
        elif has_public_stat_for_uid:
            _add_violation("INV-07", f"{uid}:sharded_dossier_dropped_existing_season_stats")

        # INV-03: strict bidirectional active symmetry (including missing/None on either side & cross-club conflicts)
        if not _is_chr_inv:
            in_clubs = active_by_uid_from_clubs.get(uid) or []
            if bool(mcp_club) != bool(in_clubs):
                _add_violation("INV-03", f"{uid}:asymmetric_active:claimed={mcp_club!r}:club_roster={in_clubs!r}")
            elif mcp_club and in_clubs:
                allowed_clubs = [mcp_club]
                for _r_club in _active_roster_clubs_2627.get(uid, ()):
                    if _r_club not in allowed_clubs:
                        allowed_clubs.append(_r_club)
                if not any(_clubs_equivalent(registry, mcp_club, c, club_oid_by_name=club_oid_by_name) for c in in_clubs) or not all(
                    any(_clubs_equivalent(registry, c, ac, club_oid_by_name=club_oid_by_name) for ac in allowed_clubs)
                    for c in in_clubs
                ):
                    _add_violation("INV-03", f"{uid}:claimed={mcp_club}:club_roster={in_clubs}")

        # INV-09: bio.evidence_refs dedup
        if isinstance(bio, Mapping) and isinstance(bio.get("evidence_refs"), list):
            seen_b: Set[Any] = set()
            for ref in bio["evidence_refs"]:
                if isinstance(ref, Mapping):
                    bk = (
                        str(ref.get("source_url") or ""),
                        str(ref.get("source_kind") or ""),
                        tuple(sorted(str(x) for x in (ref.get("fields") or ()))),
                    )
                    if bk in seen_b:
                        _add_violation("INV-09", f"{uid}:dup_bio_ref:{bk[0]}")
                    seen_b.add(bk)

    # INV-08: overseas tenures check
    for ot in ds.overseas_tenures:
        if not isinstance(ot, Mapping):
            continue
        org_n = str(ot.get("organization_name") or "").lower()
        tt = str(ot.get("tenure_type") or "").upper()
        if ("national team" in org_n or "国家队" in org_n) and tt == "PRO_CLUB":
            _add_violation("INV-08", f"{ot.get('person_uid')}:national_team_as_PRO_CLUB")

    # Also check active_by_uid_from_clubs has no unknown UIDs not in ds.persons
    seen_ds_uids = {str(p.get("person_uid") or "").strip() for p in ds.persons if p.get("person_uid")}
    if seen_ds_uids:
        for _act_uid in sorted(active_by_uid_from_clubs):
            if _act_uid not in seen_ds_uids:
                _add_violation("INV-03", f"{_act_uid}:unknown_uid_in_club_roster")

    if mcp_sharded_career_stats_persons != html_pers_career_stats_persons:
        _add_violation(
            "INV-07",
            f"mcp_sharded_career_stats_persons({mcp_sharded_career_stats_persons})!=html({html_pers_career_stats_persons})",
        )

    # INV-11 & INV-12: Unregistered lead historical-tense guard + 10-year registration count identity lock
    _inv12_raw_rows_by_uid: Dict[str, Tuple[List[Mapping[str, Any]], List[Mapping[str, Any]], List[Mapping[str, Any]]]] = {}
    for _r in ds.master_rows or ():
        if isinstance(_r, Mapping):
            _ru = str(_r.get("person_uid") or _r.get("player_uid") or "").strip()
            if _ru:
                _inv12_raw_rows_by_uid.setdefault(_ru, ([], [], []))[0].append(_r)
    for _r in ds.foreign_rows or ():
        if isinstance(_r, Mapping):
            _ru = str(_r.get("person_uid") or _r.get("player_uid") or "").strip()
            if _ru:
                _inv12_raw_rows_by_uid.setdefault(_ru, ([], [], []))[1].append(_r)
    for _r in ds.roster_ledger or ():
        if isinstance(_r, Mapping):
            _ru = str(_r.get("person_uid") or _r.get("player_uid") or "").strip()
            if _ru:
                _inv12_raw_rows_by_uid.setdefault(_ru, ([], [], []))[2].append(_r)

    html_meta_by_uid: Dict[str, Dict[str, Any]] = {}
    for _ph in person_htmls:
        _rel_ph = str(_ph.relative_to(site_dir))
        _memo_p = _memo_html_entries.get(_rel_ph)
        if _memo_p is not None and "html_reg_rows" in _memo_p and "jsonld_identifier" in _memo_p:
            _j_id = _memo_p.get("jsonld_identifier")
            if _j_id:
                html_meta_by_uid[str(_j_id).casefold()] = _memo_p
            elif _ph.name.startswith("pers-"):
                _add_violation("INV-12", f"{_ph.name}:missing_jsonld_identifier")
            continue
        _ptxt = _ph.read_text(encoding="utf-8")
        _m_id = re.search(r'"identifier"\s*:\s*"(PERS-[^"]+)"', _ptxt)
        if _m_id:
            _m_deck = re.search(r'<p class="deck">(.*?)</p>', _ptxt, flags=re.S) or re.search(
                r'<article[^>]*class="[^"]*card-body[^"]*"[^>]*>.*?<p>(.*?)</p>', _ptxt, flags=re.S
            )
            _lead_plain = _html.unescape(re.sub(r"<[^>]+>", "", _m_deck.group(1))).strip() if _m_deck else ""
            _m_reg_tbl = re.search(
                r'CBA 历年注册与合同记录.*?</h2[^>]*>\s*<table[^>]*>.*?<tbody>(.*?)</tbody>',
                _ptxt,
                flags=re.S,
            )
            html_meta_by_uid[_m_id.group(1).casefold()] = {
                "present_tense_lead_unregistered": bool(
                    _lead_plain and "效力于" in _lead_plain and not re.search(r"曾[^。；]*效力于", _lead_plain)
                ),
                "html_reg_rows": len(re.findall(r"<tr\b", _m_reg_tbl.group(1))) if _m_reg_tbl else 0,
            }
        elif _ph.name.startswith("pers-"):
            _add_violation("INV-12", f"{_ph.name}:missing_jsonld_identifier")

    def _count_raw_bound_events(target_uid: str) -> int:
        seen_events: Set[Tuple[str, ...]] = set()
        seen_base: Set[Tuple[str, str]] = set()

        def _row_event_key(r: Mapping[str, Any], ss: str, oid: str, is_foreign: bool) -> Tuple[str, ...]:
            cat = str(r.get("contract_category") or r.get("display_contract_category") or "").strip()
            term = str(r.get("contract_expires_on") or r.get("contract_term_raw") or r.get("contract_term_official") or "").strip()
            meth = str(r.get("registration_method") or r.get("registration_stage") or "").strip() or "常规注册"
            former = str(r.get("former_club_raw") or r.get("former_club") or "").strip()
            st = str(r.get("display_status") or r.get("registration_status") or r.get("status") or "注册完成").strip()
            if st in ("ACTIVE", "RETAINED", "JOINED", "REGISTERED"):
                st = "注册完成"
            ev_date = str(r.get("effective_at") or r.get("published_at") or "").strip()[:10]
            rec_id = str(r.get("record_id") or r.get("registration_id") or "").strip()
            return (ss, oid, cat or ("FOREIGN" if is_foreign else ""), term, meth, former, st, ev_date, rec_id)

        _dom_r, _for_r, _ros_r = _inv12_raw_rows_by_uid.get(target_uid, ((), (), ()))
        for _src_kind, _rows in (("domestic", _dom_r), ("foreign", _for_r)):
            for _r in _rows:
                _ss = str(_r.get("season") or "").strip().replace("–", "-")
                if not _ss or not re.match(r"^\d{4}-\d{4}$", _ss):
                    continue
                _rc = str(
                    _r.get("organization_id")
                    or _r.get("club_official")
                    or _r.get("club")
                    or _r.get("organization_name")
                    or ""
                ).strip()
                _res = registry.resolve_strict(_rc, season=_ss) if _rc else None
                _oid = (_res.organization_id if (_res and _res.is_resolved and _res.organization_id) else _rc) or ""
                if not _oid:
                    continue
                seen_events.add(_row_event_key(_r, _ss, _oid, _src_kind == "foreign"))
                seen_base.add((_ss, _oid))
        for _rl in _ros_r:
            _ss = str(_rl.get("season") or "").strip().replace("–", "-")
            if not _ss or not re.match(r"^\d{4}-\d{4}$", _ss):
                continue
            _rc = str(
                _rl.get("organization_id")
                or _rl.get("club_official")
                or _rl.get("club")
                or _rl.get("organization_name")
                or ""
            ).strip()
            _res = registry.resolve_strict(_rc, season=_ss) if _rc else None
            _oid = (_res.organization_id if (_res and _res.is_resolved and _res.organization_id) else _rc) or ""
            if not _oid or (_ss, _oid) in seen_base:
                continue
            seen_events.add(_row_event_key(_rl, _ss, _oid, _rl.get("registration_type") == "FOREIGN"))
            seen_base.add((_ss, _oid))
        return len(seen_events)

    for _p in ds.persons:
        if not isinstance(_p, Mapping):
            continue
        _uid = str(_p.get("person_uid") or "").strip()
        if not _uid:
            continue
        _erole = str(_p.get("entity_role") or _p.get("primary_role") or "").strip().upper()
        if _erole in {"CHRONICLER", "JOURNALIST", "REPORTER", "MEDIA_CHRONICLER"}:
            continue
        _tenures = [t for t in (_p.get("role_tenures") or ()) if isinstance(t, Mapping)]
        _is_pure_pre2025_retired = (
            not str(_p.get("current_club") or "").strip()
            and bool(_tenures)
            and all(
                str(t.get("season_end") or t.get("season") or "")
                and str(t.get("season_end") or t.get("season") or "") < "2025-2026"
                for t in _tenures
            )
        )
        _pmeta = html_meta_by_uid.get(_uid.casefold())
        if _pmeta is None:
            if not _is_pure_pre2025_retired and not _uid.upper().startswith("PERS-GRASS-"):
                _add_violation("INV-12", f"{_uid}:missing_person_html_page")
            continue
        if not _p.get("current_club") and _pmeta.get("present_tense_lead_unregistered"):
            _add_violation("INV-11", f"{_uid}:present_tense_lead_on_unregistered_player")

        _dossier_inv12 = _get_pub_dossier(_uid)
        _mcp_reg_hist = _dossier_inv12.get("registration_history") or []
        _bound_reg_count = _count_raw_bound_events(_uid)
        _html_reg_rows = int(_pmeta.get("html_reg_rows") or 0)
        if len(_mcp_reg_hist) != _bound_reg_count or len(_mcp_reg_hist) != _html_reg_rows:
            _add_violation(
                "INV-12",
                f"{_uid}:mcp={len(_mcp_reg_hist)}:html={_html_reg_rows}:bound={_bound_reg_count}",
            )

    pre2025_bound_registration_rows = 0
    for _mr in ds.master_rows:
        if not isinstance(_mr, Mapping):
            continue
        _ms = str(_mr.get("season") or "").strip()
        _m_yr = re.match(r"^(\d{4})-", _ms)
        if _m_yr and 2017 <= int(_m_yr.group(1)) <= 2024:
            if str(_mr.get("person_uid") or "").strip().startswith("PERS-"):
                pre2025_bound_registration_rows += 1

    broken_links_total = 0
    site_root_res = site_dir.resolve()
    _resolved_href_ok: Dict[Tuple[Path, str], bool] = {}

    def _check_rel_target(parent_dir: Path, rel_p: str) -> bool:
        _k = (parent_dir, rel_p)
        _hit = _resolved_href_ok.get(_k)
        if _hit is None:
            _target = (parent_dir / rel_p).resolve()
            _hit = (site_root_res in _target.parents or _target == site_root_res) and _target.exists()
            _resolved_href_ok[_k] = _hit
        return _hit

    for _hf in sorted(site_dir.rglob("*.html")):
        _rel_hf_posix = _hf.relative_to(site_dir).as_posix()
        _m_hyg = _memo_html_entries.get(str(_hf.relative_to(site_dir)))
        if (
            _m_hyg is not None
            and "escaped_html_tag_literal" in _m_hyg
            and "body_deck_leak" in _m_hyg
            and "rel_hrefs" in _m_hyg
        ):
            if _m_hyg["escaped_html_tag_literal"]:
                _add_violation("INV-14", f"{_rel_hf_posix}:escaped_html_tag_literal")
            if _m_hyg["body_deck_leak"]:
                _add_violation("INV-14", f"{_rel_hf_posix}:body_deck_tag_leak")
            for _rel_path in _m_hyg["rel_hrefs"]:
                if not _check_rel_target(_hf.parent, _rel_path):
                    broken_links_total += 1
            continue
        _htxt = _hf.read_text(encoding="utf-8")
        _hygiene_dom = _DOMInspector()
        _hygiene_dom.feed(_htxt)
        _hygiene_dom.close()
        if any(_escaped_html_tag_re.search(_seg) for _seg in _hygiene_dom.text_segments):
            _add_violation("INV-14", f"{_rel_hf_posix}:escaped_html_tag_literal")
        if _hygiene_dom.body_deck_leak:
            _add_violation("INV-14", f"{_rel_hf_posix}:body_deck_tag_leak")
        for _raw_href in re.findall(r'href="([^"]+)"', _htxt):
            _href_u = _html.unescape(_raw_href).strip()
            if not _href_u or _href_u.startswith("#"):
                continue
            _parsed = urlsplit(_href_u)
            if _parsed.scheme.lower() in {"http", "https", "mailto", "javascript", "data"}:
                continue
            _rel_path = unquote(_parsed.path)
            if not _rel_path:
                continue
            if not _check_rel_target(_hf.parent, _rel_path):
                broken_links_total += 1

    # INV-14 (index & active-20 roster non-zero guard)
    from .club_registry import _CLUB_SPECS as _INV_CLUB_SPECS

    _require_all_20_active = bool(
        counter_baselines and int(counter_baselines.get("active_20_clubs_registered_total") or 0) >= 20
    )
    _index_html_path = site_dir / "index.html"
    if _index_html_path.is_file():
        _index_txt = _index_html_path.read_text(encoding="utf-8")
        for _m_li in re.finditer(
            r'<li>\s*<a\s+href="clubs/([^"/]+)/index\.html"[^>]*>.*?</a>\s*（([^）]+)）\s*</li>',
            _index_txt,
            flags=re.S,
        ):
            _slug_li = _m_li.group(1).strip().lower()
            _badge_li = _m_li.group(2).strip()
            _oid_guess = _slug_li.upper()
            _spec_li = _builtin_reg.get_spec(_oid_guess)
            if _spec_li is not None and _spec_li.status == "HISTORICAL_DISSOLVED":
                continue
            if re.search(r"当季在册\s*0\s*人", _badge_li):
                _club_sig_gt0 = False
                _club_html_li = site_dir / "clubs" / _slug_li / "index.html"
                if _club_html_li.is_file():
                    _m_sig_li = re.search(
                        r'当季在册</div><div class="signal-val">(\d+)</div>',
                        _club_html_li.read_text(encoding="utf-8"),
                    )
                    if _m_sig_li and int(_m_sig_li.group(1)) > 0:
                        _club_sig_gt0 = True
                if _require_all_20_active or _club_sig_gt0:
                    _add_violation("INV-14", f"index.html:active_club_zero_roster:{_slug_li}")

    if _require_all_20_active:
        for _spec_act in _INV_CLUB_SPECS:
            if _spec_act.status == "HISTORICAL_DISSOLVED":
                continue
            _cc_act = club_cards_by_org.get(_spec_act.organization_id)
            if not (isinstance(_cc_act, Mapping) and _cc_act.get("active_person_uids")):
                _add_violation("INV-14", f"active_club_zero_roster:{_spec_act.organization_id}")

    # INV-13..15: Single-table entity uniqueness, alphabet/deck/unsourced-history hygiene, core section citations
    _han_re = re.compile(r"[\u4e00-\u9fff]")
    _club_scan_files: List[Path] = []
    if (site_dir / "clubs").is_dir():
        _club_scan_files.extend(sorted((site_dir / "clubs").glob("org-cba-*.html")))
        _club_scan_files.extend(sorted((site_dir / "clubs").glob("*/index.html")))

    _core_citation_sections = (
        "最新阵容",
        "球队名称与冠名沿革",
        "队史长期效力与代表性在档人物",
        "历年成绩",
        "队史荣誉与官方奖项",
        "退役球衣",
        "历任主教练",
    )
    for _ch_path in _club_scan_files:
        _ch_txt = _ch_path.read_text(encoding="utf-8")
        _ch_label = _ch_path.name if _ch_path.parent.name == "clubs" else f"{_ch_path.parent.name}/{_ch_path.name}"

        # INV-14a: Unsourced hardcoded 湖北新世纪 + general unsourced standings team-name evolution check
        if "湖北新世纪" in _ch_txt:
            _add_violation("INV-14", f"{_ch_label}:unsourced_hubei_xinshiji")
        _oid_m_ch = re.search(r"(org-cba-[a-z0-9_-]+)", _ch_label.lower())
        if _oid_m_ch:
            _ch_oid_norm = _oid_m_ch.group(1).upper()
        else:
            _slug_tok = _ch_path.parent.name if _ch_path.name == "index.html" else _ch_path.stem
            _ch_oid_norm = str(club_oid_by_name.get(_slug_tok.casefold()) or "").strip().upper()
            if not _ch_oid_norm:
                _cand_oid = f"ORG-CBA-{_slug_tok.upper()}"
                if _builtin_reg.get_spec(_cand_oid) is not None:
                    _ch_oid_norm = _cand_oid
                else:
                    _res_slug = _builtin_reg.resolve_strict(_slug_tok)
                    if _res_slug.is_resolved and _res_slug.organization_id:
                        _ch_oid_norm = _res_slug.organization_id.upper()
        _verified_standing_names: Set[str] = set()
        for _sr_chk in getattr(ds, "club_season_standings", ()) or ():
            if not isinstance(_sr_chk, Mapping):
                continue
            _sr_oid = str(_sr_chk.get("organization_id") or "").strip().upper()
            if not _ch_oid_norm or _sr_oid != _ch_oid_norm:
                continue
            _has_sha = any(
                len(str(_sr_chk.get(sk) or "").strip()) == 64
                for sk in ("regular_raw_sha256", "playoff_raw_sha256", "raw_sha256", "evidence_sha256")
            )
            _has_url = any(
                str(_sr_chk.get(uk) or "").strip().startswith("https://")
                for uk in ("regular_source_url", "playoff_source_url", "source_url", "url")
            )
            if _has_sha or _has_url:
                for _nk in ("season_team_name", "team_name"):
                    _nv = str(_sr_chk.get(_nk) or "").strip()
                    if _nv:
                        _verified_standing_names.add(_nv)
        _m_evo_tbl = re.search(
            r"<h3[^>]*>[^<]*历年 CBA 官方参赛队名沿革</h3>\s*<table[^>]*>(.*?)</table>",
            _ch_txt,
            flags=re.S,
        )
        if _m_evo_tbl:
            for _tr_e in re.findall(r"<tr\b[^>]*>(.*?)</tr>", _m_evo_tbl.group(1), flags=re.S):
                _tds_e = re.findall(r"<td[^>]*>(.*?)</td>", _tr_e, flags=re.S)
                if len(_tds_e) >= 2:
                    _evo_tm = _html.unescape(re.sub(r"<[^>]+>", "", _tds_e[1])).strip()
                    if _evo_tm and _evo_tm not in _verified_standing_names:
                        _add_violation("INV-14", f"{_ch_label}:unsourced_evolution_team_name:{_evo_tm}")

        # INV-14b: Deck duplicate wording & historical-dissolved present-tense guard
        _m_cdeck = re.search(r'<p class="deck">(.*?)</p>', _ch_txt, flags=re.S)
        if _m_cdeck:
            _cdeck_txt = _html.unescape(re.sub(r"<[^>]+>", "", _m_cdeck.group(1))).strip()
            _m_dup = re.search(r"现参赛队名：([^，]+)，简称([^）]+)", _cdeck_txt)
            if _m_dup and _m_dup.group(1).strip() == _m_dup.group(2).strip():
                _add_violation("INV-14", f"{_ch_label}:dup_deck_term:{_m_dup.group(1).strip()}")
            if "org-cba-bayi" in _ch_label.lower() and "现参赛" in _cdeck_txt:
                _add_violation("INV-14", f"{_ch_label}:dissolved_present_tense_deck")

        # INV-13 & INV-14c: Roster table uniqueness & foreign English-name Han exclusion
        for _tbl_kind, _tbl_body in re.findall(
            r"<h3[^>]*>[^<]*(国内球员名单|外籍球员名单)</h3>\s*<table[^>]*>(.*?)</table>",
            _ch_txt,
            flags=re.S,
        ):
            _tb_m = re.search(r"<tbody>(.*?)</tbody>", _tbl_body, flags=re.S)
            _tb_inner = _tb_m.group(1) if _tb_m else _tbl_body
            _seen_names: Dict[str, Set[str]] = {}
            for _tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", _tb_inner, flags=re.S):
                _tds = re.findall(r"<td[^>]*>(.*?)</td>", _tr, flags=re.S)
                if not _tds:
                    continue
                _first_plain = _html.unescape(re.sub(r"<[^>]+>", "", _tds[0])).strip()
                if not _first_plain or _first_plain == "-":
                    continue
                _uid_m = re.search(r"persons/(pers-[a-z0-9_-]+)\.html", _tds[0], flags=re.I)
                _uid_tok = _uid_m.group(1).lower() if _uid_m else ""
                _name_cf = _first_plain.casefold()
                if _name_cf in _seen_names:
                    # Only allow same name if both rows carry distinct confirmed PERS-* UIDs
                    if not _uid_tok or _uid_tok in _seen_names[_name_cf] or "" in _seen_names[_name_cf]:
                        _add_violation("INV-13", f"{_ch_label}:{_tbl_kind}:dup_player:{_first_plain}")
                    _seen_names[_name_cf].add(_uid_tok)
                else:
                    _seen_names[_name_cf] = {_uid_tok}

                if _tbl_kind == "外籍球员名单" and len(_tds) >= 2:
                    _en_plain = _html.unescape(re.sub(r"<[^>]+>", "", _tds[1])).strip()
                    if _han_re.search(_en_plain):
                        _add_violation("INV-14", f"{_ch_label}:han_in_foreign_en:{_en_plain}")

        # INV-15: Real #fn- anchor + footnote target verification & anti-placeholder check (F6)
        _fn_targets_by_id: Dict[str, str] = {}
        _m_footnotes_sec = re.search(r'<section[^>]*id="footnotes"[^>]*>(.*?)</section>', _ch_txt, flags=re.S)
        if _m_footnotes_sec:
            for _fn_id_m, _fn_li_body in re.findall(
                r'<li[^>]*id="(fn-\d+)"[^>]*>(.*?)</li>',
                _m_footnotes_sec.group(1),
                flags=re.S,
            ):
                _fn_targets_by_id[_fn_id_m] = _fn_li_body

        def _fn_li_has_real_source(li_body: str) -> bool:
            for _href_m in re.findall(r'href="([^"]+)"', li_body):
                if _href_m.startswith("#fnref-"):
                    continue
                if ("sources/" in _href_m) and _href_m.endswith(".html"):
                    return True
                if _href_m.startswith("https://") and _href_m.rstrip("/") not in (
                    "https://www.cbaleague.com",
                    "https://www.cbaleague.com/data/#",
                ):
                    return True
            return False

        _target_ss_inv = str(ds.operational_checkpoint.get("target_season") or "2026-2027").strip()
        _ch_has_sourced_roster = any(
            isinstance(_r, Mapping)
            and bool(_ch_oid_norm)
            and str(_r.get("organization_id") or "").strip().upper() == _ch_oid_norm
            and (not str(_r.get("season") or "").strip() or str(_r.get("season") or "").strip() == _target_ss_inv)
            and (
                str(_r.get("source_url") or "").strip().startswith("https://")
                or str(_r.get("raw_sha256") or _r.get("evidence_sha256") or "").strip()
            )
            for _r in [*ds.master_rows, *ds.foreign_rows, *ds.roster_ledger]
        )
        _ch_has_sourced_standings = bool(_verified_standing_names)
        _ch_honor_entry = (ds.club_honors.get("clubs") or {}).get(_ch_oid_norm) if isinstance(ds.club_honors, Mapping) and isinstance(ds.club_honors.get("clubs"), Mapping) else {}
        _ch_has_sourced_honors = any(
            isinstance(_h, Mapping)
            and (
                str(_h.get("source_url") or "").strip().startswith("https://")
                or str(_h.get("raw_sha256") or "").strip()
            )
            for _h in [
                *(_ch_honor_entry.get("championships") or () if isinstance(_ch_honor_entry, Mapping) else ()),
                *(_ch_honor_entry.get("major_individual_awards") or () if isinstance(_ch_honor_entry, Mapping) else ()),
            ]
        )
        _ch_has_sourced_stats = any(
            isinstance(_s, Mapping)
            and bool(_ch_oid_norm)
            and str(_s.get("organization_id") or "").strip().upper() == _ch_oid_norm
            and (
                str(_s.get("source_url") or "").strip().startswith("https://")
                or str(_s.get("raw_sha256") or "").strip()
            )
            for _s in getattr(ds, "_raw_season_stats", ()) or ()
        )

        for _sec_block in re.split(r"(?=<h2[^>]*>)", _ch_txt):
            _m_h2 = re.match(r"<h2[^>]*>(.*?)</h2>", _sec_block, flags=re.S)
            if not _m_h2:
                continue
            _h2_plain = _html.unescape(re.sub(r"<[^>]+>", "", _m_h2.group(1))).strip()
            if not any(_ckw in _h2_plain for _ckw in _core_citation_sections):
                continue

            # Reject fake placeholder #fn- strings in non-anchor HTML or dangling #fn- text
            if "#fn-placeholder" in _sec_block:
                _add_violation("INV-15", f"{_ch_label}:placeholder_fn:{_h2_plain}")
                continue

            _anchor_fn_ids = re.findall(r'<a\b[^>]*href="#(fn-\d+)"[^>]*>\[\d+\]</a>', _sec_block)
            # If text contains #fn- without valid <a href="#fn-N">[N]</a> anchor -> reject tampering
            if "#fn-" in _sec_block and not _anchor_fn_ids:
                _add_violation("INV-15", f"{_ch_label}:invalid_fn_anchor:{_h2_plain}")
                continue

            _sec_requires_fn = (
                ("最新阵容" in _h2_plain and _ch_has_sourced_roster)
                or ("球队名称与冠名沿革" in _h2_plain and _ch_has_sourced_standings)
                or ("历年成绩" in _h2_plain and _ch_has_sourced_standings)
                or ("队史荣誉" in _h2_plain and _ch_has_sourced_honors)
                or ("长期效力" in _h2_plain and _ch_has_sourced_stats)
                or ("退役球衣" in _h2_plain and bool(_ch_honor_entry.get("retired_jerseys") if isinstance(_ch_honor_entry, Mapping) else False))
                or ("历任主教练" in _h2_plain and bool(_ch_honor_entry.get("historical_head_coaches") if isinstance(_ch_honor_entry, Mapping) else False))
                or (
                    "退役球衣" not in _h2_plain
                    and "历任主教练" not in _h2_plain
                    and "暂未收录官方出处" not in _sec_block
                    and "缺证沿革按规范列为未知" not in _sec_block
                    and "未附带可核验原件链接" not in _sec_block
                    and "待补充逐条原件引用" not in _sec_block
                )
            )
            if _sec_requires_fn and not _anchor_fn_ids:
                _add_violation("INV-15", f"{_ch_label}:missing_fn_citation:{_h2_plain}")
                continue

            for _fn_id in _anchor_fn_ids:
                if _fn_id not in _fn_targets_by_id:
                    _add_violation("INV-15", f"{_ch_label}:dangling_fn_target:{_fn_id}:{_h2_plain}")
                elif not _fn_li_has_real_source(_fn_targets_by_id[_fn_id]):
                    _add_violation("INV-15", f"{_ch_label}:unsourced_fn_target:{_fn_id}:{_h2_plain}")

    # INV-13 (MCP active_roster uniqueness across clubs/seasons)
    for _org in ds.organizations:
        if not isinstance(_org, Mapping):
            continue
        _oid = str(_org.get("organization_id") or "").strip()
        if not _oid:
            continue
        _org_seasons = [str(s).strip() for s in (_org.get("seasons") or ()) if str(s).strip()]
        if not _org_seasons:
            _org_seasons = [str(ds.operational_checkpoint.get("target_season") or "2026-2027")]
        for _ss in _org_seasons:
            _mcp_r = ds.tool_get_club_roster({"club": _oid, "season": _ss}, auth)
            _ar = _mcp_r.get("active_roster")
            if not isinstance(_ar, Mapping):
                continue
            for _rk_kind in ("domestic", "foreign"):
                _seen_mcp: Dict[str, Set[str]] = {}
                for _ar_row in _ar.get(_rk_kind) or ():
                    if not isinstance(_ar_row, Mapping):
                        continue
                    _ar_nm = str(
                        _ar_row.get("player_zh")
                        or _ar_row.get("player")
                        or _ar_row.get("canonical_name")
                        or _ar_row.get("player_name")
                        or ""
                    ).strip().casefold()
                    _ar_uid = str(_ar_row.get("person_uid") or _ar_row.get("player_uid") or "").strip().casefold()
                    if not _ar_nm:
                        continue
                    if _ar_nm in _seen_mcp:
                        if not _ar_uid or _ar_uid in _seen_mcp[_ar_nm] or "" in _seen_mcp[_ar_nm]:
                            _add_violation("INV-13", f"mcp:{_oid}:{_ss}:{_rk_kind}:dup:{_ar_nm}")
                        _seen_mcp[_ar_nm].add(_ar_uid)
                    else:
                        _seen_mcp[_ar_nm] = {_ar_uid}

    bio_positions_count = 0
    bio_int_heights_count = 0
    for _bp in ds.bio_profiles.values():
        if not isinstance(_bp, Mapping):
            continue
        _b_pos = str(_bp.get("position") or "").strip()
        if _b_pos and _b_pos.upper() not in {"—", "-", "UNKNOWN", "NONE", "NULL", "N/A"}:
            bio_positions_count += 1
        _b_h = _bp.get("height_cm")
        if isinstance(_b_h, int) and not isinstance(_b_h, bool) and _b_h > 0:
            bio_int_heights_count += 1

    _coach_disc_keys: Set[Tuple[str, str, str]] = set()

    def _collect_coach_discrepancies(container: Any, fallback_oid: str = "") -> None:
        if isinstance(container, Sequence) and not isinstance(container, (str, bytes)):
            for item in container:
                if isinstance(item, Mapping) and item.get("has_institutional_discrepancy"):
                    _oid_c = str(item.get("organization_id") or fallback_oid).strip().upper()
                    _ss_c = str(item.get("season") or "").strip()
                    _nm_c = str(item.get("person_uid") or item.get("person_name") or item.get("name") or "").strip().casefold()
                    _coach_disc_keys.add((_oid_c, _ss_c, _nm_c))
        elif isinstance(container, Mapping):
            _def_oid = str(container.get("organization_id") or fallback_oid).strip().upper()
            for _fk_c in ("facets", "coach_role_facets", "staff"):
                if container.get(_fk_c):
                    _collect_coach_discrepancies(container[_fk_c], fallback_oid=_def_oid)
            if isinstance(container.get("clubs"), Mapping):
                for _ck_c, _cv_c in container["clubs"].items():
                    _collect_coach_discrepancies(_cv_c, fallback_oid=str(_ck_c))

    _collect_coach_discrepancies(getattr(ds, "coach_role_facets", None))
    _collect_coach_discrepancies(getattr(ds, "shenzhen_pilot_context", None))
    coach_discrepancy_count = len(_coach_disc_keys)
    overseas_tenures_count = len(ds.overseas_tenures)

    # INV-16: Match/game_logs uniqueness, HTML<->MCP<->PPV recent_games parity,
    # implausible official numbers zero-leak, and grassroots/relationship guardrails.
    from .phase2_guardrails import (
        count_ten_year_undecided_rows,
        is_implausible_birth_date,
        is_implausible_body_metric,
    )

    seen_match_gids: Set[str] = set()
    match_results_final_count = 0
    for _mr_inv in getattr(ds, "match_results", ()) or ():
        if not isinstance(_mr_inv, Mapping):
            continue
        _gid_m = str(_mr_inv.get("game_id") or "").strip()
        if _gid_m:
            if _gid_m in seen_match_gids:
                _add_violation("INV-16", f"duplicate_match_game_id:{_gid_m}")
            seen_match_gids.add(_gid_m)
        if str(_mr_inv.get("status") or "").strip().upper() == "FINAL":
            match_results_final_count += 1

    seen_gl_pairs: Set[Tuple[str, str]] = set()
    mcp_public_gl_uids: Set[str] = set()
    active_season_gl_uids: Set[str] = set()
    gl_rows_all = [g for g in (getattr(ds, "game_logs", ()) or ()) if isinstance(g, Mapping)]
    gl_seasons = {str(g.get("season") or "").strip() for g in gl_rows_all if str(g.get("season") or "").strip()}
    target_ss = str(ds.operational_checkpoint.get("target_season") or "").strip()
    if not target_ss or (gl_seasons and target_ss not in gl_seasons):
        final_seasons = sorted(
            str(m.get("season") or "").strip()
            for m in (getattr(ds, "match_results", ()) or ())
            if isinstance(m, Mapping)
            and str(m.get("status") or "").strip().upper() == "FINAL"
            and str(m.get("season") or "").strip()
        )
        if final_seasons:
            target_ss = final_seasons[-1]
        elif gl_seasons:
            target_ss = sorted(gl_seasons)[-1]
    _hist_digests = compute_historical_season_digests(
        getattr(ds, "match_results", ()) or (),
        gl_rows_all,
        target_season=target_ss,
    )
    _reusable_hist_seasons = extract_reusable_historical_seasons(_prior_inv_memo, _hist_digests)
    _memo_skipped_historical_rows = 0
    _cur_season_team_pts: Dict[Tuple[str, str], List[int]] = defaultdict(list)
    _cur_season_team_player_rows: Dict[Tuple[str, str], int] = defaultdict(int)
    _cur_season_orphan_gids: List[Tuple[str, str]] = []
    _dated_public_gl_uids: Set[str] = set()
    for _gl_inv in gl_rows_all:
        _gl_uid = str(_gl_inv.get("person_uid") or "").strip()
        _gl_gid = str(_gl_inv.get("game_id") or "").strip()
        _gl_sea = str(_gl_inv.get("season") or "").strip()
        _is_pub_gl = stat_visible_to_tier(_gl_inv, "public")
        if _gl_uid and _is_pub_gl:
            mcp_public_gl_uids.add(_gl_uid)
            if (
                str(_gl_inv.get("game_date") or "").strip()
                and _gl_gid
                and (not target_ss or not _gl_sea or _gl_sea == target_ss)
            ):
                _dated_public_gl_uids.add(_gl_uid)
        if _gl_uid and target_ss and _gl_sea == target_ss:
            active_season_gl_uids.add(_gl_uid)
            # Live current-season cross-table FK & boxscore conservation accumulators (NEVER skipped!)
            if seen_match_gids and _gl_gid and _gl_gid not in seen_match_gids:
                _cur_season_orphan_gids.append((_gl_uid, _gl_gid))
            if seen_ds_uids and _gl_uid.startswith("PERS-") and _gl_uid not in seen_ds_uids:
                _add_violation("INV-16", f"cur_season_orphan_game_log_uid:{_gl_uid}:{_gl_gid}")
            _gl_oid = str(_gl_inv.get("organization_id") or _gl_inv.get("team_id") or "").strip()
            _gl_metrics = _gl_inv.get("metrics")
            _gl_pts = _gl_metrics.get("points") if (isinstance(_gl_metrics, Mapping) and _gl_metrics.get("points") is not None) else _gl_inv.get("points")
            _is_dnp_gl = _gl_inv.get("did_not_play") is True or bool(str(_gl_inv.get("dnp_reason") or "").strip())
            if _gl_gid and _gl_oid and not _is_dnp_gl:
                _cur_season_team_player_rows[(_gl_gid, _gl_oid)] += 1
                if isinstance(_gl_pts, (int, float)) and not isinstance(_gl_pts, bool):
                    _cur_season_team_pts[(_gl_gid, _gl_oid)].append(int(_gl_pts))
        if _gl_sea and _gl_sea in _reusable_hist_seasons:
            _memo_skipped_historical_rows += 1
            continue
        if _gl_uid and _gl_gid:
            if (_gl_uid, _gl_gid) in seen_gl_pairs:
                _add_violation("INV-16", f"duplicate_game_log:{_gl_uid}:{_gl_gid}")
            seen_gl_pairs.add((_gl_uid, _gl_gid))

    _has_full_cur_boxscores = any(cnt >= 5 for cnt in _cur_season_team_player_rows.values())
    if _cur_season_orphan_gids and (_has_full_cur_boxscores or prior_dir is not None):
        for _ouid, _ogid in _cur_season_orphan_gids:
            _add_violation("INV-16", f"cur_season_orphan_game_log_gid:{_ouid}:{_ogid}")

    # Live current-season match score conservation (quarter sums & boxscore player sums)
    if target_ss:
        for _mr_cons in getattr(ds, "match_results", ()) or ():
            if not isinstance(_mr_cons, Mapping):
                continue
            if str(_mr_cons.get("season") or "").strip() != target_ss:
                continue
            if str(_mr_cons.get("status") or "").strip().upper() != "FINAL":
                continue
            _c_gid = str(_mr_cons.get("game_id") or "").strip()
            if not _c_gid:
                continue
            _c_qs = _mr_cons.get("quarter_scores")
            for _side_k, _oid_k, _sc_k in (("home", "home_org_id", "home_score"), ("away", "away_org_id", "away_score")):
                _c_sc = _mr_cons.get(_sc_k)
                _c_oid = str(_mr_cons.get(_oid_k) or "").strip()
                if isinstance(_c_sc, int) and not isinstance(_c_sc, bool):
                    if isinstance(_c_qs, Mapping) and isinstance(_c_qs.get(_side_k), list) and _c_qs[_side_k]:
                        _q_nums = [x for x in _c_qs[_side_k] if isinstance(x, int) and not isinstance(x, bool)]
                        if len(_q_nums) == len(_c_qs[_side_k]) and sum(_q_nums) != _c_sc:
                            _add_violation("INV-16", f"cur_season_quarter_sum_mismatch:{_c_gid}:{_side_k}:{sum(_q_nums)}!={_c_sc}")
                    if _c_oid and ((_c_gid, _c_oid) in _cur_season_team_player_rows or (_c_gid, _c_oid) in _cur_season_team_pts):
                        _p_list = _cur_season_team_pts.get((_c_gid, _c_oid), ())
                        _row_cnt = _cur_season_team_player_rows.get((_c_gid, _c_oid), 0)
                        _p_sum = sum(_p_list)
                        if _p_sum > _c_sc or (_row_cnt >= 5 and _p_sum != _c_sc):
                            _add_violation("INV-16", f"cur_season_boxscore_score_mismatch:{_c_gid}:{_c_oid}:{_p_sum}!={_c_sc}")

    mcp_gl_by_uid_gid: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    mcp_gl_list_by_uid: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for _gl_m_row in getattr(ds, "game_logs", ()) or ():
        if not isinstance(_gl_m_row, Mapping) or not stat_visible_to_tier(_gl_m_row, "public"):
            continue
        _mu = str(_gl_m_row.get("person_uid") or "").strip()
        _mg = str(_gl_m_row.get("game_id") or "").strip()
        if _mu and _mg:
            mcp_gl_by_uid_gid[(_mu, _mg)] = _gl_m_row
            mcp_gl_list_by_uid[_mu].append(_gl_m_row)

    _PARITY_STAT_FIELDS = (
        "points",
        "rebounds",
        "assists",
        "steals",
        "blocks",
        "turnovers",
        "minutes_played",
        "field_goals_made",
        "field_goals_attempted",
        "three_point_made",
        "three_point_attempted",
        "free_throws_made",
        "free_throws_attempted",
    )

    def _stat_fld(row_m: Mapping[str, Any], fld_name: str) -> Any:
        m_sub = row_m.get("metrics")
        if isinstance(m_sub, Mapping) and fld_name in m_sub and m_sub.get(fld_name) is not None:
            return m_sub.get(fld_name)
        return row_m.get(fld_name)

    for _ppv_p in ppv_persons_list:
        if not isinstance(_ppv_p, Mapping):
            continue
        _ppv_uid = str(_ppv_p.get("person_uid") or "").strip()
        _ppv_rg = _ppv_p.get("recent_games") or ()
        _expected_gids = [
            str(_g.get("game_id") or "").strip()
            for _g in sorted(
                mcp_gl_list_by_uid.get(_ppv_uid, ()),
                key=lambda x: str(x.get("game_date") or ""),
                reverse=True,
            )[:5]
            if str(_g.get("game_id") or "").strip()
        ]
        _actual_gids = [
            str(_rg.get("game_id") or "").strip()
            for _rg in _ppv_rg
            if isinstance(_rg, Mapping) and str(_rg.get("game_id") or "").strip()
        ]
        if _expected_gids != _actual_gids:
            _add_violation("INV-16", f"ppv_mcp_recent_games_set_mismatch:{_ppv_uid}:{_actual_gids}!={_expected_gids}")
        _seen_ppv_gids: Set[str] = set()
        for _rg_item in _ppv_rg:
            if not isinstance(_rg_item, Mapping):
                continue
            _rg_gid = str(_rg_item.get("game_id") or "").strip()
            if _rg_gid:
                if _rg_gid in _seen_ppv_gids:
                    _add_violation("INV-16", f"ppv_duplicate_recent_game:{_ppv_uid}:{_rg_gid}")
                _seen_ppv_gids.add(_rg_gid)
                if (_ppv_uid, _rg_gid) not in mcp_gl_by_uid_gid:
                    _add_violation("INV-16", f"ppv_mcp_game_mismatch:{_ppv_uid}:{_rg_gid}")
                else:
                    _mcp_row = mcp_gl_by_uid_gid[(_ppv_uid, _rg_gid)]
                    for _sfld in _PARITY_STAT_FIELDS:
                        _pv = _stat_fld(_rg_item, _sfld)
                        _mv = _stat_fld(_mcp_row, _sfld)
                        if _pv != _mv:
                            _add_violation("INV-16", f"ppv_mcp_stat_mismatch:{_ppv_uid}:{_rg_gid}:{_sfld}:{_pv}!={_mv}")

    # Check raw staging bio/combine files across all supported shapes (list or dict)
    _stg_bio_p = root / "staging" / "person_bio_profiles.json"
    if _stg_bio_p.is_file():
        try:
            _stg_bio_doc = json.loads(_stg_bio_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _add_violation("INV-16", "staging_bio_invalid_json")
            _stg_bio_doc = None
        if _stg_bio_doc is not None:
            _raw_profiles_container = (
                _stg_bio_doc.get("profiles")
                if isinstance(_stg_bio_doc, Mapping) and "profiles" in _stg_bio_doc
                else _stg_bio_doc
            )
            _bio_iter: List[Tuple[str, Mapping[str, Any]]] = []
            if isinstance(_raw_profiles_container, list):
                for _sb in _raw_profiles_container:
                    if isinstance(_sb, Mapping):
                        _bio_iter.append((str(_sb.get("person_uid") or "").strip(), _sb))
            elif isinstance(_raw_profiles_container, Mapping):
                for _bk_uid, _sb in _raw_profiles_container.items():
                    if isinstance(_sb, Mapping):
                        _bio_iter.append((str(_sb.get("person_uid") or _bk_uid or "").strip(), _sb))
            else:
                _add_violation("INV-16", "staging_bio_unsupported_shape")
            for _sb_uid, _sb in _bio_iter:
                if is_implausible_birth_date(_sb.get("birth_date")):
                    _add_violation("INV-16", f"staging_unwithheld_birth_date:{_sb_uid}")
                for _pfld in ("height_cm", "weight_kg", "wingspan_cm", "standing_reach_cm", "body_fat_pct"):
                    if is_implausible_body_metric(_pfld, _sb.get(_pfld)):
                        _add_violation("INV-16", f"staging_unwithheld_{_pfld}:{_sb_uid}")

    for _bp_uid, _bp_row in (ds.bio_profiles or {}).items():
        if not isinstance(_bp_row, Mapping):
            continue
        if is_implausible_birth_date(_bp_row.get("birth_date")):
            _add_violation("INV-16", f"unwithheld_implausible_birth_date:{_bp_uid}")
        for _pfld in ("height_cm", "weight_kg", "wingspan_cm", "standing_reach_cm", "body_fat_pct"):
            if is_implausible_body_metric(_pfld, _bp_row.get(_pfld)):
                _add_violation("INV-16", f"unwithheld_implausible_{_pfld}:{_bp_uid}")

    for _cm_row in getattr(ds, "physical_combine_metrics", ()) or ():
        if not isinstance(_cm_row, Mapping):
            continue
        _cm_uid = str(_cm_row.get("person_uid") or "").strip()
        for _pfld in ("height_cm", "weight_kg", "wingspan_cm", "standing_reach_cm", "body_fat_pct"):
            if is_implausible_body_metric(_pfld, _cm_row.get(_pfld)):
                _add_violation("INV-16", f"unwithheld_combine_{_pfld}:{_cm_uid}")

    for _rel_row in getattr(ds, "person_relationships", ()) or ():
        if not isinstance(_rel_row, Mapping):
            continue
        _st_rel = str(_rel_row.get("source_type") or "").strip().upper()
        if _st_rel in ("MEDIA_RUMOR", "INFERRED"):
            _add_violation("INV-16", f"unsourced_relationship:{_rel_row.get('record_id')}")

    for _act_uid in active_by_uid_from_clubs:
        if _act_uid.startswith("PERS-GRASS-"):
            _add_violation("INV-16", f"grassroots_leaked_into_20_clubs:{_act_uid}")

    html_recent_games_persons = 0
    html_recent_uids: Set[str] = set()
    for _ph in person_htmls:
        _rel_ph_gl = str(_ph.relative_to(site_dir))
        _memo_ph_gl = _memo_html_entries.get(_rel_ph_gl)
        if _memo_ph_gl is not None and "has_gamelog_drawer" in _memo_ph_gl and "jsonld_identifier" in _memo_ph_gl:
            if _memo_ph_gl.get("has_gamelog_drawer"):
                html_recent_games_persons += 1
                if _memo_ph_gl.get("jsonld_identifier"):
                    html_recent_uids.add(str(_memo_ph_gl["jsonld_identifier"]).strip())
            continue
        _ptxt_gl = _ph.read_text(encoding="utf-8", errors="ignore")
        if "gamelog-drawer" in _ptxt_gl:
            html_recent_games_persons += 1
            _m_gl = re.search(r'"identifier"\s*:\s*"(PERS-[^"]+)"', _ptxt_gl)
            if _m_gl:
                html_recent_uids.add(_m_gl.group(1).strip())
    for _m_uid_gl in sorted(_dated_public_gl_uids):
        if _m_uid_gl.casefold() in html_meta_by_uid and _m_uid_gl not in html_recent_uids:
            _add_violation("INV-16", f"missing_html_gamelog_drawer:{_m_uid_gl}")
    sz_undecided_10y, league_undecided_10y = count_ten_year_undecided_rows(ds.master_rows)
    withheld_implausible_numbers_count = len(getattr(ds, "withheld_anomalies", ()) or ())

    if match_results_final_count >= 20 and len(active_season_gl_uids) < 120:
        _add_violation(
            "INV-16",
            f"adaptive_game_logs_floor_failed:final_matches={match_results_final_count}:players={len(active_season_gl_uids)}<120",
        )

    from .game_stats import compute_match_key_players

    final_matches_with_key_players = 0
    game_dossiers_built = 0
    linked_content_games_count = 0
    _inv_pub_auth = AuthContext("public", "semantic-invariants", "inv", True)
    from .game_stats import build_team_org_resolver as _inv_build_resolver

    _ds_matches = [m for m in (getattr(ds, "match_results", ()) or ()) if isinstance(m, Mapping)]
    _ds_logs = [g for g in (getattr(ds, "game_logs", ()) or ()) if isinstance(g, Mapping) and stat_visible_to_tier(g, "public")]
    _ds_logs_by_gid: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for _g_inv in _ds_logs:
        _gk_inv = str(_g_inv.get("game_id") or "").strip()
        if _gk_inv:
            _ds_logs_by_gid[_gk_inv].append(_g_inv)
    _ds_orgs = getattr(ds, "organizations", ()) or ()
    _ds_resolver = _inv_build_resolver(_ds_orgs)
    _env_content_digest = hashlib.sha256(
        json.dumps(
            [
                str(e.get("envelope_id") or e.get("post_id") or e.get("explicit_game_id") or "")
                for e in (*(getattr(ds, "content_envelopes", ()) or ()), *(getattr(ds, "social_posts", ()) or ()))
                if isinstance(e, Mapping)
            ],
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    _prior_hist_dossiers = (
        (_prior_inv_memo.get("historical_game_dossiers") or {})
        if isinstance(_prior_inv_memo, Mapping)
        and _prior_inv_memo.get("env_content_digest") == _env_content_digest
        else {}
    )
    _new_hist_dossiers: Dict[str, Dict[str, int]] = {}
    for _mr in _ds_matches:
        if str(_mr.get("status") or "").strip().upper() == "FINAL":
            _gid = str(_mr.get("game_id") or "").strip()
            _m_sea = str(_mr.get("season") or "").strip()
            _kp = compute_match_key_players(_mr, _ds_logs_by_gid.get(_gid, ()), organizations=_ds_orgs, resolver=_ds_resolver)
            if _kp.get("home") or _kp.get("away"):
                final_matches_with_key_players += 1
            if _gid and _m_sea and _m_sea in _reusable_hist_seasons and _m_sea in _prior_hist_dossiers:
                continue
            if _gid and hasattr(ds, "tool_get_game_dossier"):
                _dossier = ds.tool_get_game_dossier({"game_id": _gid, "recipient_tier": "public"}, _inv_pub_auth)
                if isinstance(_dossier, Mapping) and _dossier.get("found") is True:
                    game_dossiers_built += 1
                    _has_lc = bool(_dossier.get("linked_content"))
                    if _has_lc:
                        linked_content_games_count += 1
                    if _m_sea and _m_sea != target_ss:
                        _bucket_hd = _new_hist_dossiers.setdefault(_m_sea, {"built": 0, "linked": 0})
                        _bucket_hd["built"] += 1
                        if _has_lc:
                            _bucket_hd["linked"] += 1
    for _hsea in _reusable_hist_seasons:
        _hd_c = _prior_hist_dossiers.get(_hsea)
        if isinstance(_hd_c, Mapping):
            _b_cnt = int(_hd_c.get("built") or 0)
            _l_cnt = int(_hd_c.get("linked") or 0)
            game_dossiers_built += _b_cnt
            linked_content_games_count += _l_cnt
            _new_hist_dossiers[_hsea] = {"built": _b_cnt, "linked": _l_cnt}

    # INV-17: Single-player physical combine metrics & internal_full chunks zero-byte public leak gate
    _inv17_public_tars: List[Path] = []
    _mf_path = shards_dir / "shard_manifest.json"
    if _mf_path.is_file():
        try:
            _mf_doc = json.loads(_mf_path.read_text(encoding="utf-8"))
        except Exception:
            _mf_doc = None
        if isinstance(_mf_doc, Mapping):
            _declared_rels: List[str] = []
            _sc_entry = _mf_doc.get("shared_core")
            if isinstance(_sc_entry, Mapping) and isinstance(_sc_entry.get("path"), str):
                _declared_rels.append(_sc_entry["path"])
            _sh_map = _mf_doc.get("shards")
            if isinstance(_sh_map, Mapping):
                for _cid in sorted(_sh_map):
                    _se = _sh_map[_cid]
                    if isinstance(_se, Mapping) and isinstance(_se.get("path"), str):
                        _declared_rels.append(_se["path"])
            _sroot_res = shards_dir.resolve()
            for _rel in _declared_rels:
                _cand = (shards_dir / _rel).resolve()
                if _cand.name == "internal_overlay.tar.gz":
                    continue
                if _sroot_res not in _cand.parents or not _cand.is_file():
                    _add_violation("INV-17", f"public_archive_missing_or_invalid:{_rel}")
                else:
                    _inv17_public_tars.append(_cand)
            if len(_inv17_public_tars) != len(_declared_rels):
                _add_violation("INV-17", f"public_archive_coverage_mismatch:{len(_inv17_public_tars)}!={len(_declared_rels)}")
    else:
        _inv17_public_tars = sorted(
            p for p in shards_dir.rglob("*.tar.gz")
            if p.is_file() and p.name != "internal_overlay.tar.gz"
        )
    if _inv17_public_tars:
        import tarfile as _tarfile

        _inv17_combine_files = frozenset({"physical_combine_metrics.jsonl", "physical_combine_metrics.json"})
        _inv17_split_jsonl = frozenset({"evidence_chunks.jsonl", "content_envelopes.jsonl", "evidence_corpus.jsonl"})
        _inv17_blocked_ep = frozenset({"INTERNAL_RECORD", "INTERNAL_CLUE", "REVOKED", "DISPUTED_CONFLICT", "RETRACTED"})
        _inv17_pub_urs = frozenset({"PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED"})

        def _inv17_row_leak_reason(_obj: Any, _base: str) -> Optional[str]:
            if not isinstance(_obj, Mapping):
                return "malformed_row"
            if str(_obj.get("visibility") or "").strip().lower() != "public_safe":
                return "non_public_visibility"
            if str(_obj.get("epistemic_status") or "").strip().upper() in _inv17_blocked_ep:
                return "blocked_epistemic_status"
            if _obj.get("public_export_allowed") is False:
                return "explicit_export_denied"
            _rts = _obj.get("rights")
            if isinstance(_rts, Mapping) and _rts.get("public_export_allowed") is False:
                return "rights_export_denied"
            _sd = str(_obj.get("sensitivity_domain") or "").strip().lower()
            if _sd and _sd != "public":
                return "non_public_sensitivity_domain"
            _urs = str(_obj.get("usage_rights_stage") or "").strip().upper()
            if _urs and _urs not in _inv17_pub_urs:
                return "non_public_usage_rights_stage"
            if str(_obj.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-"):
                return "grassroots_uid_leak"
            _puids = _obj.get("person_uids")
            if isinstance(_puids, list) and any(str(u or "").strip().upper().startswith("PERS-GRASS-") for u in _puids):
                return "grassroots_uids_leak"
            if _base == "evidence_corpus.jsonl" and _obj.get("public_export_allowed") is not True:
                return "corpus_not_public_export_allowed"
            if _base == "evidence_chunks.jsonl" and _urs != "PUBLIC_QUOTE_ALLOWED":
                return "chunk_not_public_quote_allowed"
            if _base == "content_envelopes.jsonl":
                _env_ok = (_urs in _inv17_pub_urs) if _urs else (
                    _obj.get("public_export_allowed") is True
                    or (isinstance(_rts, Mapping) and _rts.get("public_export_allowed") is True)
                )
                if not _env_ok:
                    return "envelope_not_public_allowed"
            return None

        _mat_forbidden_keys = frozenset({
            "wingspan_cm", "body_fat_pct", "standing_reach_cm", "internal_combine",
            "physical_combine_metrics", "combine_metrics", "vertical_leap_cm",
            "sprint_3_4_sec", "bench_press_kg", "hand_length_cm", "hand_width_cm",
            "id_card", "national_id", "resident_id", "phone", "mobile_phone", "home_address",
        })
        _mat_forbidden_vis_low = frozenset({
            "internal_full", "internal_only", "restricted_internal", "do_not_export",
            "club_media", "private", "confidential",
        })
        _mat_meta_keys = frozenset({
            "visibility", "usage_rights_stage", "epistemic_status",
            "public_export_allowed", "rights", "sensitivity_domain",
            "person_uid", "person_uids",
        })
        _mat_id_card_re = re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx](?!\d)")

        _mat_vis_check_keys = frozenset({"visibility", "usage_rights_stage", "effective_tier", "sensitivity_domain"})
        _mat_blob_scan_cache: Dict[str, List[Tuple[str, str]]] = {}

        def _fmt_mat_path(parts: List[Any]) -> str:
            out = ["$"]
            for _seg in parts:
                if isinstance(_seg, int):
                    out.append(f"[{_seg}]")
                else:
                    out.append(f".{_seg}")
            return "".join(out)

        def _scan_materialized_blob_once(root_node: Any) -> List[Tuple[str, str]]:
            found: List[Tuple[str, str]] = []
            parts: List[Any] = []

            def _walk(node: Any) -> None:
                if type(node) is dict or isinstance(node, Mapping):
                    for _mk in _mat_meta_keys:
                        if _mk in node:
                            if "visibility" in node:
                                _check_obj: Any = node
                            else:
                                _check_obj = dict(node)
                                _check_obj["visibility"] = "public_safe"
                            _mat_reason = _inv17_row_leak_reason(_check_obj, "materialized_analytics_v1.json")
                            if _mat_reason is not None:
                                _ph = _fmt_mat_path(parts)
                                found.append(("INV-17", f"materialized_analytics_policy_leak:{{tar}}:{_ph}:{_mat_reason}"))
                                if "grassroots" in _mat_reason:
                                    found.append(("INV-18", f"materialized_analytics_policy_leak:{{tar}}:{_ph}:{_mat_reason}"))
                            break
                    for _k, _v in node.items():
                        _ks = _k.strip() if type(_k) is str else str(_k or "").strip()
                        _ks_low = _ks.lower()
                        if _ks_low in _mat_forbidden_keys:
                            found.append(("INV-17", f"materialized_analytics_forbidden_key:{{tar}}:{_fmt_mat_path(parts)}.{_ks}"))
                        if _ks_low in _mat_vis_check_keys:
                            _v_low = _v.strip().lower() if type(_v) is str else str(_v or "").strip().lower()
                            if _v_low in _mat_forbidden_vis_low or (_ks_low == "effective_tier" and _v_low and _v_low != "public"):
                                found.append(("INV-17", f"materialized_analytics_restricted_visibility:{{tar}}:{_fmt_mat_path(parts)}.{_ks}={_v}"))
                        if _v is not None and type(_v) is not float and type(_v) is not bool:
                            parts.append(_ks)
                            _walk(_v)
                            parts.pop()
                elif type(node) is list:
                    for _i, _el in enumerate(node):
                        if _el is not None and type(_el) is not float and type(_el) is not bool:
                            parts.append(_i)
                            _walk(_el)
                            parts.pop()
                elif type(node) is str:
                    _nlen = len(node)
                    if _nlen >= 11 and "-" in node and "PERS-GRASS-" in node.upper():
                        _ph = _fmt_mat_path(parts)
                        found.append(("INV-17", f"materialized_analytics_grassroots_leak:{{tar}}:{_ph}"))
                        found.append(("INV-18", f"materialized_analytics_grassroots_leak:{{tar}}:{_ph}"))
                    if _nlen >= 18 and _mat_id_card_re.search(node):
                        found.append(("INV-18", f"materialized_analytics_id_card_leak:{{tar}}:{_fmt_mat_path(parts)}"))
                elif type(node) is int and (node >= 10**17 or node <= -(10**17)):
                    if _mat_id_card_re.search(str(node)):
                        found.append(("INV-18", f"materialized_analytics_id_card_leak:{{tar}}:{_fmt_mat_path(parts)}"))

            _walk(root_node)
            return found

        for _pub_tar in _inv17_public_tars:
            _members_map = _shared_tar_cache.get(_pub_tar.resolve()) or _shared_tar_cache.get(_pub_tar)
            if _members_map is None:
                _members_map = {}
                with _tarfile.open(_pub_tar, "r:gz") as _pub_tf:
                    for _m in _pub_tf.getmembers():
                        if not _m.isfile():
                            continue
                        _ef = _pub_tf.extractfile(_m)
                        _members_map[_m.name] = _ef.read() if _ef is not None else b""
                _shared_tar_cache[_pub_tar.resolve()] = _members_map
            for _m_name, _raw_blob in _members_map.items():
                _m_base = Path(_m_name).name.lower()
                if _m_base in _inv17_combine_files:
                    _add_violation("INV-17", f"public_archive_combine_file_leak:{_pub_tar.name}:{_m_name}")
                elif _m_base == "materialized_analytics_v1.json":
                    _blob_sha = hashlib.sha256(_raw_blob).hexdigest()
                    _cached_findings = _mat_blob_scan_cache.get(_blob_sha)
                    if _cached_findings is None:
                        try:
                            _mat_parsed = json.loads(_raw_blob.decode("utf-8"))
                        except Exception:
                            _cached_findings = [("INV-17", "materialized_analytics_invalid_json:{tar}")]
                        else:
                            _cached_findings = _scan_materialized_blob_once(_mat_parsed)
                        _mat_blob_scan_cache[_blob_sha] = _cached_findings
                    for _inv_c, _msg_tpl in _cached_findings:
                        _add_violation(_inv_c, _msg_tpl.replace("{tar}", _pub_tar.name, 1))
                elif _m_base in _inv17_split_jsonl:
                    for _lno, _raw_ln in enumerate(_raw_blob.splitlines(), 1):
                        _st = _raw_ln.strip()
                        if not _st:
                            continue
                        try:
                            _row_obj = json.loads(_st.decode("utf-8"))
                        except Exception:
                            _row_obj = None
                        _reason = _inv17_row_leak_reason(_row_obj, _m_base)
                        if _reason is not None:
                            _add_violation("INV-17", f"public_archive_restricted_row_leak:{_pub_tar.name}:{_m_name}:{_lno}:{_reason}")
    _combine_re_cache: Dict[float, re.Pattern[str]] = {}

    def _combine_num_re(val: float) -> re.Pattern[str]:
        cached_pat = _combine_re_cache.get(val)
        if cached_pat is not None:
            return cached_pat
        if val == int(val):
            pat = re.compile(rf"(?<![0-9.]){re.escape(str(int(val)))}(?:\.0+)?(?![0-9.])")
        else:
            s_val = f"{val:g}"
            pat = re.compile(rf"(?<![0-9.]){re.escape(s_val)}0*(?![0-9.])")
        _combine_re_cache[val] = pat
        return pat

    _combine_leak_re = re.compile(r"\b(?:wingspan_cm|body_fat_pct|standing_reach_cm)\b", re.IGNORECASE)
    _combine_vals_by_uid: Dict[str, Set[float]] = defaultdict(set)
    for _rc in getattr(ds, "_raw_physical_combine_metrics", ()) or ():
        if not isinstance(_rc, Mapping):
            continue
        _rc_uid = str(_rc.get("person_uid") or "").strip().upper()
        if not _rc_uid:
            continue
        for _cfk in ("wingspan_cm", "standing_reach_cm", "body_fat_pct"):
            _cfv = _rc.get(_cfk)
            if isinstance(_cfv, (int, float)) and not isinstance(_cfv, bool) and _cfv > 0:
                _s_val = f"{_cfv:g}" if isinstance(_cfv, float) else str(_cfv)
                if "." in _s_val or len(_s_val) >= 3:
                    _combine_vals_by_uid[_rc_uid].add(float(_cfv))

    _public_stat_vals_by_uid: Dict[str, Set[float]] = defaultdict(set)
    for _srow in (*_ds_logs, *(s for s in (getattr(ds, "season_stats", ()) or ()) if isinstance(s, Mapping) and stat_visible_to_tier(s, "public"))):
        _suid = str(_srow.get("person_uid") or "").strip().upper()
        if not _suid:
            continue
        _containers = [_srow]
        if isinstance(_srow.get("metrics"), Mapping):
            _containers.append(_srow["metrics"])
        for _cnt in _containers:
            for _sk, _sv in _cnt.items():
                if _sk not in ("season", "game_id", "person_uid") and isinstance(_sv, (int, float)) and not isinstance(_sv, bool):
                    _public_stat_vals_by_uid[_suid].add(round(float(_sv), 4))
    for _p in ds.persons:
        if isinstance(_p, Mapping) and _p.get("person_uid"):
            _suid = str(_p["person_uid"]).strip().upper()
            for _bk in ("height_cm", "weight_kg"):
                _bv = _p.get(_bk)
                if isinstance(_bv, (int, float)) and not isinstance(_bv, bool):
                    _public_stat_vals_by_uid[_suid].add(round(float(_bv), 4))

    _html_stats_strip_re = re.compile(
        r"<table\b[^>]*>.*?</table>|<section\b[^>]*class=\"[^\"]*\bstats\b[^\"]*\"[^>]*>.*?</section>",
        re.IGNORECASE | re.DOTALL,
    )
    _has_combine_vals = bool(_combine_vals_by_uid)
    for _p_path in sorted((site_dir / "persons").glob("*.html")):
        _rel_p_c = str(_p_path.relative_to(site_dir))
        _memo_p_c = _memo_html_entries.get(_rel_p_c)
        _p_stem_u = _p_path.stem.upper()
        _has_uid_combine = _has_combine_vals and bool(_combine_vals_by_uid.get(_p_stem_u))
        if _memo_p_c is not None and not _has_uid_combine and "has_combine_kw" in _memo_p_c:
            if _memo_p_c.get("has_combine_kw"):
                _add_violation("INV-17", f"public_html_combine_leak:{_p_path.name}")
            continue
        _p_txt = _p_path.read_text(encoding="utf-8", errors="replace")
        if _combine_leak_re.search(_p_txt):
            _add_violation("INV-17", f"public_html_combine_leak:{_p_path.name}")
        _p_txt_non_stats: Optional[str] = None
        _pub_vals = _public_stat_vals_by_uid.get(_p_stem_u, ())
        for _cv in _combine_vals_by_uid.get(_p_stem_u, ()):
            _cv_needle = str(int(_cv)) if _cv == int(_cv) else f"{_cv:g}"
            if _cv_needle not in _p_txt:
                continue
            _scan_txt = _p_txt
            _num_pat = _combine_num_re(_cv)
            if round(_cv, 4) in _pub_vals:
                if _p_txt_non_stats is None:
                    _p_txt_non_stats = _html_stats_strip_re.sub(" ", _p_txt)
                _scan_txt = _p_txt_non_stats
                if re.search(_num_pat.pattern + r"\s*%", _p_txt):
                    _add_violation("INV-17", f"public_html_raw_combine_pct_leak:{_p_path.name}:{_cv:g}")
            if _num_pat.search(_scan_txt):
                _add_violation("INV-17", f"public_html_raw_combine_value_leak:{_p_path.name}:{_cv:g}")
    def _collect_str_values(obj: Any) -> List[str]:
        out_strs: List[str] = []
        if isinstance(obj, str):
            out_strs.append(obj)
        elif isinstance(obj, Mapping):
            for _v in obj.values():
                out_strs.extend(_collect_str_values(_v))
        elif isinstance(obj, (list, tuple)):
            for _it in obj:
                out_strs.extend(_collect_str_values(_it))
        return out_strs

    for _pp in ppv_persons_list:
        _pp_json = json.dumps(_pp, ensure_ascii=False)
        if _pp.get("combine_metrics") or _combine_leak_re.search(_pp_json):
            _add_violation("INV-17", f"ppv_combine_leak:{_pp.get('person_uid')}")
        _pp_u = str(_pp.get("person_uid") or "").strip().upper()
        _pp_cvals = _combine_vals_by_uid.get(_pp_u)
        if not _pp_cvals:
            continue
        _pp_non_stats = {
            _k: _v for _k, _v in _pp.items()
            if _k not in ("season_stats", "career_stats", "game_logs", "recent_games", "deterministic_comparisons")
        }
        _pp_non_stats_json = json.dumps(_pp_non_stats, ensure_ascii=False)
        _pp_stat_notes_txt = "\n".join(
            _s
            for _sk in ("season_stats", "career_stats", "game_logs", "recent_games")
            if _sk in _pp
            for _s in _collect_str_values(_pp.get(_sk))
        )
        _pp_bio_vals = {
            round(float(_pp[_bk]), 4)
            for _bk in ("height_cm", "weight_kg")
            if isinstance(_pp.get(_bk), (int, float)) and not isinstance(_pp.get(_bk), bool)
        }
        for _cv in _pp_cvals:
            if round(_cv, 4) in _pp_bio_vals:
                continue
            _cv_needle = str(int(_cv)) if _cv == int(_cv) else f"{_cv:g}"
            if _cv_needle not in _pp_non_stats_json and (not _pp_stat_notes_txt or _cv_needle not in _pp_stat_notes_txt):
                continue
            _num_pat = _combine_num_re(_cv)
            if _num_pat.search(_pp_non_stats_json) or (_pp_stat_notes_txt and _num_pat.search(_pp_stat_notes_txt)):
                _add_violation("INV-17", f"ppv_raw_combine_value_leak:{_pp.get('person_uid')}:{_cv:g}")
    for _p in ds.persons:
        if isinstance(_p, Mapping) and _p.get("person_uid"):
            _puid = str(_p["person_uid"]).strip()
            _pd_pub = _get_pub_dossier(_puid)
            if _pd_pub.get("combine_metrics"):
                _add_violation("INV-17", f"mcp_public_combine_leak:{_puid}")

    from .evidence_search import tier_can_access_doc

    for _edoc in getattr(ds, "evidence_docs", ()) or ():
        if not isinstance(_edoc, Mapping):
            continue
        _e_vis = str(_edoc.get("visibility") or "").strip().lower()
        _e_urs = str(_edoc.get("usage_rights_stage") or "").strip().upper()
        if _e_vis == "internal_full" and (tier_can_access_doc(_edoc, "public") or tier_can_access_doc(_edoc, "club_media")):
            _add_violation("INV-17", f"internal_full_doc_exposed:{_edoc.get('source_id')}")
        if _e_urs and _e_urs != "PUBLIC_QUOTE_ALLOWED" and (tier_can_access_doc(_edoc, "public") or tier_can_access_doc(_edoc, "club_media")):
            _add_violation("INV-17", f"restricted_usage_rights_exposed:{_edoc.get('source_id')}")

    # INV-18: Unbridged PERS-GRASS-* isolation & MULTI_SPORT expired policy zero over-expiration gate
    _grass_uids: Set[str] = {
        str(_g.get("person_uid") or "").strip()
        for _g in (getattr(ds, "grassroots_registrations_2025", ()) or ())
        if isinstance(_g, Mapping) and str(_g.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-")
    }
    _grass_names: Set[str] = {
        str(_g.get("canonical_name") or "").strip()
        for _g in (getattr(ds, "grassroots_registrations_2025", ()) or ())
        if isinstance(_g, Mapping)
        and str(_g.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-")
        and _g.get("canonical_name")
    }
    _iso_date_re = re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b")
    _grass_uid_text_re = re.compile(r"(?<![A-Za-z0-9_-])PERS-GRASS-[A-Za-z0-9_-]+(?![A-Za-z0-9_-])", re.IGNORECASE)
    _grass_uids_lower = {g.lower() for g in _grass_uids}
    for _p_path in sorted((site_dir / "persons").glob("*.html")):
        _stem_l = _p_path.stem.lower()
        if _stem_l.startswith("pers-grass-") or _stem_l in _grass_uids_lower:
            _add_violation("INV-18", f"grassroots_public_page:{_p_path.name}")
        _rel_p_g = str(_p_path.relative_to(site_dir))
        _memo_p_g = _memo_html_entries.get(_rel_p_g)
        if _memo_p_g is not None and "has_grass_uid" in _memo_p_g:
            if _memo_p_g.get("has_grass_uid"):
                _add_violation("INV-18", f"grassroots_uid_in_public_html:{_p_path.name}")
            continue
        _p_txt = _p_path.read_text(encoding="utf-8", errors="replace")
        if _grass_uid_text_re.search(_p_txt):
            _add_violation("INV-18", f"grassroots_uid_in_public_html:{_p_path.name}")
    for _act_uid in active_by_uid_from_clubs:
        if str(_act_uid).upper().startswith("PERS-GRASS-"):
            _add_violation("INV-18", f"grassroots_in_active_club_roster:{_act_uid}")
    _BIRTHDATE_KEYS = ("birth_date", "birthDate", "dob", "date_of_birth", "dateOfBirth", "birthday")

    def _find_nested_iso_birthdate(obj: Any) -> Optional[str]:
        if isinstance(obj, Mapping):
            for _bdk in _BIRTHDATE_KEYS:
                _bdv = str(obj.get(_bdk) or "").strip()
                if _bdv and _iso_date_re.search(_bdv):
                    return _bdk
            for _v in obj.values():
                _hit = _find_nested_iso_birthdate(_v)
                if _hit:
                    return _hit
        elif isinstance(obj, (list, tuple)):
            for _it in obj:
                _hit = _find_nested_iso_birthdate(_it)
                if _hit:
                    return _hit
        return None

    _ppv_sources: List[tuple[str, Sequence[Mapping[str, Any]]]] = [("ppv", ppv_persons_list)]
    _shards_ppv_path = shards_dir / "public_projection_view.json"
    if _shards_ppv_path.exists() or _shards_ppv_path.is_symlink():
        try:
            if _shards_ppv_path.is_symlink() or not _shards_ppv_path.is_file():
                _add_violation("INV-18", "shards_ppv_invalid_file")
            else:
                _shards_ppv_raw = _shards_ppv_path.read_bytes()
                _shards_ppv_doc = json.loads(_shards_ppv_raw.decode("utf-8"))
                if isinstance(_shards_ppv_doc, Mapping) and isinstance(_shards_ppv_doc.get("persons"), list):
                    _ppv_sources.append(("shards_ppv", _shards_ppv_doc["persons"]))
                    if _shards_ppv_doc != ppv:
                        _add_violation("INV-18", "shards_ppv_diverges_from_root_ppv")
                else:
                    _add_violation("INV-18", "shards_ppv_invalid_schema")
                _manifest_path = shards_dir / "shard_manifest.json"
                if _manifest_path.is_file():
                    _man_doc = json.loads(_manifest_path.read_text(encoding="utf-8"))
                    _ppv_entry = _man_doc.get("public_projection_view") if isinstance(_man_doc, Mapping) else None
                    _expected_sha = str((_ppv_entry or {}).get("sha256") or "").strip().lower() if isinstance(_ppv_entry, Mapping) else ""
                    _actual_sha = hashlib.sha256(_shards_ppv_raw).hexdigest()
                    if not _expected_sha:
                        _add_violation("INV-18", "shards_ppv_orphan_unlisted")
                    elif _actual_sha != _expected_sha:
                        _add_violation("INV-18", "shards_ppv_manifest_sha256_mismatch")
        except Exception:
            _add_violation("INV-18", "shards_ppv_unreadable_or_corrupt")

    _allowed_rel_src = frozenset({"OFFICIAL_ANNOUNCEMENT", "SELF_STATEMENT"})
    for _ppv_tag, _ppv_rows in _ppv_sources:
        for _pp in _ppv_rows:
            if not isinstance(_pp, Mapping):
                continue
            _pp_uid = str(_pp.get("person_uid") or "").strip()
            if _pp_uid in _grass_uids or _pp_uid.upper().startswith("PERS-GRASS-"):
                _hit_bdk = _find_nested_iso_birthdate(_pp)
                if _hit_bdk:
                    _add_violation("INV-18", f"grassroots_exact_birthdate_in_{_ppv_tag}:{_pp_uid}:{_hit_bdk}")
                if _pp.get("social_profiles"):
                    _add_violation("INV-18", f"grassroots_social_in_{_ppv_tag}:{_pp_uid}")
                if _pp.get("relationships"):
                    _add_violation("INV-18", f"grassroots_relationship_in_{_ppv_tag}:{_pp_uid}")
            for _sp in _pp.get("social_profiles") or ():
                if not isinstance(_sp, Mapping):
                    _add_violation("INV-18", f"unauthorized_social_in_{_ppv_tag}:{_pp_uid}")
                    continue
                _sp_status = str(_sp.get("account_status") or "").strip().upper()
                _sp_vis = str(_sp.get("visibility") or "public_safe").strip().lower()
                _sp_rights = str(_sp.get("usage_rights_stage") or "").strip().upper()
                if _sp_status != "HUMAN_VERIFIED" or _sp_vis == "internal_full" or (_sp_rights and _sp_rights != "PUBLIC_QUOTE_ALLOWED"):
                    _add_violation("INV-18", f"unauthorized_social_in_{_ppv_tag}:{_pp_uid}:{_sp_status or 'MISSING'}")
            for _rel in _pp.get("relationships") or ():
                if not isinstance(_rel, Mapping):
                    _add_violation("INV-18", f"unauthorized_relationship_in_{_ppv_tag}:{_pp_uid}")
                    continue
                _rel_vis = str(_rel.get("visibility") or "public_safe").strip().lower()
                _rel_src = str(_rel.get("source_type") or "").strip().upper()
                _rel_sha = str(_rel.get("raw_sha256") or "").strip()
                _rel_q = str(_rel.get("quote_span") or "").strip()
                if (
                    _rel_vis == "internal_full"
                    or _rel_src not in _allowed_rel_src
                    or not re.fullmatch(r"[A-Fa-f0-9]{64}", _rel_sha)
                    or not _rel_q
                ):
                    _add_violation("INV-18", f"unauthorized_relationship_in_{_ppv_tag}:{_pp_uid}")
                _ruid = str(_rel.get("related_person_uid") or "").strip()
                _rname = str(_rel.get("related_person_name") or "").strip()
                if _ruid in _grass_uids or _ruid.upper().startswith("PERS-GRASS-") or (_rname and _rname in _grass_names):
                    _add_violation("INV-18", f"grassroots_relationship_in_{_ppv_tag}:{_pp_uid}:{_ruid or _rname}")
    for _p in ds.persons:
        if isinstance(_p, Mapping) and _p.get("person_uid"):
            _puid = str(_p["person_uid"]).strip()
            _pd_rel = _get_pub_dossier(_puid)
            for _rel in _pd_rel.get("relationships") or ():
                if not isinstance(_rel, Mapping):
                    continue
                _ruid = str(_rel.get("related_person_uid") or "").strip()
                _rname = str(_rel.get("related_person_name") or "").strip()
                if _ruid in _grass_uids or _ruid.upper().startswith("PERS-GRASS-") or (_rname and _rname in _grass_names):
                    _add_violation("INV-18", f"grassroots_relationship_exposed:{_puid}:{_ruid or _rname}")
    for _org in ds.organizations:
        if isinstance(_org, Mapping) and _org.get("organization_id"):
            _cr = ds.tool_get_club_roster({"club": str(_org["organization_id"])}, auth)
            for _le_field in ("ledger_entries", "movement_ledger"):
                _raw_field = _cr.get(_le_field)
                if isinstance(_raw_field, Mapping):
                    _le_items = [
                        _it
                        for _grp in _raw_field.values()
                        if isinstance(_grp, (list, tuple))
                        for _it in _grp
                    ]
                elif isinstance(_raw_field, (list, tuple)):
                    _le_items = list(_raw_field)
                else:
                    _le_items = []
                for _le in _le_items:
                    if not isinstance(_le, Mapping):
                        continue
                    _le_uid = str(_le.get("person_uid") or "").strip()
                    if _le_uid in _grass_uids or _le_uid.upper().startswith("PERS-GRASS-"):
                        _hit_bdk = _find_nested_iso_birthdate(_le)
                        if _hit_bdk:
                            _add_violation("INV-18", f"grassroots_birthdate_in_club_{_le_field}:{_org.get('organization_id')}:{_le_uid}:{_hit_bdk}")
    for _edoc in getattr(ds, "evidence_docs", ()) or ():
        if not isinstance(_edoc, Mapping) or not (tier_can_access_doc(_edoc, "public") or tier_can_access_doc(_edoc, "club_media")):
            continue
        _epuids = [str(u).strip() for u in (_edoc.get("person_uids") or ()) if str(u).strip()]
        _ebody = " ".join([str(_edoc.get("title") or ""), *(str(p) for p in (_edoc.get("paragraphs") or ()))])
        if _grass_uid_text_re.search(_ebody) or any(u in _grass_uids or u.upper().startswith("PERS-GRASS-") for u in _epuids):
            _add_violation("INV-18", f"grassroots_uid_in_public_evidence:{_edoc.get('source_id')}")

    # INV-18 (part 2): MULTI_SPORT expired policy zero over-expiration enforcement
    from .phase2_guardrails import filter_policies_by_domain_and_date

    _obs_date_inv18 = str(
        getattr(ds, "observed_until", None)
        or (getattr(ds, "manifest", None) or {}).get("observed_until")
        or (getattr(ds, "operational_checkpoint", None) or {}).get("observed_until")
        or ""
    ).strip()[:10]
    if not _iso_date_re.fullmatch(_obs_date_inv18):
        _cp_path = root / "staging" / "operational_checkpoint.json"
        if _cp_path.is_file():
            try:
                _cp_obj = json.loads(_cp_path.read_text(encoding="utf-8"))
                if isinstance(_cp_obj, Mapping):
                    _obs_date_inv18 = str(_cp_obj.get("observed_until") or "").strip()[:10]
            except (OSError, ValueError):
                pass
    _rulesets_inv18: List[Mapping[str, Any]] = [
        r for r in (getattr(ds, "rulesets", ()) or ()) if isinstance(r, Mapping)
    ]
    for _rpath in (root / "shards" / "rulesets.jsonl", root / "staging" / "rulesets.jsonl"):
        if _rpath.is_file():
            for _rline in _rpath.read_text(encoding="utf-8", errors="replace").splitlines():
                _rline = _rline.strip()
                if not _rline:
                    continue
                try:
                    _robj = json.loads(_rline)
                    if isinstance(_robj, Mapping):
                        _rulesets_inv18.append(_robj)
                except ValueError:
                    pass
    if _iso_date_re.fullmatch(_obs_date_inv18):
        for _pol in _rulesets_inv18:
            if not isinstance(_pol, Mapping):
                continue
            _doms = {str(d).strip().upper() for d in (_pol.get("applicable_domains") or ()) if str(d).strip()}
            if "MULTI_SPORT" not in _doms:
                continue
            _eff_to = str(_pol.get("effective_to") or "").strip()[:10]
            _pol_status = str(_pol.get("status") or "").strip().upper()
            _pol_id = str(_pol.get("policy_id") or _pol.get("ruleset_id") or _pol.get("title") or "unknown")
            if _iso_date_re.fullmatch(_eff_to) and _eff_to < _obs_date_inv18:
                if _pol_status == "ACTIVE" or _pol.get("is_active") is True:
                    _add_violation("INV-18", f"multisport_expired_policy_active:{_pol_id}:{_eff_to}<{_obs_date_inv18}")
        for _fpol in filter_policies_by_domain_and_date(
            _rulesets_inv18,
            applicable_domain="MULTI_SPORT",
            active_on_date=_obs_date_inv18,
        ):
            _feff_to = str(_fpol.get("effective_to") or "").strip()[:10]
            if _iso_date_re.fullmatch(_feff_to) and _feff_to < _obs_date_inv18:
                _fpid = str(_fpol.get("policy_id") or _fpol.get("ruleset_id") or "unknown")
                _add_violation("INV-18", f"multisport_expired_policy_filtered_in:{_fpid}:{_feff_to}<{_obs_date_inv18}")

    counter_metrics: Dict[str, int] = {
        "ppv_persons_count": len(ppv_persons_list),
        "html_persons_count": len(person_htmls),
        "valid_person_org_season_triples": len(valid_triples),
        "veteran_tenure_span_years": veteran_tenure_span_years,
        "active_20_clubs_registered_total": len(active_by_uid_from_clubs),
        "total_club_hyperlinks": total_club_hyperlinks,
        "coach_discrepancy_count": coach_discrepancy_count,
        "overseas_tenures_count": overseas_tenures_count,
        "coach_discrepancy_and_overseas_total": coach_discrepancy_count + overseas_tenures_count,
        "pages_with_lead_stats_summary": pages_with_lead_stats_summary,
        "html_career_stats_persons": html_career_stats_persons,
        "mcp_sharded_career_stats_persons": mcp_sharded_career_stats_persons,
        "unique_evidence_urls_total": len(unique_evidence_urls),
        "pre2025_bound_registration_rows": pre2025_bound_registration_rows,
        "bio_positions_count": bio_positions_count,
        "bio_int_heights_count": bio_int_heights_count,
        "broken_links_total": broken_links_total,
        "enabled_invariants": len(invariants),
        "html_recent_games_persons": html_recent_games_persons,
        "mcp_public_game_logs_persons": len(mcp_public_gl_uids),
        "match_results_final_count": match_results_final_count,
        "final_matches_with_key_players": final_matches_with_key_players,
        "game_dossiers_built": game_dossiers_built,
        "linked_content_games_count": linked_content_games_count,
        "active_season_players_with_game_logs": len(active_season_gl_uids),
        "withheld_implausible_numbers_count": withheld_implausible_numbers_count,
        "shenzhen_ten_year_undecided_rows": sz_undecided_10y,
        "league_ten_year_undecided_rows": league_undecided_10y,
    }

    counter_lock_failures: List[str] = []
    explainable_ratchet_ledger: Dict[str, Dict[str, Any]] = {}
    if broken_links_total > 0:
        counter_lock_failures.append(f"broken_links_total:{broken_links_total}>0")
    if counter_baselines:
        current_person_uids = {
            str(p.get("person_uid") or "").strip()
            for p in ds.persons
            if isinstance(p, Mapping) and p.get("person_uid")
        }
        current_org_ids = {
            str(o.get("organization_id") or "").strip()
            for o in ds.organizations
            if isinstance(o, Mapping) and o.get("organization_id")
        }
        current_stat_uids = {
            str(s.get("person_uid") or "").strip()
            for s in (getattr(ds, "season_stats", ()) or ())
            if isinstance(s, Mapping) and stat_visible_to_tier(s, "public") and s.get("person_uid")
        }
        resolved_prior_person_orgs: Dict[str, Set[str]] = {
            str(uid).strip(): set(orgs)
            for uid, orgs in (prior_person_orgs or {}).items()
            if str(uid).strip()
        }
        for uid in prior_person_uids or ():
            resolved_prior_person_orgs.setdefault(str(uid).strip(), set())
        resolved_prior_stat_orgs: Dict[str, Set[str]] = {
            str(uid).strip(): set(orgs)
            for uid, orgs in (prior_stat_orgs or {}).items()
            if str(uid).strip()
        }
        current_overseas_ids: Set[str] = {
            str(_ot.get("person_uid") or _ot.get("record_id") or "").strip()
            for _ot in ds.overseas_tenures
            if isinstance(_ot, Mapping) and (_ot.get("person_uid") or _ot.get("record_id"))
        }
        prev_overseas_ids: Set[str] = set()
        current_bound_master_keys: Set[str] = {
            str(_mr.get("record_key") or "").strip()
            for _mr in ds.master_rows
            if isinstance(_mr, Mapping)
            and re.match(r"^(\d{4})-", str(_mr.get("season") or "").strip())
            and 2017 <= int(str(_mr.get("season") or "")[:4]) <= 2024
            and str(_mr.get("person_uid") or "").strip().startswith("PERS-")
            and str(_mr.get("record_key") or "").strip()
        }
        prev_bound_master_keys: Set[str] = set()
        if prior_dir is not None:
            prior_path = Path(prior_dir)
            prior_ppv_path = prior_path / "published_projection_view.json"
            if prior_ppv_path.is_file():
                try:
                    prior_ppv = json.loads(prior_ppv_path.read_text(encoding="utf-8"))
                    for pp in (prior_ppv.get("persons") or ()) if isinstance(prior_ppv, Mapping) else ():
                        if isinstance(pp, Mapping) and pp.get("person_uid"):
                            uid_p = str(pp["person_uid"]).strip()
                            p_orgs = resolved_prior_person_orgs.setdefault(uid_p, set())
                            for fk in ("organization_id", "primary_organization_id"):
                                if pp.get(fk):
                                    p_orgs.add(str(pp[fk]).strip())
                            for t in pp.get("role_tenures") or ():
                                if isinstance(t, Mapping) and t.get("organization_id"):
                                    p_orgs.add(str(t["organization_id"]).strip())
                except (OSError, ValueError):
                    pass
            prior_shards_dir = prior_path / "shards"
            _need_prev_ds = (
                any(
                    isinstance(min_val, int) and counter_metrics.get(k, 0) < min_val
                    for k, min_val in counter_baselines.items()
                )
                or bool(revocations or deletions or unmerge_rows or registration_transitions or blocked_unmerge_targets)
            )
            if _need_prev_ds and (prior_shards_dir / "shard_manifest.json").is_file():
                try:
                    prev_ds = KnowledgeDataset.from_sharded_dir(prior_shards_dir)
                    for pp in prev_ds.persons:
                        if isinstance(pp, Mapping) and pp.get("person_uid"):
                            uid_p = str(pp["person_uid"]).strip()
                            p_orgs = resolved_prior_person_orgs.setdefault(uid_p, set())
                            for t in pp.get("role_tenures") or ():
                                if isinstance(t, Mapping) and t.get("organization_id"):
                                    p_orgs.add(str(t["organization_id"]).strip())
                    for ps in (getattr(prev_ds, "season_stats", ()) or ()):
                        if isinstance(ps, Mapping) and stat_visible_to_tier(ps, "public") and ps.get("person_uid"):
                            st_uid = str(ps["person_uid"]).strip()
                            s_orgs = resolved_prior_stat_orgs.setdefault(st_uid, set())
                            if ps.get("organization_id"):
                                s_orgs.add(str(ps["organization_id"]).strip())
                    for pot in prev_ds.overseas_tenures:
                        if isinstance(pot, Mapping) and (pot.get("person_uid") or pot.get("record_id")):
                            prev_overseas_ids.add(str(pot.get("person_uid") or pot.get("record_id") or "").strip())
                    for pmr in prev_ds.master_rows:
                        if not isinstance(pmr, Mapping):
                            continue
                        pms = str(pmr.get("season") or "").strip()
                        pm_yr = re.match(r"^(\d{4})-", pms)
                        if pm_yr and 2017 <= int(pm_yr.group(1)) <= 2024:
                            if str(pmr.get("person_uid") or "").strip().startswith("PERS-"):
                                rk = str(pmr.get("record_key") or "").strip()
                                if rk:
                                    prev_bound_master_keys.add(rk)
                except (OSError, ValueError):
                    pass
        removed_person_uids = set(resolved_prior_person_orgs) - current_person_uids
        removed_stat_uids = set(resolved_prior_stat_orgs) - current_stat_uids
        removed_bound_targets = (
            set(blocked_unmerge_targets or ())
            | (prev_bound_master_keys - current_bound_master_keys)
        ) - current_bound_master_keys
        removed_overseas_ids = prev_overseas_ids - current_overseas_ids
        for k, min_val in counter_baselines.items():
            if not isinstance(min_val, int):
                continue
            actual = counter_metrics.get(k, 0)
            reasons = _verified_reduction_reasons(
                k,
                revocations,
                deletions,
                unmerge_rows,
                registration_transitions,
                current_person_uids=current_person_uids,
                current_org_ids=current_org_ids,
                current_stat_uids=current_stat_uids,
                removed_person_uids=removed_person_uids,
                prior_person_orgs=resolved_prior_person_orgs,
                removed_stat_uids=removed_stat_uids,
                prior_stat_orgs=resolved_prior_stat_orgs,
                removed_bound_targets=removed_bound_targets,
                removed_overseas_ids=removed_overseas_ids,
            )
            verified_reduction_count = len(reasons)
            effective_total = actual + verified_reduction_count
            metric_passed = effective_total >= min_val
            explainable_ratchet_ledger[k] = {
                "actual": actual,
                "verified_reduction_count": verified_reduction_count,
                "effective_total": effective_total,
                "baseline_floor": min_val,
                "passed": metric_passed,
                "reduction_reasons": reasons,
            }
            if not metric_passed:
                counter_lock_failures.append(
                    f"{k}:{actual}+{verified_reduction_count}<{min_val}"
                )

    total_violations = sum(b["violations"] for b in invariants.values())
    passed = total_violations == 0 and not counter_lock_failures
    _memo_reused_hist = len(_reusable_hist_seasons)
    _cp_inv = getattr(ds, "operational_checkpoint", None)
    _rel_id_inv = str(_cp_inv.get("release_id") or "") if isinstance(_cp_inv, Mapping) else ""
    if passed:
        save_invariant_memo(
            root,
            engine_version=_inv_pkg_ver,
            passed=passed,
            total_violations=total_violations,
            html_entries=_memo_html_entries,
            historical_season_digests=_hist_digests,
            release_id=_rel_id_inv,
            extra_sections={
                "env_content_digest": _env_content_digest,
                "historical_game_dossiers": _new_hist_dossiers,
            },
        )
    report: Dict[str, Any] = {
        "schema": INVARIANT_REPORT_SCHEMA,
        "passed": passed,
        "total_violations": total_violations,
        "invariants": invariants,
        "counter_metrics": counter_metrics,
        "counter_lock_failures": counter_lock_failures,
        "explainable_ratchet_ledger": explainable_ratchet_ledger,
        "invariant_memo_used": bool(_prior_inv_memo is not None and (_memo_reused_html_pages > 0 or _memo_reused_hist > 0)),
        "invariant_memo_reused_html_pages": _memo_reused_html_pages,
        "invariant_memo_reused_historical_seasons": _memo_reused_hist,
        "invariant_memo_skipped_historical_rows": _memo_skipped_historical_rows,
    }
    report_path = root / "semantic_invariant_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if fail_closed and not passed:
        failed_invs = [k for k, v in invariants.items() if v["violations"] > 0]
        sample_msgs = [s for k in failed_invs for s in (invariants[k].get("samples") or ())][:5]
        raise ValueError(
            f"SEMANTIC_INVARIANT_GATE_FAILED:violations={total_violations}:failed={failed_invs}:counter_failures={counter_lock_failures}:samples={sample_msgs}"
        )
    return report
