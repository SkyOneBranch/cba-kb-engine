"""Deterministic anti-synthetic-stub hygiene gate (REQ-252 P0-E1).

100% Python stdlib.
Detects and blocks test fixtures / synthetic stubs from entering production
instances, public sites, or R2 sharded cloud bundles:
- Forbidden domains: example.org, example.com, example.net, localhost,
  127.0.0.1, *.invalid, test.local
- Forbidden stub markers: FAKE*, PERS-SYNTH-*, SYNTH_*, DUMMY, TEST_STUB,
  _ZHOUPENG11
- Placeholder numeric IDs containing >= 8 consecutive zeros (e.g. 7438000000000000001)
"""
from __future__ import annotations

import gzip
import io
import re
import tarfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

STUB_HYGIENE_SCHEMA = "cba-kb.stub-hygiene.v1"

_TEXT_EXTENSIONS = frozenset({
    ".json", ".jsonl", ".csv", ".md", ".html", ".htm", ".txt", ".xml", ".yaml", ".yml",
})
_SKIP_DIR_NAMES = frozenset({".git", "__pycache__", ".venv", "node_modules"})

_STUB_RULES: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "STUB_FORBIDDEN_DOMAIN",
        re.compile(
            r"(?i)(?<![a-z0-9-])"
            r"(?:example\.(?:org|com|net)|localhost|127\.0\.0\.1|(?:[a-z0-9-]+\.)*test\.local|[a-z0-9-]+\.invalid)"
            r"(?![a-z0-9-])"
        ),
    ),
    (
        "STUB_FAKE_MARKER",
        re.compile(r"(?:(?i:(?:^|[^a-z0-9])fake(?:\d+|[_-][a-z0-9_-]+)))|(?:(?:^|[^a-zA-Z0-9])FAKE(?=$|[^a-zA-Z0-9]))"),
    ),
    (
        "STUB_SYNTH_ID",
        re.compile(r"(?i)(?<![a-z0-9])(?:pers-synth-[a-z0-9_-]*|synth[_-][a-z0-9_-]*)"),
    ),
    (
        "STUB_DUMMY_OR_TEST_MARKER",
        re.compile(r"(?i)(?:^|[^a-z])(?:dummy|test_stub|_zhoupeng11)(?:[^a-z]|$)"),
    ),
    (
        "STUB_ZERO_PADDED_ID",
        re.compile(r"(?<![a-zA-Z0-9_])\d*0{8,}\d*(?![a-zA-Z0-9])"),
    ),
)

_FAST_STUB_NEEDLES_LOWER: Tuple[bytes, ...] = (
    b"example.",
    b"localhost",
    b"127.0.0.1",
    b"test.local",
    b".invalid",
    b"fake",
    b"synth",
    b"dummy",
    b"test_stub",
    b"_zhoupeng11",
)


class SyntheticStubError(ValueError):
    """Raised when a synthetic test stub or placeholder ID is detected in production data."""


def _scan_text_value(text: str, label: str) -> List[Dict[str, Any]]:
    if not text:
        return []
    low = text.lower()
    findings: List[Dict[str, Any]] = []
    for rule_id, pattern in _STUB_RULES:
        if rule_id == "STUB_FORBIDDEN_DOMAIN":
            if not ("example." in low or "localhost" in low or "127.0.0.1" in low or "test.local" in low or ".invalid" in low):
                continue
        elif rule_id == "STUB_FAKE_MARKER":
            if "fake" not in low:
                continue
        elif rule_id == "STUB_SYNTH_ID":
            if "synth" not in low:
                continue
        elif rule_id == "STUB_DUMMY_OR_TEST_MARKER":
            if not ("dummy" in low or "test_stub" in low or "_zhoupeng11" in low):
                continue
        elif rule_id == "STUB_ZERO_PADDED_ID":
            if "00000000" not in text:
                continue
        if pattern.search(text):
            findings.append({
                "path": label,
                "rule_id": rule_id,
                "detail": f"matched {rule_id}",
            })
    return findings


def _scan_raw_bytes(raw: bytes, label: str, *, low_b: Optional[bytes] = None) -> List[Dict[str, Any]]:
    if not raw:
        return []
    hit = b"00000000" in raw
    if not hit:
        lb = raw.lower() if low_b is None else low_b
        for needle in _FAST_STUB_NEEDLES_LOWER:
            if needle in lb:
                hit = True
                break
    if not hit:
        return []
    return _scan_text_value(raw.decode("utf-8", errors="replace"), label)


def _scan_tar_gz_bytes(raw: bytes, label: str) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as gz:
        with tarfile.open(fileobj=gz, mode="r|") as tf:
            for member in tf:
                if not member.isreg():
                    continue
                low = member.name.lower()
                if not any(low.endswith(ext) for ext in _TEXT_EXTENSIONS):
                    continue
                fobj = tf.extractfile(member)
                if fobj is None:
                    continue
                findings.extend(_scan_raw_bytes(fobj.read(), f"{label}!{member.name}"))
    return findings


def scan_for_synthetic_stubs(target: Any, *, label: str = "<input>") -> List[Dict[str, Any]]:
    """Deterministically scan a Path, Mapping, Sequence, bytes, or str for synthetic stubs."""
    findings: List[Dict[str, Any]] = []

    if isinstance(target, Path):
        if not target.exists():
            return []
        if target.is_dir():
            for path in sorted(target.rglob("*")):
                if path.is_symlink() or not path.is_file():
                    continue
                if any(part in _SKIP_DIR_NAMES for part in path.parts):
                    continue
                rel = path.relative_to(target).as_posix()
                findings.extend(scan_for_synthetic_stubs(path, label=f"{label}/{rel}" if label != "<input>" else rel))
            return findings
        low = target.name.lower()
        if low.endswith(".tar.gz") or low.endswith(".tgz"):
            findings.extend(_scan_tar_gz_bytes(target.read_bytes(), label if label != "<input>" else target.name))
            return findings
        if any(low.endswith(ext) for ext in _TEXT_EXTENSIONS):
            findings.extend(_scan_raw_bytes(target.read_bytes(), label if label != "<input>" else target.name))
        return findings

    if isinstance(target, bytes):
        findings.extend(_scan_raw_bytes(target, label))
        return findings

    if isinstance(target, str):
        findings.extend(_scan_text_value(target, label))
        return findings

    if isinstance(target, Mapping):
        for k, v in target.items():
            findings.extend(scan_for_synthetic_stubs(v, label=f"{label}.{k}"))
        return findings

    if isinstance(target, Sequence):
        for idx, item in enumerate(target):
            findings.extend(scan_for_synthetic_stubs(item, label=f"{label}[{idx}]"))
        return findings

    return findings


def assert_no_synthetic_stubs(target: Any, *, label: str = "<input>") -> None:
    """Fail closed if any synthetic stub or placeholder ID is detected."""
    findings = scan_for_synthetic_stubs(target, label=label)
    if findings:
        first = findings[0]
        raise SyntheticStubError(
            f"SYNTHETIC_STUB_DETECTED:{len(findings)}:{first['rule_id']}@{first['path']}"
        )
