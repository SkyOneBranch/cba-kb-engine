"""Per-club sharded cloud bundle builder & <1s loader (REQ-251 P0-E3).

100% Python stdlib.
Builds and loads:
- `shard_manifest.json` (`cba-kb.shard-manifest.v1`)
- `shared_core.tar.gz` (cross-club `person_registry.json`, `organization_profiles.json`,
  `person_bio_profiles.json`, `operational_checkpoint.json`, `coverage_ledger.json`, etc.)
- `shards/<org_id>.tar.gz` (per-club stats, roster ledger, stories, social, club_pack/context)
Enforces SHA-256 verification, path traversal/symlink rejection, and zero secret/ACL/audio-video.
"""
from __future__ import annotations

import gc
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import stat
import tarfile
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .common import atomic, canonical_json_bytes, publish_directory
from .identity_links import EVIDENCE_RECEIPT

SHARD_MANIFEST_SCHEMA = "cba-kb.shard-manifest.v1"
_FORBIDDEN_KEYWORDS = ("mcp_acl", "secret", "token")
_FORBIDDEN_MEDIA_EXTS = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".mp3", ".wav", ".m4a", ".aac")


def refresh_rights_path(output: Path) -> Path:
    return output.with_name(f".{output.name}.refresh-revocations")


def _resolve_same_uid_dir_symlink(path: Path) -> Path:
    if path.is_symlink():
        if os.lstat(path).st_uid != os.geteuid():
            raise ValueError("UNSAFE_OUTPUT_SYMLINK_OWNER")
        resolved = path.resolve(strict=True)
        if not resolved.is_dir():
            raise ValueError("UNSAFE_OUTPUT_SYMLINK_TARGET")
        return resolved
    return path


def local_public_rights_generation(output: Path) -> str | None:
    from .file_handoff import read_member

    locator = refresh_rights_path(_resolve_same_uid_dir_symlink(output))
    try:
        payload = read_member(locator.parent, locator.name)
    except FileNotFoundError:
        return None
    return hashlib.sha256(payload).hexdigest()


def _resolve_readable_attestation_key_target(path: Path) -> Path:
    if path.is_symlink():
        l_st = os.lstat(path)
        if l_st.st_uid != os.geteuid():
            raise ValueError("UNSAFE_SHARD_ATTESTATION_KEY")
        return path.resolve(strict=True)
    return path


def _read_attestation_key_file(path: Path) -> bytes:
    target = _resolve_readable_attestation_key_target(path)
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        current = os.fstat(stream.fileno())
        if not stat.S_ISREG(current.st_mode) or current.st_uid != os.geteuid() or current.st_mode & 0o077:
            raise ValueError("UNSAFE_SHARD_ATTESTATION_KEY")
        key = stream.read(4096)
    if len(key) == 32:
        return key
    stripped = key.strip()
    if len(stripped) < 16:
        raise ValueError("INVALID_SHARD_ATTESTATION_KEY")
    return hashlib.sha256(stripped).digest()


def find_shard_attestation_key(
    shard_dir: Path | str | None,
    *,
    manifest: dict | None = None,
    allow_sibling_fallback: bool = False,
) -> bytes | None:
    """Discover and validate the shard attestation key for any shard directory name.

    By default (`allow_sibling_fallback=False`), only explicit env var or exact-path
    sidecar keys bound to `shard_dir` are accepted so sibling instances cannot cross-match.
    Public-only legacy attestation callers (when no `internal_overlay.tar.gz` is present)
    may opt into `allow_sibling_fallback=True`.
    """
    setting = os.environ.get("CBA_KB_SHARD_ATTESTATION_KEY_FILE")
    if setting:
        return _read_attestation_key_file(Path(setting))
    if shard_dir is None:
        return None
    root = Path(shard_dir)
    candidates = [
        root / ".shard-attestation-key",
        root.parent / f".{root.name}.shard-attestation-key",
    ]
    if root.name == "shards":
        candidates.append(root.parent.parent / f".{root.parent.name}.shard-attestation-key")
        if root.parent.is_symlink() and os.lstat(root.parent).st_uid == os.geteuid():
            rp = root.parent.resolve(strict=True)
            candidates.append(rp.parent / f".{rp.name}.shard-attestation-key")
    for cand in candidates:
        try:
            return _read_attestation_key_file(cand)
        except FileNotFoundError:
            continue
    if allow_sibling_fallback and manifest is not None and isinstance(manifest.get("engine_attestation"), str):
        for cand in sorted(root.parent.glob(".*.shard-attestation-key")):
            try:
                key = _read_attestation_key_file(cand)
            except (FileNotFoundError, OSError, ValueError):
                continue
            if _is_attested(manifest, key):
                return key
    return None


