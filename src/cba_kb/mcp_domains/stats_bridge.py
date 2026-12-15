"""Bundle path validation, byte parsers, and stats record normalization (REQ-269 M2)."""
from __future__ import annotations

import copy
import csv
import io
import json
import re
from pathlib import PurePosixPath
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..identity_links import IdentityLinks
from ..known_time import HistoricalCutoff
from .definitions import _FORBIDDEN_BUNDLE_KEYWORDS

def _is_forbidden_bundle_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    parts = [p.lower() for p in PurePosixPath(norm).parts if p and p != "."]
    for part in parts:
        for kw in _FORBIDDEN_BUNDLE_KEYWORDS:
            if kw in part:
                return True
    return False


def _validate_tar_member_name(name: str) -> str:
    if not name or "\x00" in name:
        raise ValueError(f"INVALID_TAR_MEMBER_NAME: {name!r}")
    norm = name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"ABSOLUTE_PATH_IN_TARBALL: {name!r}")
    parts = PurePosixPath(norm).parts
    if any(p == ".." for p in parts):
        raise ValueError(f"PATH_TRAVERSAL_IN_TARBALL: {name!r}")
    clean = "/".join(p for p in parts if p not in ("", "."))
    if not clean:
        raise ValueError(f"EMPTY_TAR_MEMBER_NAME: {name!r}")
    if _is_forbidden_bundle_path(clean):
        raise ValueError(f"FORBIDDEN_BUNDLE_MEMBER: {clean!r}")
    return clean


def _parse_json_bytes(data: bytes) -> Any:
    return json.loads(data.decode("utf-8"))


