"""Tier visibility guardrails and hard-locked public excerpt limit (REQ-269 M2/M3)."""
from __future__ import annotations

import copy
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..mcp_auth import tier_allows_internal, tier_allows_quote_spans
from .definitions import _INTERNAL_FILE_EXT_RE, _INTERNAL_MARKER_SUBSTRINGS

PUBLIC_EXCERPT_MAX_CHARS = 80
HARD_LOCKED_GUARDRAIL_KEYS = frozenset({
    "public_excerpt_max_chars",
    "disable_semantic_invariants",
    "allow_unverified_public",
    "recipient_tier_override",
    "bypass_tier_guardrails",
    "disable_cleanroom_audit",
    "allow_media_files",
    "allow_minor_private_export",
    "epistemic_override",
    "hard_locked_guardrails",
})

def record_visible_to_tier(row: Mapping[str, Any], tier: str) -> bool:
    """Apply declared rights while preserving older rows without a rights envelope."""
    visibility = row.get("visibility")
    if visibility is None and row.get("visibility_tier") is not None:
        _vt = str(row.get("visibility_tier") or "").strip()
        visibility = "public_safe" if _vt == "public" else _vt
    if visibility not in (None, "public_safe", "club_media", "internal_full"):
        return False
    if tier_allows_internal(tier):
        return True
    if visibility == "internal_full" or (visibility == "club_media" and tier == "public"):
        return False
    if "rights" in row:
        rights = row["rights"]
        return (type(rights) is dict or isinstance(rights, Mapping)) and rights.get("public_export_allowed") is True
    return True


def stat_visible_to_tier(row: Mapping[str, Any], tier: str) -> bool:
    """Objective game/season stats are publicly projectable unless restricted or revoked."""
    visibility = row.get("visibility")
    if visibility is None and row.get("visibility_tier") is not None:
        _vt = str(row.get("visibility_tier") or "").strip()
        visibility = "public_safe" if _vt == "public" else _vt
    if visibility not in (None, "public_safe", "club_media", "internal_full"):
        return False
    if tier_allows_internal(tier):
        return True
    if visibility == "internal_full" or (visibility == "club_media" and tier == "public"):
        return False
    if row.get("public_rights_revoked") is True:
        return False
    if "rights" in row:
        rights = row["rights"]
        if type(rights) is not dict and not isinstance(rights, Mapping):
            return False
        raw_cls = rights.get("classification")
        if raw_cls is not None and not isinstance(raw_cls, str):
            return False
        classification = str(raw_cls or "").strip().upper()
        if classification in ("RESTRICTED", "REVOKED", "PRIVATE"):
            return False
        if rights.get("public_export_allowed") is True:
            return True
        if classification in ("PUBLIC_FACTUAL_STATS", "UNKNOWN_FOR_REDISTRIBUTION"):
            return True
        if classification == "COPYRIGHTED":
            has_narrative = any(
                isinstance(row.get(k), str) and len(str(row.get(k)).strip()) > 0
                for k in ("body", "content", "narrative", "article_text", "full_text")
            )
            if not has_narrative:
                return True
        return False
    return True


def standings_visible_to_tier(row: Mapping[str, Any], tier: str) -> bool:
    """Standings visibility: explicit public_export_allowed=False always denies non-internal tiers."""
    if not tier_allows_internal(tier):
        rights = row.get("rights")
        if (type(rights) is dict or isinstance(rights, Mapping)) and rights.get("public_export_allowed") is False:
            return False
    return stat_visible_to_tier(row, tier)


_SENSITIVE_DOMAINS = frozenset({
    "contract_financial",
    "medical_private",
    "internal_scouting",
    "unverified_rumor",
    "minor_private_social",
})
_VALID_RECIPIENT_TIERS = frozenset({"public", "internal_ops", "privileged_research"})
_RECIPIENT_TIER_RANK = {"public": 0, "internal_ops": 1, "privileged_research": 2}
_AUTH_MAX_RECIPIENT_RANK = {"public": 0, "club_media": 0, "club_scout": 1, "owner": 2}
_DOSSIER_INTERNAL_EXT_RE = re.compile(r"\.(json|jsonl|csv|parquet)\b", re.IGNORECASE)
_PUBLIC_BLOCKED_VISIBILITIES = frozenset({"internal_full", "club_scout", "club_media", "private"})


