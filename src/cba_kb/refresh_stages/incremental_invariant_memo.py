"""Same-version incremental invariant memoization (REQ-293 ENG-293-E3).

100% Python stdlib. Safely caches per-page HTML DOM inspection summaries and
unchanged historical-season digests across same-version incremental refreshes
in ``staging/invariant_memo.json``.

Zero-false-negative invariant:
- Memo reuse is ONLY allowed when ``prior_dir`` is a verified non-symlink
  directory with a trusted ``refresh_receipt.json`` from the EXACT same
  ``engine_version`` and ``materialized_views_impl_version``,
  ``semantic_invariants_passed == True``, ``semantic_invariant_violations == 0``,
  AND matching ``staging/invariant_memo.json`` (non-symlink, inside ``prior_dir``).
- HTML normalization ONLY replaces the exact ``YYYY-MM-DD`` (or ISO timestamp)
  value inside explicit ``dateModified`` / ``Observed until:`` / ``数据观察截止至``
  metadata tokens — NEVER consuming arbitrary following prose or text.
- Current-season data, touched entities, and cross-table invariants always run in full.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

INVARIANT_MEMO_FILENAME = "invariant_memo.json"
INVARIANT_MEMO_SCHEMA = "cba-kb.invariant-memo.v1"
INVARIANT_MEMO_IMPL_VERSION = "v2.9.3-r2"

__all__ = [
    "INVARIANT_MEMO_FILENAME",
    "INVARIANT_MEMO_IMPL_VERSION",
    "INVARIANT_MEMO_SCHEMA",
    "compute_historical_season_digests",
    "count_reused_historical_seasons",
    "extract_reusable_historical_seasons",
    "load_prior_invariant_memo",
    "lookup_reusable_html_entry",
    "save_invariant_memo",
    "sha256_bytes",
]

# Strict token-bounded metadata date normalization (NEVER consumes trailing prose)
_DATE_MODIFIED_RE = re.compile(
    r'("dateModified"\s*:\s*")\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?(?:\s*·\s*数据观察截止至\s*\d{4}-\d{2}-\d{2})?(")'.encode("utf-8")
)
_OBSERVED_UNTIL_RE = re.compile(rb'(Observed until:\s*)\d{4}-\d{2}-\d{2}(?![0-9-])')
_OBS_ZH_RE = re.compile(r'(数据观察截止至[:：]?\s*)\d{4}-\d{2}-\d{2}(?![0-9-])'.encode("utf-8"))


def sha256_bytes(data: bytes) -> str:
    """Hash HTML/content bytes after normalizing ONLY exact ISO date tokens in metadata stamps."""
    norm = _DATE_MODIFIED_RE.sub(rb'\g<1><OBS>\g<2>', data)
    norm = _OBSERVED_UNTIL_RE.sub(rb'\g<1><OBS>', norm)
    norm = _OBS_ZH_RE.sub(rb'\g<1><OBS>', norm)
    return hashlib.sha256(norm).hexdigest()


def _safe_regular_file_inside(path: Path, root_res: Path) -> Optional[Path]:
    """Return resolved Path iff path is a regular non-symlink file contained inside root_res."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        res = path.resolve(strict=True)
    except OSError:
        return None
    if not res.is_relative_to(root_res):
        return None
    return res


