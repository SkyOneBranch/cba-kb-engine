"""Redacted demand-ledger (`cba-kb.demand-ledger.v1`) for REQ-251 P0-E3.

Records normalized, redacted MCP misses (unknown person / unloaded club / missing season)
and early social injury/signing signals into `demand_ledger.jsonl` with idempotent
`hit_count` aggregation and zero plaintext credentials or private UIDs.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .common import atomic

DEMAND_LEDGER_SCHEMA = "cba-kb.demand-ledger.v1"
_SECRET_LIKE_RE = re.compile(
    r"(?:synth-|ghp_|sk-|dt-uid-|JOB-|[A-Za-z0-9_./+~=-]{32,}|"
    r"(?:password|passwd|pwd|secret|token|api[_-]?key|authorization|cookie)\s*[:=]\s*\S+|"
    r"\bbearer\s+\S+)",
    re.IGNORECASE,
)


def normalize_and_redact_query_key(raw_query: str) -> str:
    """Normalize query text and strip any credential/token-shaped substrings."""
    text = re.sub(r"\s+", " ", str(raw_query or "").strip())
    if not text:
        return "empty_query"
    if _SECRET_LIKE_RE.search(text):
        return "[REDACTED_KEY]"
    return text[:120]


def load_demand_ledger(ledger_path: Path | str) -> List[Dict[str, Any]]:
    p = Path(ledger_path)
    if not p.is_file():
        return []
    out: List[Dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        obj = json.loads(s)
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _ledger_lock(path: Path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    handle = os.fdopen(fd, "a+b")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        handle.close()
        raise ValueError("INVALID_DEMAND_LOCK")
    return handle


def record_demand_miss(
    ledger_path: Path | str,
    *,
    query_key: str,
    miss_reason: str,
    club_hint: Optional[str] = None,
    season_hint: Optional[str] = None,
    signal_kind: Optional[str] = None,
    query_type: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Idempotently aggregate a redacted demand miss/signal into `demand_ledger.jsonl`."""
    p = Path(ledger_path)
    norm_key = normalize_and_redact_query_key(query_key)
    reason = str(miss_reason or "UNKNOWN_MISS").strip().upper()
    clean_club = normalize_and_redact_query_key(club_hint) if club_hint else ""
    clean_season = str(season_hint or "").strip()[:16]
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    ts = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    p.parent.mkdir(parents=True, exist_ok=True)
    with _ledger_lock(p.with_suffix(p.suffix + ".lock")) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = load_demand_ledger(p)
        _export_demands(p, entries)
        matched: Optional[Dict[str, Any]] = None
        for entry in entries:
            if (
                entry.get("schema") == DEMAND_LEDGER_SCHEMA
                and entry.get("query_key_normalized") == norm_key
                and entry.get("miss_reason") == reason
                and (entry.get("club_hint") or "") == clean_club
                and (entry.get("season_hint") or "") == clean_season
                and entry.get("query_type") in (None, query_type)
            ):
                matched = entry
                break

        if matched is not None:
            matched["hit_count"] = int(matched.get("hit_count") or 1) + 1
            matched["last_seen_utc"] = ts
            if signal_kind:
                matched["signal_kind"] = str(signal_kind).strip().upper()
            result_entry = matched
        else:
            result_entry = {
                "schema": DEMAND_LEDGER_SCHEMA,
                "query_key_normalized": norm_key,
                "miss_reason": reason,
                "club_hint": clean_club or None,
                "season_hint": clean_season or None,
                "signal_kind": str(signal_kind).strip().upper() if signal_kind else None,
                "first_seen_utc": ts,
                "last_seen_utc": ts,
                "hit_count": 1,
            }
            entries.append(result_entry)

        if query_type is not None:
            request_key = json.dumps([query_type, norm_key, reason, clean_club, clean_season], ensure_ascii=False)
            result_entry["query_type"] = query_type
            result_entry["demand_id"] = "demand-" + hashlib.sha256(request_key.encode()).hexdigest()[:24]
            if re.fullmatch(r"(?:PERS|ORG)-[A-Za-z0-9-]{1,64}", norm_key):
                result_entry["subject_ref"] = norm_key
        payload = "\n".join(json.dumps(e, ensure_ascii=False, sort_keys=True) for e in entries) + "\n"
        atomic(p, payload.encode("utf-8"))
        _export_demands(p, [result_entry])
        return result_entry


_DEMAND_EXPORT_FIELDS = (
    "schema", "demand_id", "query_type", "subject_ref", "miss_reason", "season_hint",
    "first_seen_utc", "last_seen_utc", "hit_count",
)


