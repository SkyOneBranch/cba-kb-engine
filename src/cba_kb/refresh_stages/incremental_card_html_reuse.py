"""Safe same-version person HTML reuse with atomic observation stamp refresh (REQ-294 ENG-294-E2).

100% Python stdlib. Separates volatile ``observed_until`` / ``freshness_notice``
metadata stamps from semantic card inputs so untouched player pages (typically
490+ out of 537 players on a 1-2 game matchnight) can be safely reused across
``observed_until`` advances without full HTML re-rendering.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

PERSON_HTML_REUSE_FILENAME = "person_html_reuse_index.json"
PERSON_HTML_REUSE_SCHEMA = "cba-kb.person-html-reuse.v1"
PERSON_HTML_REUSE_IMPL_VERSION = "v2.9.4"

__all__ = [
    "PERSON_HTML_REUSE_FILENAME",
    "PERSON_HTML_REUSE_IMPL_VERSION",
    "PERSON_HTML_REUSE_SCHEMA",
    "build_site_entities_digest",
    "collect_reusable_person_html_with_stamp_refresh",
    "compute_person_html_content_hash",
    "compute_stamp_invariant_html_sha256",
    "load_prior_html_reuse_index",
    "rewrite_html_observation_stamps",
    "save_html_reuse_index",
]

_JSONLD_DATE_MOD_RE = re.compile(
    r'("dateModified"\s*:\s*")\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?(\s*·\s*数据观察截止至\s*\d{4}-\d{2}-\d{2})?(")'
)
_OBS_UNTIL_RE = re.compile(r"(Observed until:\s*)\d{4}-\d{2}-\d{2}(?![0-9-])")
_OBS_ZH_RE = re.compile(r"(数据观察截止至[:：]?\s*)\d{4}-\d{2}-\d{2}(?![0-9-])")
_MD_OBS_RE = re.compile(r"(数据观察截止至[:：]?\s*)\d{4}-\d{2}-\d{2}(?![0-9-])")
_AVAIL_SECTION_RE = re.compile(r'<section class="availability-status">.*?</section>', re.DOTALL)
_AVAIL_DAYS_LI_RE = re.compile(
    r'(<li data-field="days_since_last_game" data-is-null="false" data-value=")\d+("><strong>距最近出场自然日</strong>：)\d+( 天</li>)'
)
_AVAIL_ROLL_LI_RE = re.compile(
    r'(<li data-field="rolling_window_(?:start|end)_date" data-is-null="false" data-value=")\d{4}-\d{2}-\d{2}("><strong>近期滚动窗口(?:起始|截止)日</strong>：)\d{4}-\d{2}-\d{2}(</li>)'
)


def _norm_key(val: Any) -> str:
    return str(val or "").strip().casefold()


def _safe_regular_file_inside(path: Path, root_res: Path) -> Optional[Path]:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        res = path.resolve(strict=True)
    except OSError:
        return None
    if not res.is_relative_to(root_res):
        return None
    return res


def build_site_entities_digest(
    *,
    persons: Sequence[Mapping[str, Any]],
    clubs: Sequence[Mapping[str, Any]],
    local_archive_viewer: bool = True,
    club_season_standings: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Digest of site-wide entity names/links excluding volatile observed_until/freshness_notice."""
    payload = {
        "impl": PERSON_HTML_REUSE_IMPL_VERSION,
        "local_archive_viewer": bool(local_archive_viewer),
        "persons": sorted(
            (str(p.get("person_uid") or "").strip(), str(p.get("canonical_name") or "").strip())
            for p in (persons or ())
            if isinstance(p, Mapping) and p.get("person_uid")
        ),
        "clubs": sorted(
            (
                str(c.get("organization_id") or "").strip(),
                str(c.get("canonical_name") or "").strip(),
                str(c.get("short_name") or "").strip(),
            )
            for c in (clubs or ())
            if isinstance(c, Mapping) and c.get("organization_id")
        ),
        "season_team_names": sorted(
            (
                str(sr.get("organization_id") or "").strip(),
                str(sr.get("season") or "").strip(),
                str(sr.get("season_team_name") or sr.get("team_name") or "").strip(),
                str(sr.get("canonical_club_name") or "").strip(),
            )
            for sr in (club_season_standings or ())
            if isinstance(sr, Mapping) and sr.get("organization_id")
        ),
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _normalize_card_markdown(card_markdown: str) -> str:
    return _MD_OBS_RE.sub(r"\g<1><OBS>", str(card_markdown or ""))


def compute_person_html_content_hash(
    person_uid: str,
    *,
    person_record: Optional[Mapping[str, Any]],
    bio_profile: Optional[Mapping[str, Any]],
    prebuckets: Mapping[str, Any],
    target_season: str,
    site_entities_digest: str,
    card_markdown: str = "",
    card_citations: Optional[Sequence[Any]] = None,
    availability_status: Optional[Mapping[str, Any]] = None,
    annotated_injury_events: Optional[Sequence[Mapping[str, Any]]] = None,
    person_notices: Optional[Sequence[Mapping[str, Any]]] = None,
    active_club_roster_digest: str = "",
) -> str:
    """Compute observation-date-invariant SHA-256 fingerprint for safe person HTML reuse."""
    from ..identity_links import jsonl_bytes

    payload = {
        "impl": PERSON_HTML_REUSE_IMPL_VERSION,
        "person_uid": person_uid,
        "target_season": target_season,
        "site_entities_digest": site_entities_digest,
        "active_club_roster_digest": active_club_roster_digest,
        "card_markdown_sha256": hashlib.sha256(_normalize_card_markdown(card_markdown).encode("utf-8")).hexdigest(),
        "card_citations_sha256": hashlib.sha256(
            json.dumps(list(card_citations or ()), ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest(),
        "person": person_record or {},
        "bio": bio_profile or {},
        "master": prebuckets.get("master_by_uid", {}).get(person_uid, []),
        "foreign": prebuckets.get("foreign_by_uid", {}).get(person_uid, []),
        "games": prebuckets.get("games_by_uid", {}).get(person_uid, []),
        "stats": prebuckets.get("stats_by_uid", {}).get(person_uid)
        or prebuckets.get("stats_by_name", {}).get(_norm_key((person_record or {}).get("canonical_name")), []),
        "stories": prebuckets.get("stories_by_uid", {}).get(person_uid, []),
        "social": prebuckets.get("social_by_uid", {}).get(person_uid, []),
        "anomalies": prebuckets.get("anomalies_by_uid", {}).get(person_uid, []),
        "external_entity_ids": prebuckets.get("ext_ids_by_uid", {}).get(person_uid, {}),
        "roster_change_events": prebuckets.get("rce_by_uid", {}).get(person_uid, []),
        "injury_events": list(annotated_injury_events) if annotated_injury_events is not None else prebuckets.get("inj_by_uid", {}).get(person_uid, []),
        "has_availability_status": bool(availability_status),
        "person_notices_sha256": hashlib.sha256(jsonl_bytes(list(person_notices or ()))).hexdigest(),
        "resolver_decisions": prebuckets.get("decisions_by_uid", {}).get(person_uid, []),
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def compute_stamp_invariant_html_sha256(raw_bytes: bytes) -> str:
    """Compute SHA-256 of HTML with volatile observation-date stamps normalized out."""
    text = raw_bytes.decode("utf-8", errors="replace")
    norm = _JSONLD_DATE_MOD_RE.sub(r"\g<1><OBS_DATE>\g<3>", text)
    norm = _OBS_UNTIL_RE.sub(r"\g<1><OBS_DATE>", norm)
    norm = _OBS_ZH_RE.sub(r"\g<1><OBS_DATE>", norm)
    norm = _AVAIL_DAYS_LI_RE.sub(r"\g<1><D>\g<2><D>\g<3>", norm)
    norm = _AVAIL_ROLL_LI_RE.sub(r"\g<1><OBS_DATE>\g<2><OBS_DATE>\g<3>", norm)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def rewrite_html_observation_stamps(
    raw_html: str,
    *,
    observed_until: str,
    freshness_notice: str = "",
) -> str:
    """Update only explicit metadata observation date stamps inside a reused person HTML."""
    obs = str(observed_until or "").strip()[:10]
    if not obs:
        return raw_html
    out = _JSONLD_DATE_MOD_RE.sub(
        lambda m: f'{m.group(1)}{obs}{f" · 数据观察截止至 {obs}" if m.group(2) else ""}{m.group(3)}',
        raw_html,
    )
    out = _OBS_UNTIL_RE.sub(lambda m: f"{m.group(1)}{obs}", out)
    out = _OBS_ZH_RE.sub(lambda m: f"{m.group(1)}{obs}", out)
    return out


def load_prior_html_reuse_index(
    prior_dir: Optional[Path | str],
    *,
    current_engine_version: str,
) -> Dict[str, str]:
    """Load prior staging/person_html_reuse_index.json iff same-version & 0-violation."""
    if not prior_dir:
        return {}
    pdir = Path(prior_dir)
    if pdir.is_symlink() or not pdir.is_dir():
        return {}
    try:
        pdir_res = pdir.resolve(strict=True)
    except OSError:
        return {}

    rec_path = _safe_regular_file_inside(pdir_res / "refresh_receipt.json", pdir_res)
    if rec_path is None:
        return {}
    try:
        rec_doc = json.loads(rec_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(rec_doc, Mapping):
        return {}
    if str(rec_doc.get("engine_version") or "") != str(current_engine_version):
        return {}
    if rec_doc.get("semantic_invariants_passed") is not True or int(rec_doc.get("semantic_invariant_violations") or 0) != 0:
        return {}

    idx_path = _safe_regular_file_inside(pdir_res / "staging" / PERSON_HTML_REUSE_FILENAME, pdir_res)
    if idx_path is None:
        return {}
    try:
        idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(idx_doc, Mapping):
        return {}
    if idx_doc.get("schema") != PERSON_HTML_REUSE_SCHEMA:
        return {}
    if str(idx_doc.get("engine_version") or "") != str(current_engine_version):
        return {}
    if str(idx_doc.get("impl_version") or "") != PERSON_HTML_REUSE_IMPL_VERSION:
        return {}
    hashes = idx_doc.get("hashes")
    if not isinstance(hashes, Mapping):
        return {}
    return {str(k): str(v) for k, v in hashes.items() if k and v}


def collect_reusable_person_html_with_stamp_refresh(
    cur_hashes: Mapping[str, str],
    prev_hashes: Mapping[str, str],
    previous_dir: Optional[Path | str],
    *,
    observed_until: str,
    staging_dir: Path | str,
    freshness_notice: str = "",
    availability_by_uid: Optional[Mapping[str, Optional[Mapping[str, Any]]]] = None,
) -> Dict[str, Path]:
    """Return {person_uid: stamp_refreshed_html_path} with strict symlink-escape resistance."""
    if previous_dir is None or not cur_hashes or not prev_hashes:
        return {}
    pdir = Path(previous_dir)
    if pdir.is_symlink() or not pdir.is_dir():
        return {}
    site_dir = pdir / "public_site"
    persons_dir = site_dir / "persons"
    if site_dir.is_symlink() or not site_dir.is_dir() or persons_dir.is_symlink() or not persons_dir.is_dir():
        return {}
    try:
        pdir_res = pdir.resolve(strict=True)
        persons_res = persons_dir.resolve(strict=True)
    except OSError:
        return {}
    if not persons_res.is_relative_to(pdir_res):
        return {}

    cache_dir = Path(staging_dir) / ".html_reuse_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    reusable: Dict[str, Path] = {}
    for uid, ch in cur_hashes.items():
        if not ch or prev_hashes.get(uid) != ch:
            continue
        fname = f"{str(uid).lower()}.html"
        src_html = _safe_regular_file_inside(persons_res / fname, persons_res)
        if src_html is None:
            continue
        try:
            raw_html = src_html.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        updated_html = rewrite_html_observation_stamps(
            raw_html,
            observed_until=observed_until,
            freshness_notice=freshness_notice,
        )
        if availability_by_uid is not None and uid in availability_by_uid:
            from ..static_site_builder import _render_availability_status_html

            new_avail_html = _render_availability_status_html(availability_by_uid.get(uid))
            has_old = bool(_AVAIL_SECTION_RE.search(updated_html))
            if new_avail_html and has_old:
                updated_html = _AVAIL_SECTION_RE.sub(lambda _m: new_avail_html, updated_html, count=1)
            elif new_avail_html or has_old:
                continue
        dst_path = cache_dir / fname
        dst_path.write_text(updated_html, encoding="utf-8")
        reusable[str(uid)] = dst_path
    return reusable


def save_html_reuse_index(
    out_dir: Path | str,
    *,
    engine_version: str,
    content_hashes: Mapping[str, str],
) -> Path:
    """Persist staging/person_html_reuse_index.json inside out_dir."""
    staging = Path(out_dir) / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    path = staging / PERSON_HTML_REUSE_FILENAME
    doc = {
        "schema": PERSON_HTML_REUSE_SCHEMA,
        "engine_version": str(engine_version),
        "impl_version": PERSON_HTML_REUSE_IMPL_VERSION,
        "hashes": dict(sorted(content_hashes.items())),
    }
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