def _resolve_authorized_recipient_tier(auth_tier: str, requested_tier: Any) -> str:
    """Enforce auth_context ceiling: requested recipient_tier may only narrow, never escalate."""
    max_rank = _AUTH_MAX_RECIPIENT_RANK.get(str(auth_tier or "").strip().lower(), 0)
    req_s = str(requested_tier or "public").strip().lower()
    if req_s not in _RECIPIENT_TIER_RANK:
        return "public"
    eff_rank = min(max_rank, _RECIPIENT_TIER_RANK[req_s])
    for name, rk in _RECIPIENT_TIER_RANK.items():
        if rk == eff_rank:
            return name
    return "public"


def _is_public_record_allowed(row: Mapping[str, Any]) -> bool:
    domain = str(row.get("sensitivity_domain") or "public").strip().lower()
    if domain in _SENSITIVE_DOMAINS:
        return False
    vis = str(row.get("visibility") or "").strip().lower()
    if vis in _PUBLIC_BLOCKED_VISIBILITIES:
        return False
    if row.get("public_export_allowed") is False or row.get("public_rights_revoked") is True:
        return False
    vp = row.get("visibility_policy")
    if (type(vp) is dict or isinstance(vp, Mapping)) and vp.get("public_export_allowed") is False:
        return False
    rights = row.get("rights")
    if (type(rights) is dict or isinstance(rights, Mapping)) and rights.get("public_export_allowed") is False:
        return False
    return True


def filter_by_recipient_tier(payload: Any, recipient_tier: str = "public") -> Any:
    """Pre-filter sensitive domains, restricted visibilities, and raw_full_text at Engine egress (Fail-Closed).

    Sports-equality invariant: youth matches (CBDL/U-series), young players, and rotation
    players carry sensitivity_domain="public" and are 100% preserved across all tiers.
    """
    norm_tier = str(recipient_tier or "").strip().lower()
    if norm_tier not in _VALID_RECIPIENT_TIERS:
        norm_tier = "public"
    if norm_tier != "public":
        return copy.deepcopy(payload)

    def _walk(node: Any) -> Any:
        if type(node) is dict or isinstance(node, Mapping):
            if not _is_public_record_allowed(node):
                return None
            out_d: Dict[str, Any] = {}
            for k, v in node.items():
                if k in ("raw_full_text", "_linking_excerpt"):
                    continue
                if k == "short_excerpt" and isinstance(v, str):
                    if _DOSSIER_INTERNAL_EXT_RE.search(v):
                        continue
                    out_d[k] = v if len(v) <= PUBLIC_EXCERPT_MAX_CHARS else (v[: PUBLIC_EXCERPT_MAX_CHARS - 1] + "…")
                    continue
                if isinstance(v, str) and _DOSSIER_INTERNAL_EXT_RE.search(v):
                    out_d[k] = None
                    continue
                cleaned = _walk(v)
                if cleaned is not None or v is None:
                    out_d[k] = cleaned
            return out_d
        if type(node) is list:
            out_l: List[Any] = []
            for item in node:
                if (type(item) is dict or isinstance(item, Mapping)) and not _is_public_record_allowed(item):
                    continue
                cleaned_item = _walk(item)
                if cleaned_item is not None or item is None:
                    out_l.append(cleaned_item)
            return out_l
        if isinstance(node, str) and _DOSSIER_INTERNAL_EXT_RE.search(node):
            return None
        return copy.deepcopy(node)

    return _walk(payload)


def _scrub_stat_value(val: Any, blocked_keys: set[str]) -> Any:
    tv = type(val)
    if val is None or tv is int or tv is float or tv is str or tv is bool:
        return val
    if tv is dict or isinstance(val, Mapping):
        return {
            sk: _scrub_stat_value(sv, blocked_keys)
            for sk, sv in val.items()
            if sk not in blocked_keys and not (sk if type(sk) is str else str(sk)).endswith("_sha256")
        }
    if tv is list:
        return [_scrub_stat_value(item, blocked_keys) for item in val]
    if tv is tuple:
        return [_scrub_stat_value(item, blocked_keys) for item in val]
    return copy.deepcopy(val)