def _export_demands(ledger: Path, rows: list[dict]) -> None:
    """Project the local committed counts while holding the aggregate lock."""
    from .identity_links import jsonl_bytes, jsonl_rows

    candidates = [
        {key: row.get(key) for key in _DEMAND_EXPORT_FIELDS}
        for row in rows if row.get("demand_id") and row.get("query_type")
    ]
    if not candidates:
        return
    target = ledger.parent / "handoff" / "demand_ledger.jsonl"
    target.parent.mkdir(exist_ok=True)
    if target.parent.is_symlink():
        raise ValueError("INVALID_DEMAND_HANDOFF")
    descriptor = os.open(target, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(descriptor, "a+b") as handle:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("INVALID_DEMAND_HANDOFF")
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        contents = handle.read()
        complete_end = contents.rfind(b"\n") + 1
        # Hard 1 MiB cap checked per encoded record (`current_bytes + len(chunk) <= 1_048_576`)
        seen = {(row["demand_id"], row["hit_count"]) for row in jsonl_rows(contents[:complete_end])}
        if complete_end != len(contents):
            handle.truncate(complete_end)
        current_bytes = complete_end
        for row in candidates:
            key = row["demand_id"], row["hit_count"]
            if key not in seen:
                chunk = jsonl_bytes([row])
                if current_bytes + len(chunk) > 1_048_576:
                    break
                handle.write(chunk)
                current_bytes += len(chunk)
                seen.add(key)
        handle.flush()
        os.fsync(descriptor)


_RECEIPT_PRODUCERS = {"COLLECTED": "collector", "PUBLISHED": "collector", "LOADED": "engine", "HIT": "engine"}


def normalize_demand_receipts(blob: bytes) -> bytes:
    """Canonicalize repeated deliveries and reject an ambiguous receipt key."""
    from .identity_links import jsonl_bytes, jsonl_rows

    unique = {}
    for row in jsonl_rows(blob):
        demand, attempt, stage = (row.get(key) for key in ("demand_id", "attempt_id", "stage"))
        if (
            not isinstance(demand, str) or not re.fullmatch(r"demand-[A-Za-z0-9_-]{1,80}", demand)
            or type(attempt) is not int or attempt < 1
            or not isinstance(stage, str) or stage not in _RECEIPT_PRODUCERS
            or row.get("producer") != _RECEIPT_PRODUCERS[stage]
            or row.get("status") not in ("SUCCEEDED", "FAILED")
        ):
            raise ValueError("INVALID_DEMAND_RECEIPT")
        key = demand, attempt, stage
        if key in unique and unique[key] != row:
            raise ValueError("CONFLICTING_DEMAND_RECEIPT")
        unique[key] = row
    return jsonl_bytes([unique[key] for key in sorted(unique)])


_RECEIPT_FIELDS = frozenset({
    "demand_id", "attempt_id", "stage", "status", "producer", "result_ref",
    "updated_at", "error_code", "shard_manifest_sha256",
})


def ingest_demand_receipts(blob: bytes) -> tuple[bytes, dict[str, int]]:
    """Adapt external receipt lines before running the canonical validator."""
    from collections import Counter
    from .identity_links import jsonl_bytes

    reasons = Counter()
    rows = []
    for line in blob.split(b"\n"):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            reasons["INVALID_JSON"] += 1
            continue
        if isinstance(row, dict) and (
            "stage" in row or row.get("status") in ("SUCCEEDED", "FAILED")
        ):
            rows.append({key: value for key, value in row.items() if key in _RECEIPT_FIELDS})
        elif isinstance(row, dict) and row.get("status") in ("COLLECTED", "PUBLISHED"):
            reasons[f'EXTERNAL_{row["status"]}'] += 1
        else:
            reasons["UNKNOWN_FORMAT"] += 1
    return normalize_demand_receipts(jsonl_bytes(rows)), dict(reasons)


def record_supply_stage(
    ledger_path: Path, *, demand_ids: set[str], published: list[dict], snapshot_digest: str, stage: str,
) -> None:
    """Record a load or a subsequent successful query on the same snapshot."""
    from .identity_links import jsonl_bytes, jsonl_rows

    matching = [row for row in published if row["demand_id"] in demand_ids]
    if not matching:
        return
    path = ledger_path.with_name("engine_demand_receipts.jsonl")
    with _ledger_lock(path.with_suffix(".lock")) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = jsonl_rows(path.read_bytes()) if path.is_file() else []
        seen = {(row["demand_id"], row["attempt_id"], row["stage"]): row for row in previous}
        updated = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        additions = []
        for row in matching:
            demand, attempt = row["demand_id"], row["attempt_id"]
            if (demand, attempt, stage) in seen:
                continue
            loaded = seen.get((demand, attempt, "LOADED"), {})
            if stage == "HIT" and (
                loaded.get("shard_manifest_sha256") != snapshot_digest or loaded.get("status") != "SUCCEEDED"
            ):
                continue
            additions.append({
                "demand_id": demand, "attempt_id": attempt, "stage": stage, "status": "SUCCEEDED",
                "producer": "engine", "updated_at": updated, "result_ref": row.get("result_ref"),
                "shard_manifest_sha256": snapshot_digest,
            })
        if additions:
            atomic(path, jsonl_bytes([*previous, *additions]))
