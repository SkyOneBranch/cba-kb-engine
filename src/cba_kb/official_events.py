"""Read-only historical selection and access control for official notices."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from urllib.parse import urlsplit

from .identity_links import evidence_verified, jsonl_rows
from .known_time import HistoricalCutoff, known_instant

DOMAINS = frozenset({
    "DISCIPLINARY_SUSPENSION", "OFFICIAL_INJURY_REPORT",
    "MID_SEASON_ROSTER_CHANGE", "TOURNAMENT_ROSTER_RESULT",
    "REGISTRATION_NOTICE",
})
FILTERS = ("person_uid", "organization_id", "event_domain", "season", "date_from", "date_to")
FIELDS = (
    "event_id", "revision_id", "event_domain", "season", "occurred_date", "known_time",
    "title", "summary", "details", "source_url", "raw_sha256", "person_uids", "organization_ids",
    "content_sha256", "previous_raw_sha256", "supersedes_event_id",
    "summary_is_truncated", "full_text_evidence_id",
)


def _date(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("INVALID_EVENT_DATE")
    return date.fromisoformat(value).isoformat()


def _rights_visible(row: dict, tier: str) -> bool:
    if tier not in ("public", "club_media", "club_scout", "owner") or row.get("deleted") is True:
        return False
    visibility = row.get("visibility")
    if visibility is None:
        visibility = "internal_full"
    if tier in ("club_scout", "owner"):
        return visibility in ("public_safe", "club_media", "internal_full")
    rights = row.get("rights") if isinstance(row.get("rights"), Mapping) else {}
    rev_chs = {
        str(c).strip()
        for c in (*(row.get("revoked_channels") or ()), *(rights.get("revoked_channels") or ()))
        if isinstance(c, str) and str(c).strip()
    }
    pub_rev = bool(row.get("public_rights_revoked") is True or rights.get("public_rights_revoked") is True)
    site_rev = bool(row.get("public_site_revoked") is True or rights.get("public_site_revoked") is True)
    urs = str(row.get("usage_rights_stage") or rights.get("usage_rights_stage") or "").strip().upper()
    if tier == "public":
        if visibility != "public_safe" or pub_rev or site_rev or row.get("public_export_allowed") is False:
            return False
        if not isinstance(row.get("rights"), Mapping) or rights.get("public_export_allowed") is not True:
            return False
        if "mcp_public" in rev_chs or "public_site" in rev_chs:
            return False
        if urs in ("INTERNAL_MODEL_ALLOWED", "INTERNAL_ONLY", "METADATA_LINK_ONLY") or (
            urs and urs not in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED")
        ):
            return False
        return True
    if visibility not in ("public_safe", "club_media"):
        return False
    if "club_media" in rev_chs or row.get("club_media_revoked") is True or rights.get("club_media_revoked") is True:
        return False
    if urs in ("INTERNAL_MODEL_ALLOWED", "INTERNAL_ONLY"):
        return False
    had_pub_only_rev = bool(pub_rev or site_rev or "mcp_public" in rev_chs or "public_site" in rev_chs)
    return isinstance(row.get("rights"), Mapping) and (
        rights.get("public_export_allowed") is True
        or (had_pub_only_rev and rights.get("club_media_allowed") is True)
    )


def _visible(row: dict, tier: str) -> bool:
    if tier in ("public", "club_media") and str(row.get("status") or "ACTIVE").strip().upper() != "ACTIVE":
        return False
    return _rights_visible(row, tier)


def propagate_latest_event_revocations(rows: Sequence[Mapping]) -> list[dict]:
    minimum, items = datetime.min.replace(tzinfo=timezone.utc), [dict(r) for r in (rows or ()) if isinstance(r, Mapping)]
    by_eid, sup_by = defaultdict(list), defaultdict(set)
    for r in items:
        eid, sup = str(r.get("event_id") or "").strip(), str(r.get("supersedes_event_id") or "").strip()
        if eid:
            by_eid[eid].append(r)
            if sup and sup != eid:
                sup_by[sup].add(eid)
    heads = {e: [x for x in g if (known_instant(x.get("known_time")) or minimum) == m] for e, g in by_eid.items() for m in (max((known_instant(x.get("known_time")) or minimum) for x in g),)}
    for eid, grp in by_eid.items():
        eff, q, seen = list(heads[eid]), list(sup_by.get(eid, ())), {eid}
        while q:
            cur = q.pop()
            if cur not in seen:
                seen.add(cur)
                eff.extend(heads.get(cur, ()))
                q.extend(sup_by.get(cur, ()))
        deny_pub, allow_cm, is_del = not all(_visible(x, "public") for x in eff), all(_visible(x, "club_media") for x in eff), any(x.get("deleted") is True for x in eff)
        chs = {str(c).strip() for x in eff for c in (*(x.get("revoked_channels") or ()), *((x.get("rights") if isinstance(x.get("rights"), Mapping) else {}).get("revoked_channels") or ())) if isinstance(c, str) and str(c).strip()}
        p_rev = any(x.get("public_rights_revoked") is True or (isinstance(x.get("rights"), Mapping) and x["rights"].get("public_rights_revoked") is True) for x in eff)
        s_rev = any(x.get("public_site_revoked") is True or (isinstance(x.get("rights"), Mapping) and x["rights"].get("public_site_revoked") is True) for x in eff)
        chs |= ({"public_site", "mcp_public"} if p_rev else set()) | ({"public_site"} if s_rev else set())
        bad_urs = next((u for x in eff for u in (str(x.get("usage_rights_stage") or (x.get("rights") if isinstance(x.get("rights"), Mapping) else {}).get("usage_rights_stage") or "").strip().upper(),) if u and u not in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED")), "")
        for r in (grp if (deny_pub or chs) else ()):
            rt = {k: v for k, v in (r.get("rights") if isinstance(r.get("rights"), Mapping) else {}).items() if allow_cm or k != "club_media_allowed"}
            r_chs = sorted({str(c).strip() for c in (r.get("revoked_channels") or ()) if isinstance(c, str) and str(c).strip()} | chs)
            r.update({**({"revoked_channels": r_chs} if r_chs else {}), **({"public_rights_revoked": True} if p_rev else {}), **({"public_site_revoked": True} if s_rev else {}), **({"deleted": True} if is_del else {})})
            if deny_pub:
                rt.update({"public_export_allowed": False, **({"club_media_allowed": True} if allow_cm and (p_rev or s_rev or bool(chs & {"public_site", "mcp_public"})) else {})})
                r.update({"rights": rt, **({"public_export_allowed": False} if "public_export_allowed" in r else {}), **({"usage_rights_stage": bad_urs} if bad_urs else {}), **({"visibility": "club_media" if allow_cm else "internal_full"} if r.get("visibility") in ("public_safe", "club_media", None, "") else {})})
    return items


def _valid(row: dict, files: Mapping[str, bytes], validated_rows: frozenset[str]) -> bool:
    if row.get("schema") != "cba-kb.official-event.v1":
        return False
    if any(not isinstance(row.get(k), str) or not row[k].strip() for k in ("event_id", "summary", "event_domain", "source_url")):
        return False
    if row["event_domain"] not in DOMAINS or row.get("status", "ACTIVE") not in ("ACTIVE", "WITHDRAWN"):
        return False
    if any(not isinstance(row.get(k), list) or any(not isinstance(v, str) for v in row[k])
           for k in ("person_uids", "organization_ids")):
        return False
    try:
        url = urlsplit(row["source_url"])
        _date(row.get("occurred_date"))
    except ValueError:
        return False
    return bool(url.scheme == "https" and url.hostname and not url.username and not url.password
                and evidence_verified(files, row, "raw_sha256", validated_rows))


def _matches(row: dict, filters: Mapping) -> bool:
    for field, values in (("person_uid", "person_uids"), ("organization_id", "organization_ids")):
        if field in filters and filters[field] not in (row.get(values) or []):
            return False
    for field in ("event_domain", "season"):
        if field in filters and row.get(field) != filters[field]:
            return False
    when = row.get("occurred_date")
    if not isinstance(when, str):
        return "date_from" not in filters and "date_to" not in filters
    return filters.get("date_from", "") <= when <= filters.get("date_to", "9999-12-31")


class OfficialEvents:
    def __init__(self, files: Mapping[str, bytes], validated_rows: frozenset[str] = frozenset()) -> None:
        self._groups = defaultdict(list)
        self._invalid = []
        self._cursor_key = secrets.token_bytes(32)
        for row in jsonl_rows(files.get("official_events.jsonl", b"")):
            if _valid(row, files, validated_rows):
                self._groups[row["event_id"]].append(row)
            else:
                self._invalid.append(row)

    def select(self, filters: Mapping, tier: str, cutoff: HistoricalCutoff | None = None) -> tuple[list[dict], int]:
        gaps = sum(_matches(row, filters) and _visible(row, tier) for row in self._invalid)
        selected = []
        minimum = datetime.min.replace(tzinfo=timezone.utc)
        for candidates in self._groups.values():
            if cutoff is not None and tier in ("public", "club_media"):
                latest = max(known_instant(row.get("known_time")) or minimum for row in candidates)
                if not all(_rights_visible(row, tier) for row in candidates
                           if (known_instant(row.get("known_time")) or minimum) == latest):
                    continue
            eligible = []
            for row in candidates:
                if cutoff is not None and not cutoff.includes(row.get("known_time")):
                    if known_instant(row.get("known_time")) is None and _visible(row, tier) and _matches(row, filters):
                        gaps += 1
                    continue
                eligible.append(row)
            if not eligible:
                continue
            newest = max(known_instant(row.get("known_time")) or minimum for row in eligible)
            latest = [row for row in eligible if (known_instant(row.get("known_time")) or minimum) == newest]
            # Capture timestamps are transport metadata. Rights are checked across equivalent copies.
            _meta_ignore = ("captured_at", "rights", "visibility", "revoked_channels", "public_rights_revoked", "public_site_revoked", "public_export_allowed", "usage_rights_stage")
            comparable = [{k: v for k, v in row.items() if k not in _meta_ignore} for row in latest]
            if any(row != comparable[0] for row in comparable[1:]):
                gaps += all(_visible(row, tier) for row in latest) and any(_matches(row, filters) for row in latest)
                continue
            chosen = latest[0]
            if str(chosen.get("status") or "ACTIVE").strip().upper() != "ACTIVE" or not all(_visible(row, tier) for row in latest):
                continue
            if _matches(chosen, filters):
                rec = {field: chosen[field] for field in FIELDS if field in chosen}
                rev_id = str(chosen.get("revision_id") or "").strip()
                if (cutoff is not None or len(candidates) > 1) and rev_id:
                    rec["full_text_evidence_id"] = f"official_events:{chosen['event_id']}:{rev_id}"
                else:
                    rec.setdefault("full_text_evidence_id", f"official_events:{chosen['event_id']}")
                selected.append(rec)
        selected.sort(key=lambda row: row["event_id"])
        selected.sort(key=lambda row: row["occurred_date"], reverse=True)
        return selected, gaps

    def query(self, args: Mapping, tier: str, release: str, cutoff: HistoricalCutoff | None = None) -> dict:
        filters = {k: args[k] for k in FILTERS if k in args}
        for key, value in filters.items():
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise ValueError("INVALID_EVENT_FILTER")
            if key.startswith("date_"):
                _date(value)
        if "event_domain" in filters and filters["event_domain"] not in DOMAINS:
            raise ValueError("INVALID_EVENT_DOMAIN")
        if filters.get("date_from", "") > filters.get("date_to", "9999-12-31"):
            raise ValueError("INVALID_EVENT_DATE_RANGE")
        if cutoff is None and not any(key != "event_domain" for key in filters):
            raise ValueError("EVENT_FILTER_REQUIRED")
        limit = args.get("limit", 20)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("INVALID_EVENT_LIMIT")
        binding = json.dumps([filters, tier, release, args.get("as_of"), limit], sort_keys=True).encode()

        def cursor(offset: int) -> str:
            digest = hmac.new(self._cursor_key, binding + b":" + str(offset).encode(), hashlib.sha256).hexdigest()
            return f"{offset}.{digest}"

        start = 0
        if "cursor" in args:
            supplied = args["cursor"]
            if not isinstance(supplied, str) or not re.fullmatch(r"[1-9][0-9]{0,9}\.[a-f0-9]{64}", supplied):
                raise ValueError("INVALID_EVENT_CURSOR")
            start = int(supplied.split(".", 1)[0])
            if not hmac.compare_digest(supplied, cursor(start)):
                raise ValueError("INVALID_EVENT_CURSOR")
        events, gaps = self.select(filters, tier, cutoff)
        end = start + limit
        return {
            "events": events[start:end], "gap_count": gaps, "snapshot_version": release,
            "effective_as_of": cutoff.label if cutoff else None, "total_count": len(events),
            "next_cursor": cursor(end) if end < len(events) else None,
        }