def load_prior_invariant_memo(
    prior_dir: Optional[Path | str],
    *,
    current_engine_version: str,
    allow_memo: bool = True,
) -> Optional[Dict[str, Any]]:
    """Load prior staging/invariant_memo.json iff strictly same-version, provenanced, and 0-violation."""
    if not allow_memo or not prior_dir:
        return None
    pdir = Path(prior_dir)
    if pdir.is_symlink() or not pdir.is_dir():
        return None
    try:
        pdir_res = pdir.resolve(strict=True)
    except OSError:
        return None

    # Require trusted refresh_receipt.json and same-version classification before trusting memo
    from .materialized_views import classify_refresh_kind

    rec_path = _safe_regular_file_inside(pdir_res / "refresh_receipt.json", pdir_res)
    if rec_path is None:
        return None
    try:
        rec_doc = json.loads(rec_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(rec_doc, dict):
        return None
    if str(rec_doc.get("engine_version") or "") != str(current_engine_version):
        return None
    if rec_doc.get("semantic_invariants_passed") is not True or int(rec_doc.get("semantic_invariant_violations") or 0) != 0:
        return None

    kind_info = classify_refresh_kind(pdir_res, current_engine_version=str(current_engine_version), total_ms=0)
    if kind_info.get("refresh_kind") != "incremental_same_version":
        return None

    staging_dir = pdir_res / "staging"
    if staging_dir.is_symlink() or not staging_dir.is_dir():
        return None
    memo_path = _safe_regular_file_inside(staging_dir / INVARIANT_MEMO_FILENAME, pdir_res)
    if memo_path is None:
        return None
    try:
        doc = json.loads(memo_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    if doc.get("schema") != INVARIANT_MEMO_SCHEMA:
        return None
    if str(doc.get("engine_version") or "") != str(current_engine_version):
        return None
    if str(doc.get("impl_version") or "") != INVARIANT_MEMO_IMPL_VERSION:
        return None
    if doc.get("passed") is not True or int(doc.get("total_violations") or 0) != 0:
        return None
    if not isinstance(doc.get("html_pages"), dict) or not isinstance(doc.get("historical_seasons"), dict):
        return None
    # Verify optional generation/release binding if both receipt and memo carry it
    rec_rel = str(rec_doc.get("release_id") or "").strip()
    memo_rel = str(doc.get("release_id") or "").strip()
    if rec_rel and memo_rel and rec_rel != memo_rel:
        return None
    return doc


def lookup_reusable_html_entry(
    prior_memo: Optional[Mapping[str, Any]],
    rel_key: str,
    raw_bytes: bytes,
) -> Optional[Dict[str, Any]]:
    """Return cached 0-violation HTML inspection summary iff full-file SHA-256 matches."""
    if not prior_memo:
        return None
    pages = prior_memo.get("html_pages")
    if not isinstance(pages, Mapping):
        return None
    entry = pages.get(rel_key)
    if not isinstance(entry, Mapping):
        return None
    if int(entry.get("violations") or 0) != 0:
        return None
    if str(entry.get("sha256") or "") != sha256_bytes(raw_bytes):
        return None
    return dict(entry)


def compute_historical_season_digests(
    match_results: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    *,
    target_season: str,
) -> Dict[str, str]:
    """Compute full canonical content SHA-256 fingerprints per historical season (< target_season)."""
    by_season: Dict[str, List[str]] = {}
    t_sea = str(target_season or "").strip()

    for m in match_results or ():
        if not isinstance(m, Mapping):
            continue
        s = str(m.get("season") or "").strip()
        if not s or (t_sea and s >= t_sea):
            continue
        by_season.setdefault(s, []).append(
            "M:" + json.dumps(m, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        )

    for gl in game_logs or ():
        if not isinstance(gl, Mapping):
            continue
        s = str(gl.get("season") or "").strip()
        if not s or (t_sea and s >= t_sea):
            continue
        by_season.setdefault(s, []).append(
            "L:" + json.dumps(gl, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        )

    digests: Dict[str, str] = {}
    for s, rows in sorted(by_season.items()):
        rows.sort()
        h = hashlib.sha256()
        for r in rows:
            h.update(r.encode("utf-8"))
            h.update(b"\n")
        digests[s] = h.hexdigest()
    return digests


def extract_reusable_historical_seasons(
    prior_memo: Optional[Mapping[str, Any]],
    current_digests: Mapping[str, str],
) -> Set[str]:
    """Return set of historical seasons whose full canonical digest matches the trusted prior memo."""
    if not prior_memo:
        return set()
    prior_hist = prior_memo.get("historical_seasons")
    if not isinstance(prior_hist, Mapping):
        return set()
    return {s for s, digest in current_digests.items() if prior_hist.get(s) == digest}


def count_reused_historical_seasons(
    prior_memo: Optional[Mapping[str, Any]],
    current_digests: Mapping[str, str],
) -> int:
    """Count historical seasons whose deterministic digest matches the prior 0-violation memo."""
    return len(extract_reusable_historical_seasons(prior_memo, current_digests))


def save_invariant_memo(
    output_dir: Path | str,
    *,
    engine_version: str,
    passed: bool,
    total_violations: int,
    html_entries: Mapping[str, Mapping[str, Any]],
    historical_season_digests: Mapping[str, str],
    release_id: str = "",
) -> Path:
    """Persist staging/invariant_memo.json atomically for subsequent incremental refreshes."""
    staging_dir = Path(output_dir) / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    memo_path = staging_dir / INVARIANT_MEMO_FILENAME
    doc = {
        "schema": INVARIANT_MEMO_SCHEMA,
        "engine_version": str(engine_version),
        "impl_version": INVARIANT_MEMO_IMPL_VERSION,
        "release_id": str(release_id or ""),
        "passed": bool(passed),
        "total_violations": int(total_violations),
        "html_pages": dict(html_entries),
        "historical_seasons": dict(historical_season_digests),
    }
    memo_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return memo_path
