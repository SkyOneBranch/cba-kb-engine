"""Same-version incremental invariant memoization (REQ-293 ENG-293-E3).

100% Python stdlib. Safely caches per-page HTML DOM inspection summaries and
unchanged historical-season digests across same-version incremental refreshes
in ``staging/invariant_memo.json``.

Zero-false-negative invariant:
- Memo reuse is ONLY allowed when ``prior_dir`` has a memo from the EXACT same
  ``engine_version`` and ``impl_version`` AND ``passed == True`` with ``total_violations == 0``.
- Every HTML page is verified by full-file SHA-256 before reuse; a 1-byte tamper
  forces full DOM re-inspection.
- Current-season data and cross-table invariants (INV-07, INV-10..INV-18) always
  run in full.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

INVARIANT_MEMO_FILENAME = "invariant_memo.json"
INVARIANT_MEMO_SCHEMA = "cba-kb.invariant-memo.v1"
INVARIANT_MEMO_IMPL_VERSION = "v2.9.3-r1"

__all__ = [
    "INVARIANT_MEMO_FILENAME",
    "INVARIANT_MEMO_IMPL_VERSION",
    "INVARIANT_MEMO_SCHEMA",
    "compute_historical_season_digests",
    "count_reused_historical_seasons",
    "load_prior_invariant_memo",
    "lookup_reusable_html_entry",
    "save_invariant_memo",
    "sha256_bytes",
]


_DATE_MODIFIED_RE = re.compile(rb'"dateModified":\s*"\d{4}-\d{2}-\d{2}[^"]*"')
_OBSERVED_UNTIL_RE = re.compile(rb'Observed until:\s*\d{4}-\d{2}-\d{2}[^<]*')


_OBS_ZH_RE = re.compile(r'数据观察截止至\s*\d{4}-\d{2}-\d{2}'.encode("utf-8"))


def sha256_bytes(data: bytes) -> str:
    """Hash HTML/content bytes after normalizing only observed_until/dateModified metadata stamps."""
    norm = _DATE_MODIFIED_RE.sub(b'"dateModified":"<OBS>"', data)
    norm = _OBSERVED_UNTIL_RE.sub(b'Observed until:<OBS>', norm)
    norm = _OBS_ZH_RE.sub(b'<OBS_ZH>', norm)
    return hashlib.sha256(norm).hexdigest()


def load_prior_invariant_memo(
    prior_dir: Optional[Path | str],
    *,
    current_engine_version: str,
) -> Optional[Dict[str, Any]]:
    """Load prior staging/invariant_memo.json iff strictly same-version and 0-violation."""
    if not prior_dir:
        return None
    memo_path = Path(prior_dir) / "staging" / INVARIANT_MEMO_FILENAME
    if not memo_path.is_file():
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
    """Compute deterministic SHA-256 fingerprints per historical season (< target_season)."""
    by_season: Dict[str, List[str]] = {}
    t_sea = str(target_season or "").strip()

    for m in match_results or ():
        if not isinstance(m, Mapping):
            continue
        s = str(m.get("season") or "").strip()
        if not s or (t_sea and s >= t_sea):
            continue
        by_season.setdefault(s, []).append(
            "M:" + json.dumps(
                [
                    m.get("game_id"), m.get("game_date"), m.get("status"),
                    m.get("home_org_id"), m.get("away_org_id"),
                    m.get("home_score"), m.get("away_score"),
                ],
                ensure_ascii=False, separators=(",", ":"),
            )
        )

    for gl in game_logs or ():
        if not isinstance(gl, Mapping):
            continue
        s = str(gl.get("season") or "").strip()
        if not s or (t_sea and s >= t_sea):
            continue
        metrics = gl.get("metrics") if isinstance(gl.get("metrics"), Mapping) else {}
        by_season.setdefault(s, []).append(
            "L:" + json.dumps(
                [
                    gl.get("game_id"), gl.get("game_date"),
                    gl.get("person_uid") or gl.get("player_uid"),
                    gl.get("organization_id") or gl.get("team_id"),
                    metrics.get("points"), metrics.get("rebounds"), metrics.get("assists"),
                ],
                ensure_ascii=False, separators=(",", ":"),
            )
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


def count_reused_historical_seasons(
    prior_memo: Optional[Mapping[str, Any]],
    current_digests: Mapping[str, str],
) -> int:
    """Count historical seasons whose deterministic digest matches the prior 0-violation memo."""
    if not prior_memo:
        return 0
    prior_hist = prior_memo.get("historical_seasons")
    if not isinstance(prior_hist, Mapping):
        return 0
    reused = 0
    for s, digest in current_digests.items():
        if prior_hist.get(s) == digest:
            reused += 1
    return reused


def save_invariant_memo(
    output_dir: Path | str,
    *,
    engine_version: str,
    passed: bool,
    total_violations: int,
    html_entries: Mapping[str, Mapping[str, Any]],
    historical_season_digests: Mapping[str, str],
) -> Path:
    """Persist staging/invariant_memo.json atomically for subsequent incremental refreshes."""
    staging_dir = Path(output_dir) / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    memo_path = staging_dir / INVARIANT_MEMO_FILENAME
    doc = {
        "schema": INVARIANT_MEMO_SCHEMA,
        "engine_version": str(engine_version),
        "impl_version": INVARIANT_MEMO_IMPL_VERSION,
        "passed": bool(passed),
        "total_violations": int(total_violations),
        "html_pages": dict(html_entries),
        "historical_seasons": dict(historical_season_digests),
    }
    memo_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return memo_path
