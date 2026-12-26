"""Upstream collector health probe with bounded tail reading (REQ-269 M2)."""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

_UPSTREAM_ABS_PATH_RE = re.compile(
    r"(?:file://[^\s]+|[A-Za-z]:\\[^\s]+|(?<!\w)/(?:[^\s/]+(?:/[^\s]*)*))"
)
_UPSTREAM_FILE_EXT_RE = re.compile(
    r"\.(?:jsonl|json|csv|txt|py|db|sqlite|log|env|key|yaml|yml|toml|ini|conf|sh)\b",
    re.IGNORECASE,
)
_UPSTREAM_CODE_TOKEN_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,63}\Z")


def _sanitize_upstream_error_token(raw: Any) -> Optional[str]:
    """Strip host paths (including single-segment /etc or spaces) and internal filenames from upstream errors."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    has_path_or_ext = bool(
        "/" in text
        or "\\" in text
        or "file://" in text.lower()
        or _UPSTREAM_FILE_EXT_RE.search(text)
    )
    text = _UPSTREAM_ABS_PATH_RE.sub(" ", text)
    kept_tokens: List[str] = []
    for tok in text.split():
        if _UPSTREAM_FILE_EXT_RE.search(tok):
            continue
        cleaned_tok = tok.replace("/", " ").replace("\\", " ").strip()
        if cleaned_tok:
            kept_tokens.append(cleaned_tok)
    code_tokens = [t for t in kept_tokens if _UPSTREAM_CODE_TOKEN_RE.fullmatch(t)]
    if code_tokens:
        return " ".join(code_tokens)[:120]
    if has_path_or_ext:
        return "UPSTREAM_ERROR_REDACTED"
    cleaned = " ".join(kept_tokens).strip()
    return cleaned[:120] if cleaned else None


def _parse_safe_nonneg_int(val: Any) -> Tuple[Optional[int], bool]:
    """Parse ASCII non-negative int safely; returns (value, invalid_flag) without raising."""
    if val is None:
        return (None, False)
    if isinstance(val, bool):
        return (None, True)
    if isinstance(val, int):
        return (val, False) if val >= 0 else (None, True)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return (None, False)
        if re.fullmatch(r"[0-9]{1,18}", s):
            try:
                return (int(s), False)
            except ValueError:
                return (None, True)
        return (None, True)
    return (None, True)


def _read_regular_file_bounded(
    root_dir: Path,
    filename: str,
    *,
    max_bytes: int,
    tail: bool = False,
) -> Tuple[Optional[bytes], bool]:
    """Safely open a regular non-symlink file inside root_dir with O_NOFOLLOW + O_NONBLOCK + fstat."""
    try:
        root_real = root_dir.resolve(strict=True)
        target = root_real / filename
        o_nofollow = getattr(os, "O_NOFOLLOW", 0)
        o_nonblock = getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(target), os.O_RDONLY | o_nofollow | o_nonblock)
    except OSError:
        return (None, False)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return (None, False)
        try:
            if not target.resolve(strict=True).is_relative_to(root_real):
                return (None, False)
        except OSError:
            return (None, False)
        size = st.st_size
        if size <= 0:
            return (b"", False)
        if not tail:
            if size > max_bytes:
                return (None, True)
            chunks: List[bytes] = []
            remaining = size
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            return (b"".join(chunks), False)
        truncated = size > max_bytes
        offset = max(0, size - max_bytes)
        if offset > 0:
            os.lseek(fd, offset, os.SEEK_SET)
        chunks = []
        remaining = min(size, max_bytes)
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return (b"".join(chunks), truncated)
    except OSError:
        return (None, False)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _read_bounded_tail_jsonl(path_dir: Path, filename: str = "runs.jsonl", *, max_bytes: int = 65536) -> Tuple[List[Dict[str, Any]], bool]:
    """Read tail lines of a regular JSONL file in O(1) bounded memory, ignoring malformed lines."""
    raw_bytes, truncated = _read_regular_file_bounded(path_dir, filename, max_bytes=max_bytes, tail=True)
    if not raw_bytes:
        return ([], truncated)
    text = raw_bytes.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if truncated and lines:
        lines = lines[1:]
    rows: List[Dict[str, Any]] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, Mapping):
            rows.append(dict(obj))
    return (rows, truncated)


def _iter_upstream_health_candidate_dirs(
    *,
    approved_dir: Optional[Path] = None,
    shard_dir: Optional[Path] = None,
    instance_dir: Optional[Path] = None,
) -> List[Path]:
    """Ordered candidate directories for upstream collector telemetry.

    Precedence: CBA_KB_APPROVED_RUNTIME_DIR (if set and valid, falls back if absent/unpopulated)
    -> explicit approved_dir -> instance_dir -> sibling approved/ derived from shard_dir.
    """
    candidates: List[Path] = []
    env_dir = os.environ.get("CBA_KB_APPROVED_RUNTIME_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    if approved_dir is not None:
        ap = Path(approved_dir)
        candidates.append(ap)
        try:
            ap_res = ap.resolve()
            candidates.extend([ap_res, ap_res.parent, ap_res.parent.parent])
        except OSError:
            pass
    if instance_dir is not None:
        inst = Path(instance_dir)
        candidates.append(inst)
        candidates.append(inst.parent.parent)
        try:
            inst_res = inst.resolve()
            candidates.extend([inst_res, inst_res.parent, inst_res.parent.parent])
        except OSError:
            pass
    if shard_dir is not None:
        sd = Path(shard_dir)
        candidates.extend([
            sd.parent.parent / "approved",
            sd.parent / "approved",
            sd.parent.parent.parent / "approved",
            sd.parent,
            sd.parent / "state",
            sd.parent.parent / "pipeline",
        ])
        try:
            sd_res = sd.resolve()
            candidates.extend([
                sd_res.parent.parent / "approved",
                sd_res.parent / "approved",
                sd_res.parent.parent.parent / "approved",
                sd_res.parent,
                sd_res.parent / "state",
                sd_res.parent.parent / "pipeline",
            ])
        except OSError:
            pass
    return candidates


_SAFE_SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:\.(?:post)?[0-9]+)?\Z")
_PEP440_VER_RE = re.compile(r"^v?([0-9]+)\.([0-9]+)\.([0-9]+)(?:\.post([0-9]+))?\Z", re.IGNORECASE)


def parse_pep440_version_tuple(val: Any) -> Optional[Tuple[int, int, int, int]]:
    """Parse PEP 440 X.Y.Z[.postN] (with optional leading 'v') into sortable 4-int tuple."""
    if not isinstance(val, str):
        return None
    m = _PEP440_VER_RE.fullmatch(val.strip())
    if m is None:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4) or 0))


def _parse_safe_semver(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = val.strip()
    if _SAFE_SEMVER_RE.fullmatch(s):
        return s
    return None


def _dir_exhibits_v32_markers(base_dir: Path) -> bool:
    ext_bytes, _ = _read_regular_file_bounded(base_dir, "external_entity_ids.jsonl", max_bytes=4096, tail=False)
    if ext_bytes and ext_bytes.strip():
        return True
    for fname in ("season_stats.jsonl", "season_stats.json", "career_stats.json", "career_stats.jsonl"):
        raw, _ = _read_regular_file_bounded(base_dir, fname, max_bytes=65536, tail=False)
        if raw and (b'"competition_phase"' in raw or b'"rim_fga"' in raw or b'"mid_fga"' in raw):
            return True
    return False


def _snapshot_exhibits_v32_features(
    *,
    resolved_dir: Optional[Path],
    shard_dir: Optional[Path],
    candidates: List[Path],
    health_doc: Mapping[str, Any],
) -> bool:
    dom_slo = health_doc.get("domain_slo") if isinstance(health_doc, Mapping) else None
    domains = dom_slo.get("domains") if isinstance(dom_slo, Mapping) else None
    if isinstance(domains, Mapping) and any(
        k in domains for k in ("external_entity_ids", "career_stats", "shot_zones")
    ):
        return True
    probe_dirs: List[Path] = []
    for root in (resolved_dir, shard_dir, *candidates):
        if root is None:
            continue
        for cand in (root, root / "staging", root.parent / "staging"):
            if cand not in probe_dirs:
                probe_dirs.append(cand)
    for d in probe_dirs:
        try:
            if d.is_dir() and _dir_exhibits_v32_markers(d):
                return True
        except OSError:
            continue
    return False


def probe_explicit_collector_version(
    *,
    approved_dir: Optional[Path] = None,
    shard_dir: Optional[Path] = None,
    instance_dir: Optional[Path] = None,
) -> Optional[str]:
    candidates = _iter_upstream_health_candidate_dirs(
        approved_dir=approved_dir, shard_dir=shard_dir, instance_dir=instance_dir,
    )
    for cand in candidates:
        try:
            if cand.is_dir() and ((cand / "runs.jsonl").is_file() or (cand / "source_health.json").is_file()):
                sh_bytes, _ = _read_regular_file_bounded(cand, "source_health.json", max_bytes=262144, tail=False)
                if sh_bytes:
                    parsed = json.loads(sh_bytes.decode("utf-8", errors="replace"))
                    if isinstance(parsed, Mapping):
                        ver = _parse_safe_semver(parsed.get("collector_version"))
                        if ver is not None:
                            return ver
                runs, _ = _read_bounded_tail_jsonl(cand, "runs.jsonl")
                if runs:
                    ver = _parse_safe_semver(runs[-1].get("collector_version"))
                    if ver is not None:
                        return ver
                return None
        except (OSError, ValueError):
            return None
    return None


def probe_upstream_collector_health(
    *,
    approved_dir: Optional[Path] = None,
    shard_dir: Optional[Path] = None,
    instance_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Live read-only probe of upstream collector runs.jsonl and source_health.json."""
    default_health: Dict[str, Any] = {
        "last_status": "UNKNOWN",
        "consecutive_failures": 0,
        "last_attempt_at": None,
        "last_success_at": None,
        "last_error_class": None,
        "last_error_detail": None,
        "is_degraded": False,
        "domain_slo": None,
        "collector_version": None,
        "domain_freshness": None,
        "has_partial_domain_degradation": False,
    }

    candidates = _iter_upstream_health_candidate_dirs(
        approved_dir=approved_dir,
        shard_dir=shard_dir,
        instance_dir=instance_dir,
    )

    resolved_dir: Optional[Path] = None
    for cand in candidates:
        try:
            if cand.is_dir() and (
                (cand / "runs.jsonl").is_file() or (cand / "source_health.json").is_file()
            ):
                resolved_dir = cand
                break
        except OSError:
            continue

    if resolved_dir is None:
        return default_health

    health_doc: Dict[str, Any] = {}
    sh_bytes, _ = _read_regular_file_bounded(resolved_dir, "source_health.json", max_bytes=262144, tail=False)
    if sh_bytes:
        try:
            parsed = json.loads(sh_bytes.decode("utf-8", errors="replace"))
            if isinstance(parsed, Mapping):
                health_doc = dict(parsed)
        except ValueError:
            health_doc = {}

    runs, runs_truncated = _read_bounded_tail_jsonl(resolved_dir, "runs.jsonl")
    if not runs and not health_doc:
        return default_health

    last_status = str(health_doc.get("last_status") or health_doc.get("status") or "UNKNOWN").strip().upper() or "UNKNOWN"
    health_cf, cf_invalid = _parse_safe_nonneg_int(health_doc.get("consecutive_failures"))
    consecutive_failures: Optional[int] = health_cf if health_cf is not None else (1 if last_status == "FAILED" else 0)
    consecutive_failures_truncated = False
    consecutive_failures_lower_bound: Optional[int] = None

    last_attempt_at = (
        health_doc.get("last_attempt_at")
        or health_doc.get("checked_at")
        or health_doc.get("updated_at")
        or None
    )
    last_success_at = health_doc.get("last_success_at") or None
    last_error_class = _sanitize_upstream_error_token(
        health_doc.get("last_error_class")
        or health_doc.get("failure_class")
        or health_doc.get("error_class")
    )
    last_error_detail = _sanitize_upstream_error_token(
        health_doc.get("last_error_detail")
        or health_doc.get("error_detail")
        or health_doc.get("detail")
    )

    if runs:
        latest = runs[-1]
        run_status = str(latest.get("status") or "").strip().upper()
        if run_status:
            last_status = run_status
        last_attempt_at = (
            latest.get("finished_at")
            or latest.get("completed_at")
            or latest.get("last_attempt_at")
            or latest.get("checked_at")
            or latest.get("started_at")
            or last_attempt_at
        )
        for row in reversed(runs):
            if str(row.get("status") or "").strip().upper() == "SUCCEEDED":
                last_success_at = (
                    row.get("finished_at")
                    or row.get("completed_at")
                    or row.get("last_success_at")
                    or row.get("checked_at")
                    or row.get("started_at")
                    or last_success_at
                )
                break
        if last_success_at is None:
            last_success_at = latest.get("last_success_at") or None
        tail_failures = 0
        for row in reversed(runs):
            if str(row.get("status") or "").strip().upper() == "FAILED":
                tail_failures += 1
            else:
                break
        if tail_failures > 0:
            if runs_truncated and tail_failures == len(runs):
                if health_cf is not None and health_cf >= tail_failures:
                    consecutive_failures = health_cf
                else:
                    consecutive_failures = None
                    consecutive_failures_truncated = True
                    consecutive_failures_lower_bound = tail_failures
            else:
                consecutive_failures = max(tail_failures, health_cf or 0)
            last_error_class = _sanitize_upstream_error_token(
                latest.get("failure_class") or latest.get("error_class") or last_error_class
            )
            last_error_detail = _sanitize_upstream_error_token(
                latest.get("error_detail") or latest.get("detail") or last_error_detail
            )
        elif last_status == "SUCCEEDED":
            consecutive_failures = 0
            last_error_class = None
            last_error_detail = None

    if cf_invalid:
        last_error_class = last_error_class or "INVALID_HEALTH_SUMMARY"
    is_degraded = bool(
        cf_invalid
        or health_doc.get("is_degraded") is True
        or last_status == "FAILED"
        or (consecutive_failures is not None and consecutive_failures > 0)
        or consecutive_failures_truncated
    )
    if not cf_invalid and last_status == "SUCCEEDED" and consecutive_failures == 0:
        is_degraded = False

    from .domain_freshness import normalize_domain_freshness
    from .rulesets_and_slo import extract_desensitized_domain_slo

    domain_freshness, has_partial_domain_degradation = normalize_domain_freshness(
        health_doc,
        global_is_degraded=is_degraded,
        sanitize_fn=_sanitize_upstream_error_token,
    )
    if has_partial_domain_degradation:
        is_degraded = True

    domain_slo = extract_desensitized_domain_slo(health_doc, _sanitize_upstream_error_token)
    collector_version = _parse_safe_semver(health_doc.get("collector_version"))
    if collector_version is None and runs:
        collector_version = _parse_safe_semver(runs[-1].get("collector_version"))
    if collector_version is None and _snapshot_exhibits_v32_features(
        resolved_dir=resolved_dir,
        shard_dir=shard_dir,
        candidates=candidates,
        health_doc=health_doc,
    ):
        collector_version = "1.1.0"
    if collector_version is None and isinstance(domain_slo, Mapping):
        if (
            domain_slo.get("media_orthogonal_net_7d") is not None
            or domain_slo.get("distinct_media_sources_7d") is not None
        ):
            collector_version = "1.0.4"
        else:
            collector_version = "1.0.3"
    out: Dict[str, Any] = {
        "last_status": last_status,
        "consecutive_failures": consecutive_failures,
        "last_attempt_at": last_attempt_at,
        "last_success_at": last_success_at,
        "last_error_class": last_error_class,
        "last_error_detail": last_error_detail,
        "is_degraded": is_degraded,
        "domain_slo": domain_slo,
        "collector_version": collector_version,
        "domain_freshness": domain_freshness,
        "has_partial_domain_degradation": has_partial_domain_degradation,
    }
    if consecutive_failures_truncated:
        out["consecutive_failures_truncated"] = True
        out["consecutive_failures_lower_bound"] = consecutive_failures_lower_bound
    return out