def project_public_stat_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Strip internal provenance, hashes, raw_metrics, and identity_resolution from stats."""
    blocked_keys = {"provenance", "raw_metrics", "identity_resolution", "rights"}
    return _scrub_stat_value(row, blocked_keys)


def _sanitize_value_for_tier(value: Any, tier: str) -> Any:
    """Recursively scrub internal-only fields, filenames, and quote spans per tier."""
    if tier_allows_internal(tier):
        return copy.deepcopy(value)

    tval = type(value)
    if value is None or tval is int or tval is float or tval is bool:
        return value

    allow_quotes = tier_allows_quote_spans(tier)

    if tval is str:
        if "." in value and _INTERNAL_FILE_EXT_RE.search(value):
            return None
        for marker in _INTERNAL_MARKER_SUBSTRINGS:
            if marker in value:
                return None
        return value

    if tval is list:
        cleaned_list = []
        for item in value:
            cleaned = _sanitize_value_for_tier(item, tier)
            if cleaned is not None:
                cleaned_list.append(cleaned)
        return cleaned_list

    if tval is dict:
        # Drop objects explicitly tagged as NEEDS_SOURCE / INTERNAL_CLUE
        status_val = str(value.get("status") or value.get("verification_status") or "").strip().upper()
        if status_val in ("NEEDS_SOURCE", "INTERNAL_CLUE"):
            return None

        cleaned_dict: Dict[str, Any] = {}
        is_pub = (tier == "public") or (str(tier or "").strip().lower() == "public")
        for k, v in value.items():
            k_low = k.lower() if type(k) is str else str(k).lower()
            if k_low in (
                "internal_verbatim_or_note",
                "internal_clue",
                "needs_source_note",
                "attribute_provenance",
                "provenance",
                "source_file",
                "raw_full_text",
                "_linking_excerpt",
            ):
                continue
            if "internal" in k_low or "needs_source" in k_low:
                continue
            if not allow_quotes and k_low in ("quote_anchors", "quote_span"):
                continue

            cleaned_v = _sanitize_value_for_tier(v, tier)
            if (
                is_pub
                and k_low == "short_excerpt"
                and type(cleaned_v) is str
                and len(cleaned_v) > PUBLIC_EXCERPT_MAX_CHARS
            ):
                cleaned_v = cleaned_v[: PUBLIC_EXCERPT_MAX_CHARS - 1] + "…"
            if cleaned_v is None and (type(v) is str or type(v) is dict):
                # Stripped internal/filename string or NEEDS_SOURCE/INTERNAL_CLUE nested dict
                continue
            cleaned_dict[k] = cleaned_v
        return cleaned_dict

    return value


def _extract_https_urls(obj: Any) -> List[str]:
    urls: List[str] = []
    seen: Set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            s = node.strip()
            if s.startswith("https://") and s not in seen:
                seen.add(s)
                urls.append(s)
        elif isinstance(node, Mapping):
            for v in node.values():
                _walk(v)
        elif isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)

    _walk(obj)
    return urls


import copy
from typing import Any, Dict, List, Mapping, Optional

TRACKED_DATASET_ATTRS = frozenset({
    "persons", "bio_profiles", "organizations", "master_rows", "foreign_rows",
    "season_stats", "game_logs", "match_results", "club_season_standings",
    "content_envelopes", "social_posts", "news_articles", "roster_ledger",
    "raw_injury_availability_events", "injury_availability_events", "official_events",
    "stories", "club_honors", "operational_checkpoint", "coverage_ledger", "changes_ledger",
    "roster_change_events", "registration_time_slices",
})


class _TrackedDict(dict):
    """Dict subclass bumping a shared dataset epoch counter on any in-place mutation (REQ-282 P2-01)."""
    __slots__ = ("_epoch_cell",)

    def __init__(self, *args: Any, _epoch_cell: Optional[List[int]] = None, **kwargs: Any) -> None:
        object.__setattr__(self, "_epoch_cell", _epoch_cell if _epoch_cell is not None else [0])
        super().__init__(*args, **kwargs)

    def __setitem__(self, k: Any, v: Any) -> None:
        super().__setitem__(k, wrap_tracked_container(v, self._epoch_cell))
        self._epoch_cell[0] += 1

    def __delitem__(self, k: Any) -> None:
        super().__delitem__(k)
        self._epoch_cell[0] += 1

    def pop(self, *args: Any) -> Any:
        had = len(args) >= 1 and args[0] in self
        res = super().pop(*args)
        if had:
            self._epoch_cell[0] += 1
        return res

    def popitem(self) -> Any:
        res = super().popitem()
        self._epoch_cell[0] += 1
        return res

    def clear(self) -> None:
        if len(self) > 0:
            super().clear()
            self._epoch_cell[0] += 1

    def setdefault(self, k: Any, default: Any = None) -> Any:
        if k not in self:
            self[k] = default
        return self[k]

    def update(self, *args: Any, **kwargs: Any) -> None:
        other = dict(*args, **kwargs)
        for k, v in other.items():
            super().__setitem__(k, wrap_tracked_container(v, self._epoch_cell))
        if other:
            self._epoch_cell[0] += 1

    def __ior__(self, other: Any) -> "_TrackedDict":
        items = other.items() if isinstance(other, Mapping) else other
        changed = False
        for k, v in items:
            super().__setitem__(k, wrap_tracked_container(v, self._epoch_cell))
            changed = True
        if changed:
            self._epoch_cell[0] += 1
        return self

    def copy(self) -> Dict[str, Any]:
        return dict(self)

    def __deepcopy__(self, memo: Any) -> Dict[str, Any]:
        return {copy.deepcopy(k, memo): copy.deepcopy(v, memo) for k, v in self.items()}


class _TrackedList(list):
    """List subclass bumping a shared dataset epoch counter on any in-place mutation (REQ-282 P2-01)."""
    __slots__ = ("_epoch_cell",)

    def __init__(self, iterable: Any = (), *, _epoch_cell: Optional[List[int]] = None) -> None:
        object.__setattr__(self, "_epoch_cell", _epoch_cell if _epoch_cell is not None else [0])
        super().__init__(iterable)

    def __setitem__(self, idx: Any, val: Any) -> None:
        wrapped = [wrap_tracked_container(x, self._epoch_cell) for x in val] if isinstance(idx, slice) else wrap_tracked_container(val, self._epoch_cell)
        super().__setitem__(idx, wrapped)
        self._epoch_cell[0] += 1

    def __delitem__(self, idx: Any) -> None:
        super().__delitem__(idx)
        self._epoch_cell[0] += 1

    def append(self, val: Any) -> None:
        super().append(wrap_tracked_container(val, self._epoch_cell))
        self._epoch_cell[0] += 1

    def extend(self, iterable: Any) -> None:
        items = [wrap_tracked_container(x, self._epoch_cell) for x in iterable]
        super().extend(items)
        if items:
            self._epoch_cell[0] += 1

    def insert(self, idx: int, val: Any) -> None:
        super().insert(idx, wrap_tracked_container(val, self._epoch_cell))
        self._epoch_cell[0] += 1

    def pop(self, *args: Any) -> Any:
        res = super().pop(*args)
        self._epoch_cell[0] += 1
        return res

    def remove(self, val: Any) -> None:
        super().remove(val)
        self._epoch_cell[0] += 1

    def clear(self) -> None:
        if len(self) > 0:
            super().clear()
            self._epoch_cell[0] += 1

    def sort(self, *args: Any, **kwargs: Any) -> None:
        super().sort(*args, **kwargs)
        self._epoch_cell[0] += 1

    def reverse(self) -> None:
        super().reverse()
        self._epoch_cell[0] += 1

    def __iadd__(self, iterable: Any) -> "_TrackedList":
        self.extend(iterable)
        return self

    def __imul__(self, n: int) -> "_TrackedList":
        orig_len = len(self)
        super().__imul__(n)
        if n > 1 and orig_len > 0:
            for i in range(orig_len, len(self)):
                list.__setitem__(self, i, wrap_tracked_container(copy.deepcopy(self[i]), self._epoch_cell))
        if len(self) != orig_len:
            self._epoch_cell[0] += 1
        return self

    def copy(self) -> List[Any]:
        return list(self)

    def __deepcopy__(self, memo: Any) -> List[Any]:
        return [copy.deepcopy(x, memo) for x in self]


def wrap_tracked_container(val: Any, epoch_cell: List[int]) -> Any:
    if type(val) is dict or isinstance(val, _TrackedDict):
        td = _TrackedDict(_epoch_cell=epoch_cell)
        for k, v in val.items():
            dict.__setitem__(td, k, wrap_tracked_container(v, epoch_cell))
        return td
    if type(val) is list or isinstance(val, _TrackedList):
        return _TrackedList((wrap_tracked_container(x, epoch_cell) for x in val), _epoch_cell=epoch_cell)
    return val


_INACTIVE_ROSTER_STATUSES = frozenset({
    "DEPARTED", "DEPARTED_OR_TRANSFERRED", "WAIVED", "TRANSFERRED", "CANCELLED", "CANCELED",
    "DELETED", "REVOKED", "UNREGISTERED", "SUPERSEDED", "RETIRED", "INACTIVE", "HISTORICAL",
    "取消注册", "撤销注册", "离队", "裁掉", "退役", "转会",
})
_EN_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})


def _expand_season_range(s_start: str, s_end: str) -> List[str]:
    m1, m2 = re.match(r"^(\d{4})-\d{4}$", s_start.strip()), re.match(r"^(\d{4})-\d{4}$", s_end.strip())
    if not (m1 and m2):
        return [s for s in (s_start.strip(), s_end.strip()) if s]
    y1, y2 = int(m1.group(1)), int(m2.group(1))
    return [s_start.strip(), s_end.strip()] if (y2 < y1 or (y2 - y1) > 25) else [f"{yr}-{yr + 1}" for yr in range(y1, y2 + 1)]


def _infer_cba_season_from_ymd(raw: Any) -> str:
    m = re.match(r"^(\d{4})-(\d{2})", str(raw or "").strip())
    if not m:
        return ""
    yr, mo = int(m.group(1)), int(m.group(2))
    return f"{yr}-{yr + 1}" if mo >= 9 else f"{yr - 1}-{yr}"


def _extract_row_epoch(row: Mapping[str, Any], keys: Sequence[str]) -> Optional[float]:
    from datetime import datetime, timezone
    for k in keys:
        txt = str(row.get(k) or "").strip()
        if not txt:
            continue
        norm = txt[:-1] + "+00:00" if txt.endswith(("Z", "z")) else txt
        for cand in (norm, txt[:10] if len(txt) >= 10 else ""):
            if not cand:
                continue
            try:
                dt = datetime.fromisoformat(cand)
                dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
                return dt.timestamp()
            except ValueError:
                continue
    return None


def _row_has_inactive_status(row: Mapping[str, Any]) -> bool:
    if row.get("is_current_active") is False or row.get("superseded") is True:
        return True
    for k in ("status", "status_code", "registration_status", "registration_status_raw", "movement_category", "tenure_status", "display_status"):
        v = str(row.get(k) or "").strip().upper()
        if v and (v in _INACTIVE_ROSTER_STATUSES or any(tok in v for tok in ("CANCELLED", "CANCELED", "WAIVED", "DEPARTED", "取消注册", "撤销注册"))):
            return True
    return False


def _is_pub_rec(row: Mapping[str, Any]) -> bool:
    return record_visible_to_tier(row, "public") and _is_public_record_allowed(row)


def _is_pub_stat(row: Mapping[str, Any]) -> bool:
    return stat_visible_to_tier(row, "public") and _is_public_record_allowed(row)
