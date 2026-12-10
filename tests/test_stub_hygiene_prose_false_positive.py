"""Regression test: STUB_FAKE_MARKER must not false-positive on natural English prose (v2.7.1)."""
from __future__ import annotations

import pytest

from cba_kb.stub_hygiene import SyntheticStubError, assert_no_synthetic_stubs, scan_for_synthetic_stubs


def test_stub_fake_marker_allows_natural_prose_and_blocks_real_stubs() -> None:
    clean_prose = [
        {"text": "Douyin/Kuaishou ticket refund dispute fake tickets 2025-2026"},
        {"text": "The guard used a pump fake at the free throw line."},
    ]
    for item in clean_prose:
        assert scan_for_synthetic_stubs(item) == []
        assert_no_synthetic_stubs(item)

    stub_cases = [
        {"account_handle_or_id": "FAKE123"},
        {"user_id": "fake_user_01"},
        {"person_uid": "PERS-FAKE-001"},
        {"note": "FAKE"},
    ]
    for case in stub_cases:
        findings = scan_for_synthetic_stubs(case)
        assert findings, f"Expected stub finding for {case}"
        with pytest.raises(SyntheticStubError):
            assert_no_synthetic_stubs(case)