def _parse_json_or_jsonl_bytes(data: bytes) -> List[Dict[str, Any]]:
    text = data.decode("utf-8").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
        if isinstance(parsed, dict):
            if not any(k in parsed for k in ("decision_id", "candidate_id", "record_key", "member_record_keys")):
                for key in ("records", "items", "rows", "entries", "stories", "persons", "organizations"):
                    val = parsed.get(key)
                    if isinstance(val, list) and (not val or any(isinstance(item, dict) for item in val)):
                        return [item for item in val if isinstance(item, dict)]
            return [parsed]
        return []
    except json.JSONDecodeError:
        out: List[Dict[str, Any]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        return out


def _parse_csv_bytes(data: bytes) -> List[Dict[str, Any]]:
    text = data.decode("utf-8-sig")
    return [dict(row) for row in csv.DictReader(io.StringIO(text))]


def _normalize_text(val: Any) -> str:
    return str(val or "").strip().casefold()


def _is_pre_flattened_season(raw: Mapping[str, Any]) -> bool:
    uid = raw.get("person_uid")
    if not isinstance(uid, str) or not uid.startswith("PERS-"):
        return False
    if not str(raw.get("club") or "").strip():
        return False
    metrics = raw.get("metrics")
    if isinstance(metrics, Mapping) and any(raw.get(f) is None and f in metrics for f in ("games_played", "points_per_game", "rebounds_per_game", "assists_per_game")):
        return False
    return True


def _is_pre_flattened_game(raw: Mapping[str, Any]) -> bool:
    uid = raw.get("person_uid")
    if not isinstance(uid, str) or not uid.startswith("PERS-"):
        return False
    if not str(raw.get("club") or "").strip() or not str(raw.get("opponent") or "").strip():
        return False
    metrics = raw.get("metrics")
    if isinstance(metrics, Mapping) and any(raw.get(f) is None and f in metrics for f in ("points", "rebounds", "assists")):
        return False
    return True


def _game_log_dedup_key(row: Mapping[str, Any]) -> Tuple[str, str, str]:
    person_tok = str(
        row.get("person_uid") or row.get("player_uid") or row.get("provider_player_id") or row.get("player_name") or ""
    ).strip()
    game_tok = str(row.get("game_id") or "").strip()
    team_tok = str(row.get("team_id") or row.get("organization_id") or row.get("club") or "").strip()
    return (person_tok, game_tok, team_tok)


def deduplicate_game_log_rows(
    primary_rows: Sequence[Mapping[str, Any]],
    secondary_rows: Sequence[Mapping[str, Any]] = (),
) -> List[Dict[str, Any]]:
    """Deterministically deduplicate game_log rows, preferring primary_rows and backfilling missing provenance."""
    by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    passthrough: List[Dict[str, Any]] = []
    for raw in primary_rows or ():
        if not isinstance(raw, Mapping):
            continue
        rec = dict(raw)
        key = _game_log_dedup_key(rec)
        if not key[0] or not key[1]:
            passthrough.append(rec)
            continue
        if key not in by_key:
            by_key[key] = rec
    for raw in secondary_rows or ():
        if not isinstance(raw, Mapping):
            continue
        rec = dict(raw)
        key = _game_log_dedup_key(rec)
        if not key[0] or not key[1]:
            passthrough.append(rec)
            continue
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = rec
        else:
            for fld in ("raw_sha256", "provenance", "record_id", "visibility"):
                if not existing.get(fld) and rec.get(fld):
                    existing[fld] = rec[fld]
    return [*by_key.values(), *passthrough]


def _normalize_and_bridge_stats_records(
    season_stats: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    persons: Sequence[Mapping[str, Any]],
    organizations: Sequence[Mapping[str, Any]],
    identity_links: IdentityLinks | None = None,
    cutoff: HistoricalCutoff | None = None,
    *,
    allow_name_bridge: bool = True,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deterministically bridge collector-native nested stats/game_logs to top-level PERS-* & flat metrics."""
    s_list = [r for r in (season_stats or ()) if isinstance(r, Mapping)]
    g_list = [r for r in (game_logs or ()) if isinstance(r, Mapping)]
    if allow_name_bridge and not identity_links and all(_is_pre_flattened_season(r) for r in s_list) and all(_is_pre_flattened_game(r) for r in g_list):
        return [dict(r) for r in s_list], [dict(r) for r in g_list]

    org_name_by_token: Dict[str, str] = {}
    for o in organizations or ():
        if not isinstance(o, Mapping):
            continue
        display = str(o.get("short_name") or o.get("canonical_name") or o.get("organization_id") or "").strip()
        ext = o.get("external_ids") if isinstance(o.get("external_ids"), Mapping) else {}
        for tok in (
            o.get("organization_id"),
            o.get("team_id"),
            o.get("cba_team_id"),
            ext.get("cba_team_id"),
            ext.get("team_id"),
            o.get("canonical_name"),
            o.get("short_name"),
            *(o.get("aliases") or ()),
        ):
            s = str(tok or "").strip().casefold()
            if s and display:
                org_name_by_token[s] = display

    by_cba_id: Dict[str, set[str]] = {}
    by_player_uid: Dict[str, str] = {}
    by_club_name: Dict[Tuple[str, str], List[str]] = {}
    by_name: Dict[str, List[str]] = {}

    for p in persons or ():
        if not isinstance(p, Mapping):
            continue
        uid = str(p.get("person_uid") or "").strip()
        if not uid:
            continue
        ext = p.get("external_ids") if isinstance(p.get("external_ids"), Mapping) else {}
        declared_links = [
            link["record_key"].partition(":")[2] for link in p.get("record_links") or ()
            if isinstance(link, Mapping) and str(link.get("record_key", "")).startswith("cba_player_id:")
            and link.get("link_status", "same") == "same"
        ]
        for cid_val in (
            *declared_links, *(p.get("provider_player_ids") or ()),
            p.get("cba_player_id"),
            ext.get("cba_player_id"),
            ext.get("provider_player_id"),
            p.get("provider_player_id"),
        ):
            k = str(cid_val or "").strip()
            if k:
                by_cba_id.setdefault(k, set()).add(uid)
        for puid_val in (p.get("player_uid"), ext.get("player_uid")):
            k = str(puid_val or "").strip()
            if k:
                by_player_uid[k] = uid

        p_names = [p.get("canonical_name"), *(p.get("aliases") or ())]
        p_clubs = [p.get("current_club"), p.get("primary_club")]
        for t in p.get("role_tenures") or ():
            if isinstance(t, Mapping):
                p_clubs.append(t.get("organization_name"))
                p_clubs.append(t.get("organization_id"))
        for nm in p_names:
            n_norm = _normalize_text(nm)
            if not n_norm:
                continue
            by_name.setdefault(n_norm, [])
            if uid not in by_name[n_norm]:
                by_name[n_norm].append(uid)
            for cl in p_clubs:
                c_norm = _normalize_text(cl)
                if c_norm:
                    by_club_name.setdefault((c_norm, n_norm), [])
                    if uid not in by_club_name[(c_norm, n_norm)]:
                        by_club_name[(c_norm, n_norm)].append(uid)

    def _resolve_uid(row: Mapping[str, Any]) -> str:
        cur = str(row.get("person_uid") or "").strip()
        external = str(row.get("cba_player_id") or row.get("provider_player_id") or "").strip()
        if identity_links is not None and identity_links.manages("CBA_PLAYER_ID", external):
            confirmed = identity_links.lookup("CBA_PLAYER_ID", external, cutoff)
            return next(iter(confirmed)) if len(confirmed) == 1 else ""
        if cur.startswith("PERS-"):
            registered = by_cba_id.get(external, set())
            return cur if not registered or registered == {cur} else ""
        stable_player = str(row.get("player_uid") or "")
        if stable_player.startswith("PERS-"):
            return stable_player
        for key in ("player_uid",):
            val = str(row.get(key) or "").strip()
            if val in by_player_uid:
                return by_player_uid[val]
        for key in ("cba_player_id", "provider_player_id"):
            val = str(row.get(key) or "").strip()
            if val in by_cba_id:
                matches = by_cba_id[val]
                return next(iter(matches)) if len(matches) == 1 else ""
        if not allow_name_bridge or row.get("unresolved_refresh_identity"):
            return ""
        pname = _normalize_text(row.get("player_name") or row.get("canonical_name"))
        if pname:
            for c_key in (row.get("club"), row.get("team_name"), row.get("team_id")):
                c_norm = _normalize_text(c_key)
                if c_norm and (c_norm, pname) in by_club_name and len(by_club_name[(c_norm, pname)]) == 1:
                    return by_club_name[(c_norm, pname)][0]
                mapped = org_name_by_token.get(str(c_key or "").strip().casefold())
                if mapped:
                    m_norm = _normalize_text(mapped)
                    if (m_norm, pname) in by_club_name and len(by_club_name[(m_norm, pname)]) == 1:
                        return by_club_name[(m_norm, pname)][0]
            if pname in by_name and len(by_name[pname]) == 1:
                return by_name[pname][0]
        return cur

    def _resolve_club_display(row: Mapping[str, Any], name_key: str, id_key: str) -> str:
        explicit = str(row.get(name_key) or "").strip()
        if explicit:
            return explicit
        tid = str(row.get(id_key) or "").strip().casefold()
        if tid and tid in org_name_by_token:
            return org_name_by_token[tid]
        return str(row.get(id_key) or "").strip()

    def is_unconfirmed_managed_row(row: Mapping[str, Any], uid: str) -> bool:
        external = str(row.get("cba_player_id") or row.get("provider_player_id") or "").strip()
        return not uid and identity_links is not None and identity_links.manages("CBA_PLAYER_ID", external)

    norm_season: List[Dict[str, Any]] = []
    for raw in season_stats or ():
        if not isinstance(raw, Mapping):
            continue
        item = copy.deepcopy(dict(raw))
        uid = _resolve_uid(item)
        if is_unconfirmed_managed_row(item, uid):
            continue
        if uid:
            item["person_uid"] = uid
        else:
            item.pop("person_uid", None)
        if not str(item.get("club") or "").strip():
            club_disp = _resolve_club_display(item, "team_name", "team_id")
            if club_disp:
                item["club"] = club_disp
        metrics = item.get("metrics") if isinstance(item.get("metrics"), Mapping) else {}
        for fld in (
            "games_played", "games_started", "points_per_game", "rebounds_per_game", "assists_per_game",
            "points_total", "field_goals_made", "field_goals_attempted", "three_point_made", "three_point_attempted",
            "rim_fgm", "rim_fga", "mid_fgm", "mid_fga",
        ):
            if item.get(fld) is None and fld in metrics and metrics[fld] is not None:
                item[fld] = metrics[fld]
        norm_season.append(item)

    norm_games: List[Dict[str, Any]] = []
    for raw in game_logs or ():
        if not isinstance(raw, Mapping):
            continue
        item = copy.deepcopy(dict(raw))
        uid = _resolve_uid(item)
        if is_unconfirmed_managed_row(item, uid):
            continue
        if uid:
            item["person_uid"] = uid
        else:
            item.pop("person_uid", None)
        if not str(item.get("club") or "").strip():
            club_disp = _resolve_club_display(item, "team_name", "team_id")
            if club_disp:
                item["club"] = club_disp
        if not str(item.get("opponent") or "").strip():
            opp_disp = _resolve_club_display(item, "opponent_team_name", "opponent_team_id")
            if opp_disp:
                item["opponent"] = opp_disp
        metrics = item.get("metrics") if isinstance(item.get("metrics"), Mapping) else {}
        for fld in ("points", "rebounds", "assists"):
            if item.get(fld) is None and fld in metrics:
                item[fld] = metrics[fld]
        norm_games.append(item)

    return norm_season, norm_games


class _ActiveRosterDict(dict):
    """Dict preserving {'domestic': [...], 'foreign': [...]} indexing and iterating over player rows."""

    def __iter__(self):
        yield from self.get("domestic") or ()
        yield from self.get("foreign") or ()
