"""Evidence-bound identity links and append-only revocation history."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat

from .common import atomic
from .file_handoff import original_digest, read_member, snapshot_paths, validate_originals
from .known_time import HistoricalCutoff, known_instant

LINK_SCHEMA = "cba-kb.identity-link.v1"
SYSTEMS = frozenset({"CBA_PLAYER_ID", "FIBA_ID", "NCAA_ID", "WIKIDATA_QID", "DOUYIN_SEC_UID", "XHS_USER_ID"})
CONFIRMED = frozenset({"AUTHORITATIVE_ID", "DOB_CLUB_CORROBORATED"})
HEX_DIGEST = re.compile(r"[a-f0-9]{64}")


def jsonl_rows(blob: bytes) -> list[dict]:
    rows = []
    for line in blob.splitlines():
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("EXPECTED_JSONL_OBJECT")
            rows.append(row)
    return rows


def jsonl_bytes(rows: list[dict]) -> bytes:
    return b"".join(json.dumps(row, ensure_ascii=False, sort_keys=True).encode() + b"\n" for row in rows)


def original_verified(files: Mapping[str, bytes], digest: object) -> bool:
    if not isinstance(digest, str) or not HEX_DIGEST.fullmatch(digest):
        return False
    originals = [value for path, value in files.items() if original_digest(path) == digest]
    return bool(originals) and all(hashlib.sha256(data).hexdigest() == digest for data in originals)


EVIDENCE_RECEIPT = "verified_originals.json"


def evidence_row_fingerprint(row: Mapping) -> str:
    return hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def evidence_verified(
    files: Mapping[str, bytes], row: Mapping, field: str, validated_rows: frozenset[str] = frozenset(),
) -> bool:
    return original_verified(files, row.get(field)) or (
        bool(validated_rows) and evidence_row_fingerprint(row) in validated_rows
    )


def _link_key(row: Mapping) -> tuple[str, str, str] | None:
    system, external, uid = (row.get(k) for k in ("external_system", "external_id", "person_uid"))
    if not isinstance(system, str) or system not in SYSTEMS:
        return None
    if not isinstance(external, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", external):
        return None
    if system == "WIKIDATA_QID" and not re.fullmatch(r"Q[1-9][0-9]*", external):
        return None
    if not isinstance(uid, str) or not uid.startswith("PERS-"):
        return None
    return system, external, uid


def revocation_key(row: Mapping) -> tuple[str, str, str]:
    key = _link_key(row)
    operated = row.get("operated_at")
    valid_time = (
        "operated_at" not in row and row.get("status") in {"UNMERGED", "REVOKED"}
        or known_instant(operated) is not None and operated.endswith(("Z", "+00:00"))
    )
    if key is None or not valid_time or ("link_id" in row and not isinstance(row["link_id"], str)):
        raise ValueError("INVALID_IDENTITY_REVOCATION")
    return key


def _confirmed_link(row: Mapping, files: Mapping[str, bytes], validated_rows: frozenset[str] = frozenset()) -> bool:
    confidence = row.get("confidence_tier")
    return (
        row.get("schema") == LINK_SCHEMA and _link_key(row) is not None
        and isinstance(row.get("link_id"), str) and bool(row["link_id"])
        and isinstance(confidence, str) and confidence in CONFIRMED
        and known_instant(row.get("known_time")) is not None
        and evidence_verified(files, row, "evidence_sha256", validated_rows)
    )


class IdentityLinks:
    def __init__(self, files: Mapping[str, bytes], validated_rows: frozenset[str] = frozenset()) -> None:
        self._by_external: dict[tuple[str, str], list[dict]] = defaultdict(list)
        self._revocations = set()
        self._managed = set()
        self._revoked_ids = set()
        rows = jsonl_rows(files.get("identity_links.jsonl", b""))
        revocations = jsonl_rows(files.get("identity_unmerge_ledger.jsonl", b""))
        revocations.extend(row for row in rows if row.get("status") in ("UNMERGED", "REVOKED") or "operated_at" in row)
        for row in revocations:
            if "decision_id" in row and "external_system" not in row:
                continue
            key = revocation_key(row)
            self._revocations.add(key)
            self._managed.add(key[:2])
            link_id = row.get("link_id")
            if isinstance(link_id, str):
                self._revoked_ids.add(link_id)
        for row in rows:
            key = _link_key(row)
            if key is None or row.get("schema") != LINK_SCHEMA:
                continue
            self._managed.add(key[:2])
            if key in self._revocations or row.get("status") != "ACTIVE":
                continue
            if _confirmed_link(row, files, validated_rows) and row["link_id"] not in self._revoked_ids:
                self._by_external[key[:2]].append(row)

    def retains_revocations(self, previous: "IdentityLinks | None") -> bool:
        return previous is None or (
            self._revocations.issuperset(previous._revocations) and self._revoked_ids.issuperset(previous._revoked_ids)
        )

    def manages(self, system: str, external: str) -> bool:
        return (system, external) in self._managed

    def lookup(self, system: str, external: str, cutoff: HistoricalCutoff | None = None) -> set[str]:
        return {
            row["person_uid"] for row in self._by_external.get((system, external), ())
            if cutoff is None or cutoff.includes(row.get("known_time"))
        }


def _authorize(acl: Path | None) -> str:
    credential = os.environ.get("CBA_KB_IDENTITY_ADMIN_TOKEN", "")
    if acl is None or not credential:
        raise ValueError("IDENTITY_ADMIN_REQUIRED")
    expected_acl = os.environ.get("CBA_KB_IDENTITY_ADMIN_ACL")
    if expected_acl and acl.resolve() != Path(expected_acl).resolve():
        raise ValueError("IDENTITY_ADMIN_REQUIRED")
    fd = os.open(acl, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        mode = os.fstat(handle.fileno())
        if not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
            raise ValueError("IDENTITY_ADMIN_REQUIRED")
        document = json.load(handle)
    tokens = document.get("bearer_tokens", {}) if isinstance(document, dict) else None
    if not isinstance(tokens, dict):
        raise ValueError("IDENTITY_ADMIN_REQUIRED")
    for key, identity in tokens.items():
        if isinstance(identity, dict) and hmac.compare_digest(credential.encode(), key.encode()) and identity.get("role") == "owner":
            actor = identity.get("actor_ref")
            if isinstance(actor, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", actor):
                return actor
    raise ValueError("IDENTITY_ADMIN_REQUIRED")


def mutate_identity(
    root: Path, acl: Path | None, *, link_file: Path | None = None,
    link_id: str | None = None, reason: str | None = None, require_pinned_acl: bool = False,
) -> dict:
    if not os.environ.get("CBA_KB_IDENTITY_ADMIN_ACL"):
        # Managed instances must pin their ACL in deployment configuration.
        local_acl = root.resolve().parent / "operator-acl.json"
        if require_pinned_acl or os.environ.get("CBA_KB_INSTANCE_ROOT") or acl is None or acl.absolute() != local_acl:
            raise ValueError("IDENTITY_ADMIN_REQUIRED")
    actor = _authorize(acl)
    if not root.is_dir() or root.is_symlink():
        raise ValueError("INVALID_INSTANCE_DIRECTORY")
    root_stat = root.stat()
    if root_stat.st_uid != os.geteuid() or root_stat.st_mode & 0o022:
        raise ValueError("IDENTITY_STORE_NOT_OWNER_CONTROLLED")
    link_path, audit_path = root / "identity_links.jsonl", root / "identity_unmerge_ledger.jsonl"
    fd = os.open(root / ".identity-links.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if link_path.is_symlink() or audit_path.is_symlink():
            raise ValueError("INVALID_IDENTITY_STORE")
        links = jsonl_rows(link_path.read_bytes()) if link_path.exists() else []
        audits = jsonl_rows(audit_path.read_bytes()) if audit_path.exists() else []
        revoked = audits + [
            row for row in links if row.get("status") == "UNMERGED" or "operated_at" in row
        ]
        keys = {revocation_key(row) for row in revoked}
        evidence = root / "evidence"
        if evidence.is_symlink() or (evidence.exists() and not evidence.is_dir()):
            raise ValueError("INVALID_EVIDENCE_DIRECTORY")
        evidence_paths = list(snapshot_paths(evidence)) if evidence.is_dir() else []
        originals = {
            f"evidence/{relative}": read_member(evidence, relative)
            for relative in evidence_paths if original_digest(f"evidence/{relative}") is not None
        }
        validate_originals(originals)
        if link_file is not None:
            link = json.loads(link_file.read_bytes())
            if not isinstance(link, dict):
                raise ValueError("INVALID_IDENTITY_LINK")
            if not _confirmed_link(link, originals) or link.get("status") != "ACTIVE":
                raise ValueError("UNVERIFIED_IDENTITY_LINK")
            if _link_key(link) in keys or any(row.get("link_id") == link["link_id"] for row in revoked):
                raise ValueError("IDENTITY_LINK_REVOKED")
            matches = [prior for prior in links if prior.get("link_id") == link["link_id"]]
            if matches and matches != [link]:
                raise ValueError("IDENTITY_LINK_ID_CONFLICT")
            if not matches:
                atomic(link_path, jsonl_bytes([*links, link]))
            return {"link_id": link["link_id"], "status": "ACTIVE"}
        if not reason or not re.fullmatch(r"[A-Z0-9_]{1,64}", reason):
            raise ValueError("INVALID_UNMERGE_REASON")
        previous = next((entry for entry in audits if entry.get("link_id") == link_id), None)
        if previous is not None:
            return {"link_id": link_id, "status": "UNMERGED"}
        link = next((entry for entry in links if entry.get("link_id") == link_id), None)
        if link is None or _link_key(link) is None:
            raise ValueError("UNKNOWN_IDENTITY_LINK")
        system, external, person_uid = _link_key(link)
        audit = {
            "link_id": link_id, "external_system": system, "external_id": external, "person_uid": person_uid,
            "operated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "reason": reason, "actor_ref": actor,
        }
        atomic(audit_path, audit_path.read_bytes() + jsonl_bytes([audit]) if audit_path.exists() else jsonl_bytes([audit]))
        return {"link_id": link_id, "status": "UNMERGED"}