def refresh_attestation_key(
    output: Path | None,
    *,
    create: bool = False,
    key_file: Optional[Path | str] = None,
) -> bytes | None:
    """Read the operator-owned signing key outside the published artifact."""
    explicit_setting = str(key_file).strip() if key_file is not None and str(key_file).strip() else ""
    setting = explicit_setting or os.environ.get("CBA_KB_SHARD_ATTESTATION_KEY_FILE")
    if not setting and output is None:
        return None
    path = Path(setting) if setting else output.parent / f".{output.name}.shard-attestation-key"
    if output is not None and (path.resolve() == output.resolve() or output.resolve() in path.resolve().parents):
        raise ValueError("ATTESTATION_KEY_INSIDE_OUTPUT")
    try:
        read_target = _resolve_readable_attestation_key_target(path)
        if output is not None and (read_target.resolve() == output.resolve() or output.resolve() in read_target.resolve().parents):
            raise ValueError("ATTESTATION_KEY_INSIDE_OUTPUT")
        fd = os.open(read_target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if not create or setting:
            if setting:
                raise
            return None
        key = secrets.token_bytes(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(key)
            stream.flush()
            os.fsync(stream.fileno())
        return key
    with os.fdopen(fd, "rb") as stream:
        current = os.fstat(stream.fileno())
        if not stat.S_ISREG(current.st_mode) or current.st_uid != os.geteuid() or current.st_mode & 0o077:
            raise ValueError("UNSAFE_SHARD_ATTESTATION_KEY")
        key = stream.read(4096)
    if len(key) == 32:
        return key
    stripped = key.strip()
    if len(stripped) < 16:
        raise ValueError("INVALID_SHARD_ATTESTATION_KEY")
    return hashlib.sha256(stripped).digest()


def _attestation(manifest: Mapping, key: bytes) -> str:
    return hmac.new(key, canonical_json_bytes({
        field: value for field, value in manifest.items() if field != "engine_attestation"
    }), hashlib.sha256).hexdigest()


def _is_attested(manifest: dict, key: bytes | None) -> bool:
    signature = manifest.get("engine_attestation")
    return bool(key and isinstance(signature, str) and re.fullmatch(r"[0-9a-f]{64}", signature)
                and hmac.compare_digest(signature, _attestation(manifest, key)))


_INTERNAL_OVERLAY_FILENAME = "internal_overlay.tar.gz"
_COMBINE_OVERLAY_FILES = frozenset({"physical_combine_metrics.jsonl", "physical_combine_metrics.json"})
_SPLIT_OVERLAY_JSONL_FILES = frozenset({
    "evidence_chunks.jsonl",
    "content_envelopes.jsonl",
    "evidence_corpus.jsonl",
    "injury_availability_events.jsonl",
    "official_events.jsonl",
})
_BLOCKED_PUBLIC_CORE_EPISTEMIC = frozenset({
    "INTERNAL_RECORD",
    "INTERNAL_CLUE",
    "REVOKED",
    "DISPUTED_CONFLICT",
    "RETRACTED",
})


def _overlay_hmac(overlay_meta: Mapping[str, Any], key: bytes) -> str:
    payload = {k: v for k, v in overlay_meta.items() if k != "hmac_sha256"}
    return hmac.new(key, canonical_json_bytes(payload), hashlib.sha256).hexdigest()


def _count_jsonl_rows(blob: bytes) -> int:
    return sum(1 for ln in blob.splitlines() if ln.strip())


_PUBLIC_ALLOWED_URS = frozenset({"PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED"})


def _row_is_public_core_allowed(obj: Any, rel_name: str) -> bool:
    """Fail-closed allowlist with explicit-denial veto for public shard archives."""
    if not isinstance(obj, Mapping):
        return False
    vis = str(obj.get("visibility") or "").strip().lower()
    if vis != "public_safe":
        return False
    ep = str(obj.get("epistemic_status") or "").strip().upper()
    if ep in _BLOCKED_PUBLIC_CORE_EPISTEMIC:
        return False
    if obj.get("public_export_allowed") is False:
        return False
    rights = obj.get("rights")
    if isinstance(rights, Mapping) and rights.get("public_export_allowed") is False:
        return False
    sens = str(obj.get("sensitivity_domain") or "").strip().lower()
    if sens and sens != "public":
        return False
    urs = str(obj.get("usage_rights_stage") or "").strip().upper()
    if urs and urs not in _PUBLIC_ALLOWED_URS:
        return False
    p_uid = str(obj.get("person_uid") or "").strip().upper()
    if p_uid.startswith("PERS-GRASS-"):
        return False
    p_uids = obj.get("person_uids")
    if isinstance(p_uids, list) and any(str(u or "").strip().upper().startswith("PERS-GRASS-") for u in p_uids):
        return False

    base = PurePosixPath(rel_name).name.lower()
    if base == "evidence_corpus.jsonl":
        rev_chs_ec = obj.get("revoked_channels") or ()
        if obj.get("public_rights_revoked") is True or obj.get("public_site_revoked") is True:
            return False
        if isinstance(rev_chs_ec, list) and ("mcp_public" in rev_chs_ec or "public_site" in rev_chs_ec):
            return False
        return obj.get("public_export_allowed") is True and str(obj.get("visibility") or "").strip().lower() == "public_safe"
    if base == "evidence_chunks.jsonl":
        return urs == "PUBLIC_QUOTE_ALLOWED"
    if base == "content_envelopes.jsonl":
        if urs:
            return urs in _PUBLIC_ALLOWED_URS
        return (obj.get("public_export_allowed") is True) or (
            isinstance(rights, Mapping) and rights.get("public_export_allowed") is True
        )
    if base == "injury_availability_events.jsonl":
        if str(obj.get("status") or "ACTIVE").strip().upper() in ("WITHDRAWN", "DELETED", "RETRACTED") or obj.get("deleted") is True:
            return False
        if obj.get("public_rights_revoked") is True or obj.get("public_site_revoked") is True:
            return False
        rev_chs = obj.get("revoked_channels") or ()
        if isinstance(rev_chs, list) and ("mcp_public" in rev_chs or "public_site" in rev_chs):
            return False
        return obj.get("public_export_allowed") is not False
    if base == "official_events.jsonl":
        if str(obj.get("status") or "ACTIVE").strip().upper() != "ACTIVE" or obj.get("deleted") is True:
            return False
        if obj.get("public_rights_revoked") is True or obj.get("public_site_revoked") is True:
            return False
        rev_chs = obj.get("revoked_channels") or ()
        if isinstance(rev_chs, list) and ("mcp_public" in rev_chs or "public_site" in rev_chs):
            return False
        return isinstance(rights, Mapping) and rights.get("public_export_allowed") is True
    return False


def _split_public_and_overlay_jsonl(blob: bytes, rel_name: str = "") -> Tuple[bytes, bytes, int]:
    """Fail-closed split of JSONL bytes into (public_bytes, overlay_bytes, overlay_row_count)."""
    pub_lines: List[bytes] = []
    ov_lines: List[bytes] = []
    for raw_ln in blob.splitlines():
        stripped = raw_ln.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped.decode("utf-8"))
        except Exception:
            obj = None
        if _row_is_public_core_allowed(obj, rel_name):
            pub_lines.append(stripped)
        else:
            ov_lines.append(stripped)
    pub_blob = (b"\n".join(pub_lines) + b"\n") if pub_lines else b""
    ov_blob = (b"\n".join(ov_lines) + b"\n") if ov_lines else b""
    return pub_blob, ov_blob, len(ov_lines)


def _is_forbidden_shard_member(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    low = norm.lower()
    if low.endswith((".shard-attestation-key", ".sqlite3", ".sqlite", "-wal", "-shm")) or any(low.endswith(ext) for ext in _FORBIDDEN_MEDIA_EXTS):
        return True
    parts = [p.lower() for p in PurePosixPath(norm).parts if p and p != "."]
    if any(kw in part for part in parts for kw in _FORBIDDEN_KEYWORDS):
        return True
    if any(p in ("evidence", "inbox", "raw", ".credentials", ".git", "__pycache__") for p in parts[:-1]):
        return True
    return False


def _write_deterministic_tar_gz(dest_path: Path, members: Sequence[Tuple[str, bytes]]) -> str:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=1, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for rel, data in sorted(members, key=lambda x: x[0]):
                ti = tarfile.TarInfo(name=rel)
                ti.size = len(data)
                ti.mtime = 0
                ti.uid = 0
                ti.gid = 0
                ti.mode = 0o644
                ti.type = tarfile.REGTYPE
                tf.addfile(ti, io.BytesIO(data))
    payload = buf.getvalue()
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    atomic(dest_path, payload)
    return hashlib.sha256(payload).hexdigest()


def _read_tar_gz_verified(tar_path: Path, expected_sha256: Optional[str] = None) -> Dict[str, bytes]:
    if tar_path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("SHARD_COMPRESSED_SIZE_LIMIT")
    raw = tar_path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if expected_sha256 and actual_sha != expected_sha256.strip().lower():
        raise ValueError(f"SHARD_SHA256_MISMATCH:{tar_path.name}")

    files: Dict[str, bytes] = {}
    size = 0
    with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as gz:
        with tarfile.open(fileobj=gz, mode="r|") as tf:
            for member in tf:
                name = member.name
                if not name or "\x00" in name or name.startswith("/") or "\\" in name:
                    raise ValueError(f"UNSAFE_SHARD_MEMBER:{name!r}")
                parts = PurePosixPath(name).parts
                if ".." in parts:
                    raise ValueError(f"PATH_TRAVERSAL_IN_SHARD:{name!r}")
                if member.issym() or member.islnk():
                    raise ValueError(f"SYMLINK_IN_SHARD:{name!r}")
                if member.isdir():
                    continue
                if not member.isreg():
                    raise ValueError(f"UNSAFE_SHARD_MEMBER_TYPE:{name!r}")
                clean_rel = "/".join(p for p in parts if p not in ("", "."))
                if _is_forbidden_shard_member(clean_rel):
                    raise ValueError(f"FORBIDDEN_SHARD_MEMBER:{clean_rel!r}")
                size += member.size
                if not clean_rel or clean_rel in files:
                    raise ValueError("DUPLICATE_SHARD_MEMBER")
                if size > 128 * 1024 * 1024 or len(files) >= 20_000:
                    raise ValueError("SHARD_EXPANDED_SIZE_LIMIT")
                fobj = tf.extractfile(member)
                files[clean_rel] = fobj.read() if fobj is not None else b""
    return files


def _build_org_alias_map(source_dir: Path) -> Dict[str, Set[str]]:
    org_file = source_dir / "organization_profiles.json"
    alias_map: Dict[str, Set[str]] = {}
    if org_file.is_file():
        parsed = json.loads(org_file.read_text(encoding="utf-8"))
        orgs = parsed.get("organizations") if isinstance(parsed, dict) else parsed
        if isinstance(orgs, list):
            for o in orgs:
                if not isinstance(o, Mapping):
                    continue
                oid = str(o.get("organization_id") or "").strip()
                if not oid:
                    continue
                tokens = {
                    str(x).strip().casefold()
                    for x in [oid, o.get("canonical_name"), o.get("short_name"), *(o.get("aliases") or ())]
                    if x and str(x).strip()
                }
                alias_map[oid] = tokens
    clubs_dir = source_dir / "clubs"
    if clubs_dir.is_dir():
        for sub in sorted(clubs_dir.iterdir()):
            if sub.is_dir():
                alias_map.setdefault(sub.name, {sub.name.casefold()})
    return alias_map


def _row_belongs_to_org(row: Mapping[str, Any], org_id: str, tokens: Set[str]) -> bool:
    org_ids = row.get("organization_ids")
    if isinstance(org_ids, list) and org_id in org_ids:
        return True
    for k in ("organization_id", "club", "club_official", "club_name"):
        val = str(row.get(k) or "").strip().casefold()
        if val and val in tokens:
            return True
    return False


def _is_excluded_bundle_source_rel(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    if not norm:
        return True
    parts = PurePosixPath(norm).parts
    if parts[0] == "shards":
        return True
    if norm in ("shared_core.tar.gz", "shard_manifest.json", "single_bundle.tar.gz", "instance_bundle.tar.gz"):
        return True
    if norm.lower().endswith((".tar.gz", ".sqlite3", ".sqlite", "-wal", "-shm")):
        return True
    return False


def build_sharded_bundle(
    source_dir: Path | str,
    output_dir: Path | str,
    *,
    reject_synthetic_stubs: bool = False,
    attestation_key: bytes | None = None,
    public_rights_generation: str | None = None,
    public_projection_view: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build `shard_manifest.json` + `shared_core.tar.gz` + `shards/<org_id>.tar.gz`."""
    src = Path(source_dir)
    out = Path(output_dir)
    if not src.is_dir():
        raise ValueError(f"SOURCE_DIR_NOT_FOUND:{src}")

    if reject_synthetic_stubs:
        from .stub_hygiene import assert_no_synthetic_stubs, scan_for_synthetic_stubs

        for path in sorted(src.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(src).as_posix()
            if _is_excluded_bundle_source_rel(rel):
                continue
            findings = scan_for_synthetic_stubs(path, label=f"sharded_source/{rel}")
            if findings:
                assert_no_synthetic_stubs(path, label=f"sharded_source/{rel}")

    org_aliases = _build_org_alias_map(src)
    configured_key = os.environ.get("CBA_KB_SHARD_ATTESTATION_KEY_FILE")
    key_path = Path(configured_key).resolve() if configured_key else None
    shared_members: List[Tuple[str, bytes]] = []
    overlay_members: List[Tuple[str, bytes]] = []
    overlay_row_counts: Dict[str, int] = {}
    shard_members: Dict[str, List[Tuple[str, bytes]]] = {oid: [] for oid in org_aliases}

    for path in sorted(src.rglob("*")):
        if not path.is_file() or path.is_symlink() or (key_path is not None and path.resolve() == key_path):
            continue
        rel = path.relative_to(src).as_posix()
        if _is_excluded_bundle_source_rel(rel) or _is_forbidden_shard_member(rel) or (rel == EVIDENCE_RECEIPT and attestation_key is None):
            continue
        parts = PurePosixPath(rel).parts
        blob = path.read_bytes()
        base_name = parts[-1].lower()
        if len(parts) >= 3 and parts[0] == "clubs" and parts[1] in shard_members:
            if base_name in _COMBINE_OVERLAY_FILES:
                overlay_members.append((rel, blob))
                overlay_row_counts[rel] = _count_jsonl_rows(blob)
            elif base_name in _SPLIT_OVERLAY_JSONL_FILES:
                pub_blob, ov_blob, ov_cnt = _split_public_and_overlay_jsonl(blob, rel)
                if pub_blob:
                    shard_members[parts[1]].append((rel, pub_blob))
                if ov_blob:
                    overlay_members.append((rel, ov_blob))
                    overlay_row_counts[rel] = ov_cnt
            else:
                shard_members[parts[1]].append((rel, blob))
        elif rel.lower() in _COMBINE_OVERLAY_FILES:
            overlay_members.append((rel, blob))
            overlay_row_counts[rel] = _count_jsonl_rows(blob)
        elif rel.lower() in _SPLIT_OVERLAY_JSONL_FILES:
            pub_blob, ov_blob, ov_cnt = _split_public_and_overlay_jsonl(blob, rel)
            if pub_blob or rel.lower() == "official_events.jsonl":
                shared_members.append((rel, pub_blob))
            if ov_blob:
                overlay_members.append((rel, ov_blob))
                overlay_row_counts[rel] = ov_cnt
        elif rel.lower() == "changes_ledger.json":
            try:
                cl_doc = json.loads(blob.decode("utf-8"))
            except Exception:
                cl_doc = None
            if isinstance(cl_doc, dict):
                rev_map = cl_doc.get("current_revoked_channels") if isinstance(cl_doc.get("current_revoked_channels"), Mapping) else (cl_doc.get("revoked_channels") if isinstance(cl_doc.get("revoked_channels"), Mapping) else {})
                del_set = {str(x).strip() for x in (cl_doc.get("current_deleted_keys") or ()) if str(x).strip()}
                vis_map = cl_doc.get("current_item_visibility") if isinstance(cl_doc.get("current_item_visibility"), Mapping) else {}
                pub_cl = dict(cl_doc)
                had_priv = False

                def _cl_item_pub(it: Any) -> bool:
                    if not isinstance(it, Mapping):
                        return False
                    it_dom = str(it.get("domain") or "").strip()
                    it_id = str(it.get("item_id") or "").strip()
                    it_key = f"{it_dom}:{it_id}"
                    it_orgs = [str(o).strip() for o in (it.get("organization_ids") or ()) if str(o).strip()]
                    if it_key in del_set or any(f"org:{it_dom}:{o}" in del_set for o in it_orgs):
                        return False
                    it_rev = set(rev_map.get(it_key) or ())
                    for o in it_orgs:
                        it_rev.update(rev_map.get(f"org:{it_dom}:{o}") or ())
                    eff_vis = str(vis_map.get(it_key) or it.get("visibility") or "public_safe").strip().lower()
                    return eff_vis == "public_safe" and "mcp_public" not in it_rev and "public_site" not in it_rev

                def _scrub_cl_lists(container: dict) -> dict:
                    nonlocal had_priv
                    out_c = dict(container)
                    for lk in ("newly_occurred_changes", "historical_backfills_and_corrections", "newly_occurred", "historical_backfills"):
                        items = container.get(lk)
                        if isinstance(items, list):
                            kept = [it for it in items if _cl_item_pub(it)]
                            if len(kept) != len(items):
                                had_priv = True
                            out_c[lk] = kept
                    return out_c

                pub_cl = _scrub_cl_lists(pub_cl)
                if isinstance(pub_cl.get("latest_edge"), Mapping):
                    pub_cl["latest_edge"] = _scrub_cl_lists(dict(pub_cl["latest_edge"]))
                if isinstance(pub_cl.get("generation_edges"), list):
                    pub_cl["generation_edges"] = [
                        _scrub_cl_lists(dict(ed)) if isinstance(ed, Mapping) else ed
                        for ed in pub_cl["generation_edges"]
                    ]
                if isinstance(vis_map, Mapping):
                    pub_vis = {
                        k: v for k, v in vis_map.items()
                        if str(v).strip().lower() == "public_safe"
                        and k not in del_set
                        and "mcp_public" not in (rev_map.get(k) or ())
                        and "public_site" not in (rev_map.get(k) or ())
                    }
                    if len(pub_vis) != len(vis_map):
                        had_priv = True
                    pub_cl["current_item_visibility"] = pub_vis
                if rev_map:
                    had_priv = True
                    pub_cl["current_revoked_channels"] = {}
                if del_set:
                    had_priv = True
                    pub_cl["current_deleted_keys"] = []
                if had_priv:
                    pub_cl_bytes = (json.dumps(pub_cl, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
                    shared_members.append((rel, pub_cl_bytes))
                    overlay_members.append((rel, blob))
                    overlay_row_counts[rel] = 1
                else:
                    shared_members.append((rel, blob))
            else:
                shared_members.append((rel, blob))
        else:
            shared_members.append((rel, blob))

    core_tar_path = out / "shared_core.tar.gz"
    core_sha = _write_deterministic_tar_gz(core_tar_path, shared_members)

    shards_meta: Dict[str, Dict[str, Any]] = {}
    for oid in sorted(shard_members):
        shard_rel = f"shards/{oid}.tar.gz"
        s_sha = _write_deterministic_tar_gz(out / shard_rel, shard_members[oid])
        shards_meta[oid] = {
            "path": shard_rel,
            "sha256": s_sha,
            "member_count": len(shard_members[oid]),
        }

    manifest: Dict[str, Any] = {
        "schema": SHARD_MANIFEST_SCHEMA,
        "shared_core": {
            "path": "shared_core.tar.gz",
            "sha256": core_sha,
            "member_count": len(shared_members),
        },
        "shards": shards_meta,
    }
    if public_projection_view is not None:
        ppv_bytes = (json.dumps(public_projection_view, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        atomic(out / "public_projection_view.json", ppv_bytes)
        manifest["public_projection_view"] = {
            "path": "public_projection_view.json",
            "sha256": hashlib.sha256(ppv_bytes).hexdigest(),
        }
    if overlay_members:
        overlay_path = out / _INTERNAL_OVERLAY_FILENAME
        overlay_sha = _write_deterministic_tar_gz(overlay_path, overlay_members)
        overlay_entry: Dict[str, Any] = {
            "path": _INTERNAL_OVERLAY_FILENAME,
            "sha256": overlay_sha,
            "size_bytes": overlay_path.stat().st_size,
            "member_count": len(overlay_members),
            "member_row_counts": dict(sorted(overlay_row_counts.items())),
        }
        if attestation_key is not None:
            overlay_entry["hmac_sha256"] = _overlay_hmac(overlay_entry, attestation_key)
        manifest["internal_overlay"] = overlay_entry
    if public_rights_generation is not None:
        manifest["public_rights_generation"] = public_rights_generation
    if attestation_key is not None:
        manifest["engine_attestation"] = _attestation(manifest, attestation_key)
    atomic(
        out / "shard_manifest.json",
        (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return manifest


def _verified_manifest_member(root: Path, metadata: object) -> dict[str, bytes]:
    if not isinstance(metadata, dict):
        raise ValueError("INVALID_SHARD_ENTRY")
    name, digest = metadata.get("path"), metadata.get("sha256")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.tar\.gz", name):
        raise ValueError("INVALID_SHARD_PATH")
    path = root
    for component in PurePosixPath(name).parts:
        if component in (".", ".."):
            raise ValueError("INVALID_SHARD_PATH")
        path /= component
        if path.is_symlink():
            raise ValueError("INVALID_SHARD_PATH")
    if not isinstance(digest, str) or not re.fullmatch(r"[A-Fa-f0-9]{64}", digest):
        raise ValueError("INVALID_SHARD_SHA256")
    return _read_tar_gz_verified(path, digest)


def _local_manifest(root: Path) -> bytes:
    manifest_path = root / "shard_manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError(f"SHARD_MANIFEST_NOT_FOUND:{root}")
    return manifest_path.read_bytes()


def _parse_manifest(blob: bytes) -> dict:
    manifest = json.loads(blob)
    if not isinstance(manifest, dict) or manifest.get("schema") != SHARD_MANIFEST_SCHEMA:
        raise ValueError("INVALID_SHARD_MANIFEST_SCHEMA")
    return manifest


def load_sharded_file_map(
    shard_dir: Path | str,
    *,
    clubs: Optional[Sequence[str]] = None,
) -> Dict[str, bytes]:
    root = Path(shard_dir)
    return _load_manifest_members(root, _parse_manifest(_local_manifest(root)), clubs)


_PPV_ALLOWED_REL_SOURCES = frozenset({"OFFICIAL_ANNOUNCEMENT", "SELF_STATEMENT"})


_PPV_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ].*)?$")


def _validate_public_ppv_doc(ppv_doc: Any) -> None:
    """Validate public_projection_view.json schema and public-safe social/relationship authorization."""
    if not isinstance(ppv_doc, Mapping) or not isinstance(ppv_doc.get("persons"), list):
        raise ValueError("INVALID_SHARD_PPV_SCHEMA")
    if ppv_doc.get("schema") != "cba-kb.published-projection-view.v1":
        raise ValueError("INVALID_SHARD_PPV_SCHEMA")
    if ppv_doc.get("visibility") != "public":
        raise ValueError("INVALID_SHARD_PPV_VISIBILITY")
    as_of = str(ppv_doc.get("as_of") or "").strip()
    if not _PPV_ISO_DATE_RE.match(as_of):
        raise ValueError("INVALID_SHARD_PPV_AS_OF")
    for p in ppv_doc["persons"]:
        if not isinstance(p, Mapping):
            raise ValueError("INVALID_SHARD_PPV_SCHEMA")
        for sp in p.get("social_profiles") or ():
            if not isinstance(sp, Mapping):
                raise ValueError("SHARD_PPV_UNAUTHORIZED_SOCIAL")
            status = str(sp.get("account_status") or "").strip().upper()
            vis = str(sp.get("visibility") or "public_safe").strip().lower()
            rights = str(sp.get("usage_rights_stage") or "").strip().upper()
            if status != "HUMAN_VERIFIED" or vis == "internal_full" or (rights and rights != "PUBLIC_QUOTE_ALLOWED"):
                raise ValueError("SHARD_PPV_UNAUTHORIZED_SOCIAL")
        for rel in p.get("relationships") or ():
            if not isinstance(rel, Mapping):
                raise ValueError("SHARD_PPV_UNAUTHORIZED_RELATIONSHIP")
            vis = str(rel.get("visibility") or "public_safe").strip().lower()
            src_type = str(rel.get("source_type") or "").strip().upper()
            sha = str(rel.get("raw_sha256") or "").strip()
            quote = str(rel.get("quote_span") or "").strip()
            if (
                vis == "internal_full"
                or src_type not in _PPV_ALLOWED_REL_SOURCES
                or not re.fullmatch(r"[A-Fa-f0-9]{64}", sha)
                or not quote
            ):
                raise ValueError("SHARD_PPV_UNAUTHORIZED_RELATIONSHIP")


def _verify_manifest_ppv(root: Path, manifest: Mapping[str, Any]) -> None:
    ppv_meta = manifest.get("public_projection_view")
    default_ppv = root / "public_projection_view.json"
    if ppv_meta is None:
        if default_ppv.exists() or default_ppv.is_symlink():
            raise ValueError("SHARD_PPV_UNATTESTED_ORPHAN")
        return
    if not isinstance(ppv_meta, Mapping):
        raise ValueError("INVALID_SHARD_PPV_ENTRY")
    rel = ppv_meta.get("path")
    digest = ppv_meta.get("sha256")
    if rel != "public_projection_view.json" or not isinstance(digest, str) or not re.fullmatch(r"[A-Fa-f0-9]{64}", digest):
        raise ValueError("INVALID_SHARD_PPV_ENTRY")
    ppv_path = root / rel
    if ppv_path.is_symlink() or not ppv_path.is_file():
        raise ValueError("SHARD_PPV_MISSING")
    raw_bytes = ppv_path.read_bytes()
    actual = hashlib.sha256(raw_bytes).hexdigest()
    if actual != digest.lower():
        raise ValueError("SHARD_PPV_SHA256_MISMATCH")
    try:
        ppv_doc = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError("INVALID_SHARD_PPV_SCHEMA") from exc
    _validate_public_ppv_doc(ppv_doc)


def _merge_overlay_files(files: Dict[str, bytes], overlay_files: Mapping[str, bytes]) -> None:
    for rel, blob in overlay_files.items():
        if rel in files and rel.lower().endswith(".jsonl"):
            base = files[rel].rstrip(b"\n")
            extra = blob.lstrip(b"\n")
            if base and extra:
                files[rel] = base + b"\n" + extra
            elif extra:
                files[rel] = extra
        else:
            files[rel] = blob


def _load_optional_internal_overlay(
    root: Path,
    manifest: dict,
    *,
    attestation_key: bytes | None = None,
) -> Dict[str, bytes]:
    overlay_meta = manifest.get("internal_overlay")
    default_overlay = root / _INTERNAL_OVERLAY_FILENAME
    if overlay_meta is None:
        if default_overlay.exists() or default_overlay.is_symlink():
            raise ValueError("UNATTESTED_INTERNAL_OVERLAY")
        return {}
    if not isinstance(overlay_meta, Mapping):
        raise ValueError("INVALID_INTERNAL_OVERLAY_ENTRY")
    rel = overlay_meta.get("path")
    digest = overlay_meta.get("sha256")
    if rel != _INTERNAL_OVERLAY_FILENAME or not isinstance(digest, str) or not re.fullmatch(r"[A-Fa-f0-9]{64}", digest):
        raise ValueError("INVALID_INTERNAL_OVERLAY_ENTRY")
    overlay_path = root / rel
    if overlay_path.is_symlink():
        raise ValueError("INVALID_INTERNAL_OVERLAY_PATH")
    if not overlay_path.exists():
        return {}
    if not overlay_path.is_file():
        raise ValueError("INVALID_INTERNAL_OVERLAY_PATH")
    expected_hmac = overlay_meta.get("hmac_sha256")
    if not isinstance(expected_hmac, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hmac):
        raise ValueError("INVALID_INTERNAL_OVERLAY_HMAC")
    key = attestation_key if attestation_key is not None else find_shard_attestation_key(root, manifest=manifest)
    if (
        key is None
        or not _is_attested(manifest, key)
        or not hmac.compare_digest(expected_hmac, _overlay_hmac(overlay_meta, key))
    ):
        raise ValueError("INVALID_INTERNAL_OVERLAY_HMAC")
    return _read_tar_gz_verified(overlay_path, digest)


def _load_manifest_members(
    root: Path,
    manifest: dict,
    clubs: Optional[Sequence[str]],
    *,
    attestation_key: bytes | None = None,
    load_internal_overlay: bool = True,
    archive_cache: Optional[Dict[Path, Dict[str, bytes]]] = None,
) -> dict[str, bytes]:
    _verify_manifest_ppv(root, manifest)
    sc_meta = manifest.get("shared_core")
    files = _verified_manifest_member(root, sc_meta)
    if archive_cache is not None and isinstance(sc_meta, Mapping):
        sc_rel = sc_meta.get("path") or sc_meta.get("file")
        if isinstance(sc_rel, str) and sc_rel.strip():
            archive_cache[(root / sc_rel).resolve()] = dict(files)

    shards_meta = manifest.get("shards") or {}
    if not isinstance(shards_meta, dict):
        raise ValueError("INVALID_SHARDS_MAP")
    target_clubs = list(dict.fromkeys(clubs)) if clubs else sorted(shards_meta)
    for cid in target_clubs:
        if cid not in shards_meta:
            raise ValueError(f"CLUB_SHARD_NOT_FOUND:{cid}")
        shard_files = _verified_manifest_member(root, shards_meta[cid])
        if archive_cache is not None and isinstance(shards_meta[cid], Mapping):
            sh_rel = shards_meta[cid].get("path") or shards_meta[cid].get("file")
            if isinstance(sh_rel, str) and sh_rel.strip():
                archive_cache[(root / sh_rel).resolve()] = dict(shard_files)
        if files.keys() & shard_files.keys():
            raise ValueError("DUPLICATE_MEMBER_ACROSS_SHARDS")
        files.update(shard_files)

    if load_internal_overlay:
        overlay_files = _load_optional_internal_overlay(root, manifest, attestation_key=attestation_key)
        if overlay_files:
            _merge_overlay_files(files, overlay_files)
    return files


class ShardedHotReloadManager:
    """Sleep-friendly stateless sharded hot-reload manager (Lazy TTL + atomic swap)."""

    def __init__(
        self,
        *,
        shard_dir: Optional[Path | str] = None,
        r2_store: Optional[Any] = None,
        r2_shard_prefix: str = "cloud_shards/",
        cache_dir: Optional[Path | str] = None,
        clubs: Optional[Sequence[str]] = None,
        demand_ledger_path: Optional[Path | str] = None,
        reload_ttl_seconds: float = 120.0,
        reject_synthetic_stubs: bool = True,
        background_poll: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if shard_dir is None and r2_store is None:
            raise ValueError("SHARD_DIR_OR_R2_STORE_REQUIRED")
        self.shard_dir = Path(shard_dir) if shard_dir is not None else None
        self.r2_store = r2_store
        self.r2_shard_prefix = r2_shard_prefix.strip("/") + "/" if r2_shard_prefix else ""
        self._temp_cache: Optional[tempfile.TemporaryDirectory[str]] = None
        if cache_dir is not None:
            self.cache_dir = Path(cache_dir)
        elif self.shard_dir is not None:
            self.cache_dir = self.shard_dir
        else:
            self._temp_cache = tempfile.TemporaryDirectory(prefix="cba_kb_shard_cache_")
            self.cache_dir = Path(self._temp_cache.name)
        self.clubs = list(clubs) if clubs else None
        self.demand_ledger_path = demand_ledger_path
        self.reload_ttl_seconds = max(0.0, float(reload_ttl_seconds))
        self.reject_synthetic_stubs = bool(reject_synthetic_stubs)
        self.background_poll = bool(background_poll)
        self._clock = clock
        self._lock = threading.Lock()
        self._prepared_candidate = None
        self._active_dataset = None
        self.current_manifest_sha256: Optional[str] = None
        self.club_count: int = 0
        self.last_check_ts: Optional[float] = None
        self.last_error: Optional[str] = None
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None

    def _read_remote_or_local_manifest_bytes(self) -> bytes:
        if self.r2_store is not None:
            raw = self.r2_store.get_bytes(f"{self.r2_shard_prefix}shard_manifest.json")
            if raw is None:
                raise FileNotFoundError("R2_SHARD_MANIFEST_NOT_FOUND")
            return raw
        assert self.shard_dir is not None
        return _local_manifest(self.shard_dir)

    def _load_remote_snapshot(self, manifest: dict, manifest_bytes: bytes) -> Any:
        self.cache_dir.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".shard-candidate-", dir=self.cache_dir.parent) as scratch:
            staging = Path(scratch)
            shards = manifest.get("shards")
            if not isinstance(shards, dict):
                raise ValueError("INVALID_SHARDS_MAP")
            wanted = {"shared_core.tar.gz": manifest.get("shared_core")}
            for club in self.clubs if self.clubs else sorted(shards):
                if not isinstance(club, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", club) or club not in shards:
                    raise ValueError("INVALID_SHARD_CLUB")
                wanted[f"shards/{club}.tar.gz"] = shards[club]
            for name, entry in wanted.items():
                if not isinstance(entry, dict) or entry.get("path") != name:
                    raise ValueError("INVALID_SHARD_ENTRY")
                digest = entry.get("sha256")
                if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                    raise ValueError("INVALID_SHARD_DIGEST")
                cache_file = self.cache_dir / name
                data = None
                if cache_file.is_file() and not cache_file.is_symlink() and not cache_file.parent.is_symlink():
                    cached = cache_file.read_bytes()
                    if hashlib.sha256(cached).hexdigest() == digest.lower():
                        data = cached
                if data is None:
                    data = self.r2_store.get_bytes(f"{self.r2_shard_prefix}{name}", expected_sha256=digest)
                if data is None:
                    raise FileNotFoundError("R2_SHARD_NOT_FOUND")
                atomic(staging / name, data)
            atomic(staging / "shard_manifest.json", manifest_bytes)
            files = _load_manifest_members(staging, manifest, self.clubs)
            dataset = self._build_dataset(files, manifest, manifest_bytes, local_output=None)
            if self._read_remote_or_local_manifest_bytes() != manifest_bytes:
                raise ValueError("SHARD_MANIFEST_CHANGED_DURING_LOAD")
            self._assert_revocations(self._active_dataset, dataset)
            publish_directory(staging, self.cache_dir)
            return dataset

    def _build_dataset(
        self, files: dict, manifest: dict, blob: bytes, *, local_output: Path | None, shard_dir: Path | None = None
    ) -> Any:
        from .mcp_tools import KnowledgeDataset

        if self.reject_synthetic_stubs:
            from .stub_hygiene import assert_no_synthetic_stubs

            for rel_path, content in files.items():
                if rel_path.lower().endswith((".json", ".jsonl", ".csv", ".md", ".html", ".txt")):
                    assert_no_synthetic_stubs(content, label=rel_path)
        eff_shard_dir = shard_dir if shard_dir is not None else self.shard_dir
        resolved_shard_dir = Path(eff_shard_dir).resolve() if eff_shard_dir is not None else None
        return KnowledgeDataset._from_shard_snapshot(
            files, manifest, blob, local_output=local_output,
            demand_ledger_path=self.demand_ledger_path, clubs=self.clubs, shard_dir=resolved_shard_dir,
        )

    def _load_dataset_from_source(self) -> Tuple[Any, str, int]:
        manifest_bytes = self._read_remote_or_local_manifest_bytes()
        manifest = _parse_manifest(manifest_bytes)
        if self.r2_store is not None:
            dataset = self._load_remote_snapshot(manifest, manifest_bytes)
        else:
            root = self.shard_dir
            files = _load_manifest_members(root, manifest, self.clubs)
            dataset = self._build_dataset(files, manifest, manifest_bytes, local_output=root.parent if root.name == "shards" else None, shard_dir=root)
            if self._read_remote_or_local_manifest_bytes() != manifest_bytes:
                raise ValueError("SHARD_MANIFEST_CHANGED_DURING_LOAD")
        return dataset, dataset.shard_manifest_sha256, dataset.shard_club_count

    def initial_load(self) -> Any:
        with self._lock:
            ds, manifest_sha, club_count = self._load_dataset_from_source()
            ds.record_loaded_supply()
            self._active_dataset = ds
            self.current_manifest_sha256 = manifest_sha
            self.club_count = club_count
            self.last_check_ts = self._clock()
            self.last_error = None
            return ds

    @staticmethod
    def _assert_revocations(previous: Any, candidate: Any) -> None:
        old = getattr(previous, "identity_links", None)
        new = getattr(candidate, "identity_links", None)
        if old is not None:
            from .identity_links import IdentityLinks

            if not (new or IdentityLinks({})).retains_revocations(old):
                raise ValueError("IDENTITY_REVOCATIONS_REGRESSED")

    def prepare_candidate(self) -> tuple[Any, str, int, str | None]:
        """Verify and load a complete candidate without activating it."""
        with self._lock:
            self._prepared_candidate = (*self._load_dataset_from_source(), self.current_manifest_sha256)
            return self._prepared_candidate

    def activate_candidate(self, server: Any, candidate: tuple[Any, str, int, str | None]) -> dict:
        """Publish a prepared snapshot if its predecessor is still active."""
        dataset, digest, club_count, predecessor = candidate
        with self._lock:
            current = self.current_manifest_sha256
            if candidate is not self._prepared_candidate or current != predecessor or current == digest:
                return {"reloaded": False, "current_manifest_sha256": current, "release_id": server.dataset.release_id}
            self._assert_revocations(server.dataset, dataset)
            dataset.record_loaded_supply()
            self._prepared_candidate = None
            release_id = dataset.release_id
            server.dataset = dataset
            self._active_dataset = dataset
            del dataset, candidate
            gc.collect()
            self.current_manifest_sha256 = digest
            self.club_count = club_count
            self.last_check_ts = self._clock()
            self.last_error = None
            return {"reloaded": True, "current_manifest_sha256": digest, "release_id": release_id}

    def maybe_reload(self, server: Any, *, force: bool = False) -> Dict[str, Any]:
        """Check manifest (respecting TTL unless force=True) and atomically swap server.dataset."""
        now = self._clock()
        if (
            not force
            and self.last_check_ts is not None
            and (now - self.last_check_ts) < self.reload_ttl_seconds
        ):
            return {
                "checked": False,
                "reloaded": False,
                "previous_manifest_sha256": self.current_manifest_sha256,
                "current_manifest_sha256": self.current_manifest_sha256,
                "release_id": getattr(getattr(server, "dataset", None), "release_id", None),
                "club_count": self.club_count,
            }

        with self._lock:
            now = self._clock()
            if (
                not force
                and self.last_check_ts is not None
                and (now - self.last_check_ts) < self.reload_ttl_seconds
            ):
                return {
                    "checked": False,
                    "reloaded": False,
                    "previous_manifest_sha256": self.current_manifest_sha256,
                    "current_manifest_sha256": self.current_manifest_sha256,
                    "release_id": getattr(getattr(server, "dataset", None), "release_id", None),
                    "club_count": self.club_count,
                }
            if self._prepared_candidate is not None and not force:
                return {
                    "checked": False, "reloaded": False,
                    "previous_manifest_sha256": self.current_manifest_sha256,
                    "current_manifest_sha256": self.current_manifest_sha256,
                    "release_id": server.dataset.release_id, "club_count": self.club_count,
                }
            self._prepared_candidate = None
            self.last_check_ts = now
            prev_sha = self.current_manifest_sha256
            try:
                manifest_bytes = self._read_remote_or_local_manifest_bytes()
                new_sha = hashlib.sha256(manifest_bytes).hexdigest()
                if prev_sha is not None and new_sha == prev_sha:
                    self.last_error = None
                    return {
                        "checked": True,
                        "reloaded": False,
                        "previous_manifest_sha256": prev_sha,
                        "current_manifest_sha256": prev_sha,
                        "release_id": getattr(getattr(server, "dataset", None), "release_id", None),
                        "club_count": self.club_count,
                    }
                new_ds, loaded_sha, club_count = self._load_dataset_from_source()
                self._assert_revocations(getattr(server, "dataset", None), new_ds)
                new_ds.record_loaded_supply()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                return {
                    "checked": True,
                    "reloaded": False,
                    "previous_manifest_sha256": prev_sha,
                    "current_manifest_sha256": prev_sha,
                    "release_id": getattr(getattr(server, "dataset", None), "release_id", None),
                    "club_count": self.club_count,
                    "preserved_previous": not callable(getattr(self._active_dataset, "public_rights_current", None))
                    or self._active_dataset.public_rights_current(),
                    "error": self.last_error,
                }

            # Atomic reference swap
            release_id = getattr(new_ds, "release_id", None)
            old_ds = getattr(server, "dataset", None)
            server.dataset = new_ds
            self._active_dataset = new_ds
            del new_ds, old_ds, manifest_bytes
            gc.collect()
            self.current_manifest_sha256 = loaded_sha
            self.club_count = club_count
            self.last_error = None
            return {
                "checked": True,
                "reloaded": True,
                "previous_manifest_sha256": prev_sha,
                "current_manifest_sha256": loaded_sha,
                "release_id": release_id,
                "club_count": club_count,
            }

    def start_background_poll(self, server: Any) -> None:
        if not self.background_poll or self._poll_thread is not None:
            return
        interval = max(1.0, self.reload_ttl_seconds)

        def _loop() -> None:
            while not self._stop_event.wait(interval):
                self.maybe_reload(server, force=True)

        self._poll_thread = threading.Thread(target=_loop, daemon=True, name="cba-kb-shard-poll")
        self._poll_thread.start()

    def stop_background_poll(self) -> None:
        self._stop_event.set()
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=2.0)
            self._poll_thread = None
