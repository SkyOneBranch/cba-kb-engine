"""Regression test: AUDIT_TRACKING_PARAM_LEAK must only flag tracking params in HTTP(S) URLs (v2.7.1-1)."""
from __future__ import annotations

from pathlib import Path

import pytest

from cba_kb.refresh_stages.audits_and_gates import _run_deterministic_audits


def _make_dirs(tmp_path: Path) -> tuple[Path, Path, Path]:
    staging = tmp_path / "staging"
    site = tmp_path / "public_site"
    shards = tmp_path / "shards"
    for d in (staging, site, shards):
        d.mkdir(parents=True, exist_ok=True)
    return staging, site, shards


def test_tracking_param_audit_allows_prose_and_blocks_real_urls(tmp_path: Path) -> None:
    staging, site, shards = _make_dirs(tmp_path / "clean")
    (shards / "evidence_docs.json").write_text(
        '{"text": "在 url 尾部动态注入结构化参数（如 `utm_source=tiktok&utm_medium=social_anchor`）"}\n',
        encoding="utf-8",
    )
    res = _run_deterministic_audits(
        staging=staging,
        public_site_dir=site,
        shards_dir=shards,
        broken_links_total=0,
        reject_synthetic_stubs=True,
    )
    assert res["tracking_params"] == 0

    for bad_url in (
        "https://example.cn/post/1?utm_source=share",
        "https://www.xiaohongshu.com/explore/abc?xsec_token=SECRET999",
    ):
        s2, p2, sh2 = _make_dirs(tmp_path / f"bad_{abs(hash(bad_url))}")
        (p2 / "index.html").write_text(f'<a href="{bad_url}">link</a>', encoding="utf-8")
        with pytest.raises(ValueError, match="AUDIT_TRACKING_PARAM_LEAK"):
            _run_deterministic_audits(
                staging=s2,
                public_site_dir=p2,
                shards_dir=sh2,
                broken_links_total=0,
                reject_synthetic_stubs=True,
            )
