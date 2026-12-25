"""Pre-bucketed refresh indexes and per-person SHA-256 dirty-cache reuse (REQ-275 ENG-275-E1)."""
from __future__ import annotations

import hashlib
import json
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

DIRTY_CACHE_FILENAME = "person_dirty_hashes.json"


def _norm_key(val: Any) -> str:
    return str(val or "").strip().casefold()


def build_person_prebuckets(
    *,
    master_rows: Sequence[Mapping[str, Any]] = (),
    public_games: Sequence[Mapping[str, Any]] = (),
    public_stats: Sequence[Mapping[str, Any]] = (),
    stories: Sequence[Mapping[str, Any]] = (),
    social_posts: Sequence[Mapping[str, Any]] = (),
    withheld_anomalies: Sequence[Mapping[str, Any]] = (),
    external_entity_ids: Sequence[Mapping[str, Any]] = (),
    roster_change_events: Sequence[Mapping[str, Any]] = (),
    injury_events: Sequence[Mapping[str, Any]] = (),
    resolver_decisions: Sequence[Mapping[str, Any]] = (),
    foreign_rows: Sequence[Mapping[str, Any]] = (),
    roster_ledger: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Build O(M) one-pass by_person_uid and by_name memory dictionaries before the person loop."""
    master_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    master_by_name: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in master_rows or ():
        if not isinstance(row, Mapping):
            continue
        r = dict(row)
        uid = str(r.get("person_uid") or r.get("player_uid") or "").strip()
        if uid:
            master_by_uid[uid].append(r)
        for nk in ("player", "player_name", "canonical_name"):
            nv = _norm_key(r.get(nk))
            if nv:
                master_by_name[nv].append(r)

    games_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    games_by_name: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in public_games or ():
        if not isinstance(row, Mapping):
            continue
        r = dict(row)
        uid = str(r.get("person_uid") or r.get("player_uid") or "").strip()
        if uid:
            games_by_uid[uid].append(r)
        nv = _norm_key(r.get("player_name"))
        if nv:
            games_by_name[nv].append(r)

    stats_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    stats_by_name: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in public_stats or ():
        if not isinstance(row, Mapping):
            continue
        r = dict(row)
        uid = str(r.get("person_uid") or r.get("player_uid") or "").strip()
        if uid:
            stats_by_uid[uid].append(r)
        nv = _norm_key(r.get("player_name"))
        if nv:
            stats_by_name[nv].append(r)

    stories_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in stories or ():
        if not isinstance(row, Mapping):
            continue
        r = dict(row)
        for pt in r.get("participants") or ():
            if isinstance(pt, Mapping) and pt.get("person_uid"):
                stories_by_uid[str(pt["person_uid"]).strip()].append(r)

    social_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in social_posts or ():
        if not isinstance(row, Mapping):
            continue
        r = dict(row)
        uid = str(r.get("person_uid") or "").strip()
        if uid:
            social_by_uid[uid].append(r)

    anomalies_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in withheld_anomalies or ():
        if not isinstance(row, Mapping):
            continue
        r = dict(row)
        uid = str(r.get("person_uid") or r.get("entity_id") or "").strip()
        if uid:
            anomalies_by_uid[uid].append(r)

    ext_ids_by_uid: Dict[str, Dict[str, Any]] = {}
    for row in external_entity_ids or ():
        if not isinstance(row, Mapping):
            continue
        uid = str(row.get("person_uid") or "").strip()
        if uid:
            ext_ids_by_uid[uid] = dict(row)

    rce_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    rce_by_org: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in roster_change_events or ():
        if not isinstance(row, Mapping):
            continue
        r = dict(row)
        uid = str(r.get("person_uid") or "").strip()
        oid = str(r.get("organization_id") or "").strip()
        if uid:
            rce_by_uid[uid].append(r)
        if oid:
            rce_by_org[oid].append(r)

    return {
        "master_by_uid": master_by_uid,
        "master_by_name": master_by_name,
        "games_by_uid": games_by_uid,
        "games_by_name": games_by_name,
        "stats_by_uid": stats_by_uid,
        "stats_by_name": stats_by_name,
        "stories_by_uid": stories_by_uid,
        "social_by_uid": social_by_uid,
        "anomalies_by_uid": anomalies_by_uid,
        "ext_ids_by_uid": ext_ids_by_uid,
        "rce_by_uid": rce_by_uid,
        "rce_by_org": rce_by_org,
        "inj_by_uid": _group_injury_by_key(injury_events, "person_uid"),
        "inj_by_org": _group_injury_by_key(injury_events, "organization_id"),
        "decisions_by_uid": {
            uid_d: rows_d
            for uid_d, rows_d in _group_decisions_by_uid(resolver_decisions).items()
        },
        "foreign_by_uid": _group_foreign_by_uid(foreign_rows),
        "roster_by_uid": _group_injury_by_key(roster_ledger, "person_uid"),
    }


def _group_foreign_by_uid(foreign_rows: Sequence[Mapping[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in foreign_rows or ():
        if not isinstance(row, Mapping):
            continue
        uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
        if uid:
            grouped[uid].append(dict(row))
    return grouped


def _group_injury_by_key(injury_events: Sequence[Mapping[str, Any]], key: str) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in injury_events or ():
        if not isinstance(row, Mapping):
            continue
        val = row.get(key)
        sval = str(val).strip() if val is not None and str(val).strip() else ""
        if sval:
            grouped[sval].append(dict(row))
    return grouped


def _group_decisions_by_uid(resolver_decisions: Sequence[Mapping[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in resolver_decisions or ():
        if not isinstance(row, Mapping):
            continue
        uid = str(row.get("target_uid") or row.get("target_person_uid") or "").strip()
        if uid:
            grouped[uid].append(dict(row))
    return grouped


def build_site_display_digest(
    *,
    persons: Sequence[Mapping[str, Any]],
    clubs: Sequence[Mapping[str, Any]],
    freshness_notice: str = "",
    local_archive_viewer: bool = True,
    club_season_standings: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Digest of site-wide entity display names, season_team_name contexts, and notices."""
    payload = {
        "freshness_notice": str(freshness_notice or ""),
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
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def compute_person_dirty_hash(
    person_uid: str,
    *,
    person_record: Optional[Mapping[str, Any]],
    bio_profile: Optional[Mapping[str, Any]],
    prebuckets: Mapping[str, Any],
    observed_until: str,
    target_season: str,
    site_display_digest: str = "",
    card_markdown: str = "",
    card_citations: Optional[Sequence[Any]] = None,
    availability_status: Optional[Mapping[str, Any]] = None,
    annotated_injury_events: Optional[Sequence[Mapping[str, Any]]] = None,
    person_notices: Optional[Sequence[Mapping[str, Any]]] = None,
) -> str:
    """Compute deterministic SHA-256 fingerprint of a person's refresh & cross-link display inputs."""
    from ..identity_links import jsonl_bytes
    payload = {
        "person_uid": person_uid,
        "observed_until": observed_until,
        "target_season": target_season,
        "site_display_digest": site_display_digest,
        "card_markdown_sha256": hashlib.sha256(str(card_markdown or "").encode("utf-8")).hexdigest(),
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
        "availability_status": dict(availability_status or {}),
        "person_notices_sha256": hashlib.sha256(jsonl_bytes(list(person_notices or ()))).hexdigest(),
        "resolver_decisions": prebuckets.get("decisions_by_uid", {}).get(person_uid, []),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def load_previous_dirty_hashes(previous_dir: Optional[Path]) -> Dict[str, str]:
    if previous_dir is None:
        return {}
    path = Path(previous_dir) / DIRTY_CACHE_FILENAME
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, Mapping) and isinstance(doc.get("hashes"), Mapping):
            return {str(k): str(v) for k, v in doc["hashes"].items()}
    except (OSError, ValueError):
        return {}
    return {}


def save_dirty_hashes(out_dir: Path, hashes: Mapping[str, str]) -> None:
    path = Path(out_dir) / DIRTY_CACHE_FILENAME
    path.write_text(
        json.dumps({"schema": "cba-kb.person-dirty-hashes.v1", "hashes": dict(sorted(hashes.items()))}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def collect_reusable_person_html(
    cur_hashes: Mapping[str, str],
    prev_hashes: Mapping[str, str],
    previous_dir: Optional[Path],
) -> Dict[str, Path]:
    """Return {person_uid: prev_html_path} for unchanged persons with an existing HTML artifact."""
    if previous_dir is None or not cur_hashes or not prev_hashes:
        return {}
    persons_dir = Path(previous_dir) / "public_site" / "persons"
    if not persons_dir.is_dir() or persons_dir.is_symlink():
        return {}
    reusable: Dict[str, Path] = {}
    for uid, ch in cur_hashes.items():
        if not ch or prev_hashes.get(uid) != ch:
            continue
        src_html = persons_dir / f"{uid.lower()}.html"
        if src_html.is_file() and not src_html.is_symlink():
            reusable[uid] = src_html
    return reusable


def resolve_public_birth_date(
    person_uid: str,
    person_record: Optional[Mapping[str, Any]],
    raw_bio: Optional[Mapping[str, Any]],
    prebuckets: Mapping[str, Any],
    *,
    observed_until: Optional[str] = None,
) -> Optional[str]:
    """Resolve validated public YYYY-MM-DD birth_date (youth <18 kept; PERS-GRASS & restricted bio blocked)."""
    uid = str(person_uid or "").strip()
    if not uid or uid.upper().startswith("PERS-GRASS-"):
        return None
    anoms = prebuckets.get("anomalies_by_uid", {}).get(uid, ())
    if any(isinstance(a, Mapping) and str(a.get("field") or "") == "birth_date" for a in anoms):
        return None
    bio = raw_bio if isinstance(raw_bio, Mapping) else {}
    bio_rights = bio.get("rights") if isinstance(bio.get("rights"), Mapping) else {}
    bio_vis = bio.get("visibility")
    bio_bday = bio.get("birth_date") if (bio_rights.get("public_export_allowed") is True and bio_vis in (None, "public_safe")) else None
    master_bday = next(
        (str(mr.get("birth_date") or "").strip() for mr in prebuckets.get("master_by_uid", {}).get(uid, ()) if isinstance(mr, Mapping) and mr.get("birth_date")),
        None,
    )
    reg_bday = (person_record or {}).get("birth_date") if isinstance(person_record, Mapping) else None
    from ..game_analytics import validate_calendar_birth_date

    eff = reg_bday or master_bday or bio_bday
    return validate_calendar_birth_date(eff, reference_date=observed_until) if isinstance(eff, str) else None


def try_reuse_person_html(
    person_uid: str,
    *,
    current_hash: str,
    prev_hashes: Mapping[str, str],
    previous_dir: Optional[Path],
    public_site_root: Path,
) -> bool:
    """Reuse unchanged person HTML artifact from previous_dir when SHA-256 matches."""
    if previous_dir is None or not current_hash:
        return False
    if prev_hashes.get(person_uid) != current_hash:
        return False
    fname = f"{person_uid.lower()}.html"
    src_html = Path(previous_dir) / "public_site" / "persons" / fname
    if not src_html.is_file() or src_html.is_symlink():
        return False
    dst_dir = Path(public_site_root) / "persons"
    dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_html, dst_dir / fname)
    return True


def load_optional_jsonl_rows(base_dir: Path, filename: str) -> List[Dict[str, Any]]:
    path = Path(base_dir) / filename
    if not path.is_file() or path.is_symlink():
        return []
    rows: List[Dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, Mapping):
            rows.append(dict(obj))
    return rows


def load_cross_season_game_logs(base_dir: Path) -> Tuple[List[Dict[str, Any]], bool]:
    """Load optional game_logs_by_season/<season>.jsonl files; return (rows, has_backfill)."""
    folder = Path(base_dir) / "game_logs_by_season"
    if not folder.is_dir() or folder.is_symlink():
        return ([], False)
    rows: List[Dict[str, Any]] = []
    for path in sorted(folder.glob("*.jsonl")):
        if not path.is_file() or path.is_symlink():
            continue
        for ln in path.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, Mapping):
                rows.append(dict(obj))
    return (rows, len(rows) > 0)


def _parse_jsonl_bytes(blob: bytes) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for ln in blob.decode("utf-8", errors="replace").splitlines():
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, Mapping):
            rows.append(dict(obj))
    return rows


def stage_v31_optional_inputs(
    files: Mapping[str, bytes],
    staging_dir: Path,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """Load and stage optional v3.1 inputs (external_entity_ids, roster_change_events, game_logs_by_season)."""
    ext_rows: List[Dict[str, Any]] = []
    rce_rows: List[Dict[str, Any]] = []
    cross_gl: List[Dict[str, Any]] = []

    if "external_entity_ids.jsonl" in files:
        ext_rows = _parse_jsonl_bytes(files["external_entity_ids.jsonl"])
        (staging_dir / "external_entity_ids.jsonl").write_bytes(files["external_entity_ids.jsonl"])
    if "roster_change_events.jsonl" in files:
        rce_rows = _parse_jsonl_bytes(files["roster_change_events.jsonl"])
        (staging_dir / "roster_change_events.jsonl").write_bytes(files["roster_change_events.jsonl"])
    for rel, blob in sorted(files.items()):
        if rel.startswith("game_logs_by_season/") and rel.endswith(".jsonl"):
            cross_gl.extend(_parse_jsonl_bytes(blob))
            dst = staging_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)
    return (ext_rows, rce_rows, cross_gl, len(cross_gl) > 0)


def stage_v33_injury_events(
    files: Mapping[str, bytes],
    notices: Sequence[Mapping[str, Any]],
    staging_dir: Path,
    *,
    revocations: Sequence[Mapping[str, Any]] = (),
    deletions: Sequence[Mapping[str, Any]] = (),
    person_orgs_by_uid: Optional[Mapping[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """Fuse injury_availability_events.jsonl + official_events notices, apply controls, and stage."""
    from ..mcp_domains.availability_and_injuries import (
        fuse_injury_and_official_events,
        injury_event_visible_to_tier,
        project_injury_event_for_tier,
    )

    raw_inj: List[Dict[str, Any]] = []
    has_v33_ext = False
    if "injury_availability_events.jsonl" in files:
        raw_inj = _parse_jsonl_bytes(files["injury_availability_events.jsonl"])
        has_v33_ext = True
    off_rows: List[Mapping[str, Any]] = list(notices or ())
    if (staging_dir / "official_events.jsonl").is_file():
        staged_off = _parse_jsonl_bytes((staging_dir / "official_events.jsonl").read_bytes())
        pub_ids = {str(n.get("event_id") or "") for n in (notices or ()) if isinstance(n, Mapping)}
        merged_off: List[Dict[str, Any]] = []
        for s_row in staged_off:
            rc = dict(s_row)
            if str(rc.get("event_id") or "") in pub_ids:
                rc.setdefault("visibility", "public_safe")
            else:
                if rc.get("visibility") in (None, "", "public_safe"):
                    rc["visibility"] = "internal_full"
                rc["public_export_allowed"] = False
            merged_off.append(rc)
        off_rows = merged_off
    org_map = {str(k): set(v) for k, v in (person_orgs_by_uid or {}).items()} if person_orgs_by_uid else None
    fused = fuse_injury_and_official_events(
        raw_inj,
        off_rows,
        revocations=revocations,
        deletions=deletions,
        person_orgs_by_uid=org_map,
    )
    if fused:
        payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in fused).encode("utf-8")
        (staging_dir / "injury_availability_events.jsonl").write_bytes(payload)
    elif has_v33_ext:
        (staging_dir / "injury_availability_events.jsonl").write_bytes(b"")
    public_site_rows = [
        project_injury_event_for_tier(r, "public")
        for r in fused
        if injury_event_visible_to_tier(r, "public", surface="public_site")
    ]
    return (fused, public_site_rows, has_v33_ext)


def annotate_person_injury_events_for_projection(
    events: Sequence[Mapping[str, Any]],
    played_games: Sequence[Mapping[str, Any]],
    observed_until: Optional[str],
    *,
    match_results: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    from ..mcp_domains.availability_and_injuries import (
        annotate_injury_events_with_appearances,
        injury_event_visible_to_tier,
        parse_iso_ymd_strict,
        project_injury_event_for_tier,
    )

    pub_events = [
        project_injury_event_for_tier(e, "public")
        for e in (events or ())
        if isinstance(e, Mapping) and injury_event_visible_to_tier(e, "public", surface="public_site")
    ]
    annotated, _, _ = annotate_injury_events_with_appearances(
        pub_events,
        played_games,
        as_of_ymd=parse_iso_ymd_strict(observed_until),
        match_results=match_results,
    )
    return annotated


class _RefreshAvailabilityProxy:
    def __init__(
        self,
        by_person_uid: Mapping[str, Any],
        roster_change_events: Sequence[Mapping[str, Any]],
        master_rows: Sequence[Mapping[str, Any]],
        roster_ledger: Sequence[Mapping[str, Any]],
    ) -> None:
        self.by_person_uid = by_person_uid
        self.roster_change_events = roster_change_events
        self.master_rows = master_rows
        self.roster_ledger = roster_ledger


def compute_public_person_availability_and_injuries(
    person_uid: str,
    *,
    person_record: Optional[Mapping[str, Any]],
    prebuckets: Mapping[str, Any],
    public_match_results: Sequence[Mapping[str, Any]],
    organizations: Sequence[Mapping[str, Any]],
    roster_ledger: Sequence[Mapping[str, Any]],
    checkpoint_target_season: Optional[str],
    observed_until: Optional[str],
    _lookup: Optional[Mapping[str, str]] = None,
    _match_index: Optional[Tuple[bool, Dict[str, Mapping[str, Any]], Dict[str, List[Mapping[str, Any]]]]] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Compute 11-key availability_status & annotated public injury_events homologously for HTML & PPV."""
    from ..game_analytics import compute_player_form
    from ..mcp_domains.availability_and_injuries import (
        parse_iso_ymd_strict,
        resolve_player_club_and_tenure_intervals,
    )

    uid = str(person_uid or "").strip()
    eff_season = str(checkpoint_target_season or "").strip() or None
    obs_ymd = parse_iso_ymd_strict(observed_until)
    p_games = list(prebuckets.get("games_by_uid", {}).get(uid, ()))
    p_rce = list(prebuckets.get("rce_by_uid", {}).get(uid, ()))
    p_master = list(prebuckets.get("master_by_uid", {}).get(uid, ()))
    roster_by_uid = prebuckets.get("roster_by_uid")
    if isinstance(roster_by_uid, Mapping):
        p_roster = list(roster_by_uid.get(uid, ()))
    else:
        p_roster = [r for r in (roster_ledger or ()) if isinstance(r, Mapping) and str(r.get("person_uid") or "").strip() == uid]

    proxy = _RefreshAvailabilityProxy(
        by_person_uid={uid: dict(person_record or {})},
        roster_change_events=p_rce,
        master_rows=p_master,
        roster_ledger=p_roster,
    )
    club_id, join_date, tenure_intervals = resolve_player_club_and_tenure_intervals(
        proxy,
        uid,
        season=eff_season,
        as_of_ymd=obs_ymd,
    )
    raw_inj = list(prebuckets.get("inj_by_uid", {}).get(uid, ()))
    if eff_season:
        raw_inj = [
            e for e in raw_inj
            if not str(e.get("season") or "").strip() or str(e.get("season") or "").strip() == eff_season
        ]
    annotated_inj = annotate_person_injury_events_for_projection(
        raw_inj,
        p_games,
        observed_until,
        match_results=public_match_results,
    )
    form = compute_player_form(
        uid,
        game_logs=p_games,
        match_results=public_match_results,
        organizations=organizations,
        season=eff_season,
        as_of=observed_until,
        window_games=5,
        club_id=club_id,
        join_date=join_date,
        tenure_intervals=tenure_intervals,
        injury_events=annotated_inj,
        reference_date=observed_until,
        _lookup=_lookup,
        _match_index=_match_index,
    )
    return (dict(form.get("availability_status") or {}), annotated_inj)


def finalize_runtime_sqlite_and_manifest(
    out_dir: Path,
    shards_dir: Path,
    *,
    attestation_key: Optional[bytes],
    evidence_docs: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    roster_events: Sequence[Mapping[str, Any]],
    season_stats: Sequence[Mapping[str, Any]] = (),
    external_entity_ids: Sequence[Mapping[str, Any]] = (),
    injury_events: Sequence[Mapping[str, Any]] = (),
    runtime_meta: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build immutable runtime_index.sqlite3 in out_dir and record its SHA-256 in shard_manifest.json."""
    from ..club_sharding import _attestation
    from ..common import atomic, canonical_json_bytes
    from ..runtime_sqlite import build_runtime_sqlite_index

    meta = build_runtime_sqlite_index(
        out_dir,
        evidence_docs=evidence_docs,
        game_logs=game_logs,
        roster_events=roster_events,
        season_stats=season_stats,
        external_entity_ids=external_entity_ids,
        injury_events=injury_events,
        runtime_meta=runtime_meta,
    )
    manifest_path = shards_dir / "shard_manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["runtime_index_sha256"] = meta["runtime_index_sha256"]
        if attestation_key is not None:
            manifest["engine_attestation"] = _attestation(manifest, attestation_key)
        atomic(manifest_path, canonical_json_bytes(manifest) + b"\n")
    return meta
