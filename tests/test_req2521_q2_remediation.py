"""Regression tests for PR #295 Q1+Q2 Round 1 remediation (4 Majors + 4 Minors)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest


_ORG_A = "ORG-CBA-CLUBA"
_ORG_B = "ORG-CBA-CLUBB"
_PERS_X = "PERS-91a2b3c4d5e6f708"


def test_major1_roster_ledger_wired_through_build_person_card_and_refresh(tmp_path: Path) -> None:
    """roster_ledger 2026-2027 ACTIVE Club B overrides 2025-2026 Club A through build_person_card & refresh_instance_shards."""
    from cba_kb.instance_refresh import refresh_instance_shards
    from cba_kb.person_card_builder import build_person_card

    person_registry = {
        "schema": "cba-kb.person-registry.v1",
        "persons": [
            {
                "person_uid": _PERS_X,
                "canonical_name": "赵岩",
                "primary_club": "俱乐部A",
                "current_club": "俱乐部A",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "linked_player_uids": ["pid_zy_1"],
                "role_tenures": [
                    {
                        "role": "PLAYER",
                        "organization_id": _ORG_A,
                        "organization_name": "俱乐部A",
                        "season_start": "2024-2025",
                        "season_end": "2025-2026",
                    }
                ],
            }
        ],
    }
    master_rows = [
        {
            "player": "赵岩",
            "player_uid": "pid_zy_1",
            "season": "2025-2026",
            "club_official": "俱乐部A",
            "contract_type": "C类",
        }
    ]
    roster_ledger = [
        {
            "club": "俱乐部A",
            "organization_id": _ORG_A,
            "season": "2026-2027",
            "person_uid": _PERS_X,
            "player_name": "赵岩",
            "movement_category": "DEPARTED_OR_TRANSFERRED",
            "status": "DEPARTED_OR_TRANSFERRED",
        },
        {
            "club": "俱乐部B",
            "organization_id": _ORG_B,
            "season": "2026-2027",
            "person_uid": _PERS_X,
            "player_name": "赵岩",
            "movement_category": "JOINED",
            "status": "ACTIVE",
        },
    ]

    card = build_person_card(
        _PERS_X,
        season="2026-2027",
        master_rows=master_rows,
        person_registry=person_registry,
        roster_ledger=roster_ledger,
        visibility="public_safe",
        card_style="wiki_v241",
    )
    assert card["status"] == "BUILT"
    assert card["person"]["current_club"] == "俱乐部B"
    assert card["registration_profile"]["current_club"] == "俱乐部B"

    inst = tmp_path / "inst_ledger"
    inst.mkdir(parents=True, exist_ok=True)
    (inst / "operational_checkpoint.json").write_text(
        json.dumps({"release_id": "v2.5.2.1-ledger", "observed_until": "2026-11-29"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (inst / "organization_profiles.json").write_text(
        json.dumps(
            {
                "schema": "cba-kb.organization.v1",
                "organizations": [
                    {"organization_id": _ORG_A, "canonical_name": "俱乐部A", "short_name": "俱乐部A"},
                    {"organization_id": _ORG_B, "canonical_name": "俱乐部B", "short_name": "俱乐部B"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (inst / "person_registry.json").write_text(json.dumps(person_registry, ensure_ascii=False), encoding="utf-8")
    (inst / "master_rows.json").write_text(json.dumps(master_rows, ensure_ascii=False), encoding="utf-8")
    (inst / "club_season_roster_ledger.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in roster_ledger) + "\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "out_ledger"
    receipt = refresh_instance_shards(inst, out_dir, reject_synthetic_stubs=True)
    assert receipt["audit_passed"] is True
    p_html = (out_dir / "public_site" / "persons" / f"{_PERS_X.lower()}.html").read_text(encoding="utf-8")
    assert "俱乐部B" in p_html


def test_major2_empty_active_person_uids_does_not_fallback_to_all_roster(tmp_path: Path) -> None:
    """When active_person_uids=[], club page member directory must NOT fall back to listing all roster_persons."""
    from cba_kb.static_site_builder import build_multi_club_public_site

    club_a = {
        "schema": "cba-kb.club-card.v1",
        "visibility": "public_safe",
        "organization_id": _ORG_A,
        "club_name": "俱乐部A",
        "short_name": "俱乐部A",
        "markdown": "# 俱乐部A\n\n简介。\n",
        "citations": [],
    }
    club_b = {
        "schema": "cba-kb.club-card.v1",
        "visibility": "public_safe",
        "organization_id": _ORG_B,
        "club_name": "俱乐部B",
        "short_name": "俱乐部B",
        "markdown": "# 俱乐部B\n\n简介。\n",
        "citations": [],
    }
    person_card = {
        "schema": "cba-kb.person-card.v1",
        "visibility": "public_safe",
        "person_uid": _PERS_X,
        "person_name": "赵岩",
        "markdown": "# 赵岩\n\n## 职业履历\n- 俱乐部B\n",
        "citations": [],
        "registration_profile": {"current_club": "俱乐部B"},
    }

    site_dir = tmp_path / "site_empty_active"
    build_multi_club_public_site(
        club_entries=[
            {"club_card": club_a, "org_slug": "org-a", "active_person_uids": []},
            {"club_card": club_b, "org_slug": "org-b", "active_person_uids": [_PERS_X]},
        ],
        person_cards=[person_card],
        output_dir=site_dir,
        observed_until="2026-11-29",
    )
    club_a_html = (site_dir / "clubs" / "org-a" / "index.html").read_text(encoding="utf-8")
    assert "当季在册成员索引" not in club_a_html
    assert "赵岩" not in club_a_html


def test_major3_authoritative_current_club_permutation_invariant() -> None:
    """Tie-breaking in Priority 1 and Priority 2 is permutation-invariant."""
    from cba_kb.person_card_builder import resolve_authoritative_current_club

    dom = [{"season": "2026-2027", "club_official": "广东东阳光"}]
    fgn = [{"season": "2026-2027", "club": "深圳马可波罗"}]
    assert (
        resolve_authoritative_current_club(target_season="2026-2027", domestic_records=dom, foreign_records=fgn)
        == "广东东阳光"
    )

    ledger_ab = [
        {"season": "2026-2027", "club": "俱乐部A", "status": "ACTIVE", "updated_at": "2026-11-01"},
        {"season": "2026-2027", "club": "俱乐部B", "status": "ACTIVE", "updated_at": "2026-11-15"},
    ]
    ledger_ba = list(reversed(ledger_ab))
    assert (
        resolve_authoritative_current_club(target_season="2026-2027", roster_ledger=ledger_ab)
        == resolve_authoritative_current_club(target_season="2026-2027", roster_ledger=ledger_ba)
        == "俱乐部B"
    )


def test_major4_site_builders_fail_closed_on_broken_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both build_public_site and build_multi_club_public_site raise ValueError when an internal link is broken."""
    from cba_kb import static_site_builder
    from cba_kb.static_site_builder import build_multi_club_public_site, build_public_site

    monkeypatch.setattr(
        static_site_builder,
        "_markdown_to_html",
        lambda *args, **kwargs: '<p><a href="persons/nonexistent.html">断链</a></p>',
    )
    bad_club = {
        "schema": "cba-kb.club-card.v1",
        "visibility": "public_safe",
        "organization_id": _ORG_A,
        "club_name": "俱乐部A",
        "short_name": "俱乐部A",
        "markdown": "# 俱乐部A\n",
        "citations": [],
    }
    out1 = tmp_path / "broken_single"
    with pytest.raises(ValueError, match="PUBLIC_SITE_BROKEN_INTERNAL_LINKS"):
        build_public_site(club_card=bad_club, person_cards=[], output_dir=out1, observed_until="2026-11-29")
    assert not out1.exists()

    out2 = tmp_path / "broken_multi"
    with pytest.raises(ValueError, match="PUBLIC_SITE_BROKEN_INTERNAL_LINKS"):
        build_multi_club_public_site(
            club_entries=[{"club_card": bad_club, "org_slug": "org-a", "active_person_uids": []}],
            person_cards=[],
            output_dir=out2,
            observed_until="2026-11-29",
        )
    assert not out2.exists()


def test_minor1_bare_redacted_placeholder_fails_closed(tmp_path: Path) -> None:
    """Bare markdown link [官号](<redacted-drive-id>) fails closed without scheme."""
    from cba_kb.static_site_builder import build_public_site

    bad_club = {
        "schema": "cba-kb.club-card.v1",
        "visibility": "public_safe",
        "organization_id": _ORG_A,
        "club_name": "俱乐部A",
        "markdown": "# 俱乐部A\n\n- [官号](<redacted-drive-id>)\n",
        "citations": [],
    }
    with pytest.raises(ValueError, match="PUBLIC_SITE_REDACTED_DEAD_LINK"):
        build_public_site(club_card=bad_club, person_cards=[], output_dir=tmp_path / "bare_redacted")


def test_minor2_athlete_self_with_org_id_excluded_from_club_social() -> None:
    """ATHLETE_SELF and FAN_REPOST_WARNING with organization_id=ORG-CBA-* are excluded and never gain fabricated blue-V badge."""
    from cba_kb.club_card_builder import build_club_panorama_card
    from cba_kb.social_workbench import project_social_for_organization

    profiles = [
        {
            "person_uid": _PERS_X,
            "organization_id": _ORG_A,
            "canonical_name": "赵岩",
            "platform": "DOUYIN",
            "account_handle_or_id": "dy_zhaoyan",
            "clean_profile_url": "https://www.douyin.com/user/MS4wLjABAAAA_TestSecUid998877665544332211",
            "account_status": "HUMAN_VERIFIED",
            "operator_type": "ATHLETE_SELF",
        },
        {
            "person_uid": "PERS-FAN-01",
            "organization_id": _ORG_A,
            "canonical_name": "俱乐部A粉丝号",
            "platform": "DOUYIN",
            "account_handle_or_id": "cluba_fan_88",
            "clean_profile_url": "https://www.douyin.com/user/MS4wLjABAAAA_FanSecUid998877665544332211",
            "account_status": "HUMAN_VERIFIED",
            "operator_type": "FAN_REPOST_WARNING",
            "verification_badge": "",
        },
    ]
    proj = project_social_for_organization(_ORG_A, profiles=profiles, visibility="public_safe")
    assert proj["accounts"] == []

    card = build_club_panorama_card(
        "俱乐部A",
        organization_profile={"organization_id": _ORG_A, "canonical_name": "俱乐部A", "short_name": "俱乐部A"},
        social_profiles={"profiles": profiles},
        visibility="public_safe",
        card_style="wiki_v241",
    )
    assert "官方蓝V认证" not in card["markdown"]
    assert "cluba_fan_88" not in card["markdown"]


def test_minor3_duplicate_org_slug_raises(tmp_path: Path) -> None:
    """Colliding org_slug values fail closed rather than silently overwriting."""
    from cba_kb.static_site_builder import build_multi_club_public_site

    c1 = {
        "schema": "cba-kb.club-card.v1",
        "visibility": "public_safe",
        "organization_id": _ORG_A,
        "club_name": "俱乐部A",
        "markdown": "# 俱乐部A\n",
        "citations": [],
    }
    c2 = {
        "schema": "cba-kb.club-card.v1",
        "visibility": "public_safe",
        "organization_id": _ORG_B,
        "club_name": "俱乐部B",
        "markdown": "# 俱乐部B\n",
        "citations": [],
    }
    with pytest.raises(ValueError, match="PUBLIC_SITE_DUPLICATE_ORG_SLUG"):
        build_multi_club_public_site(
            club_entries=[
                {"club_card": c1, "org_slug": "same-slug"},
                {"club_card": c2, "org_slug": "same-slug"},
            ],
            person_cards=[],
            output_dir=tmp_path / "dup_slug",
        )


def test_round2_blocker1_strict_club_official_blue_v_only() -> None:
    """Only explicit operator_type=CLUB_OFFICIAL_BLUE_V + HUMAN_VERIFIED is projected; CLUB/ORG-CBA-* or missing operator_type is rejected."""
    from cba_kb.social_workbench import project_social_for_organization

    profiles = [
        {
            "person_uid": _ORG_A,
            "organization_id": _ORG_A,
            "entity_role": "CLUB",
            "canonical_name": "俱乐部A",
            "platform": "DOUYIN",
            "account_handle_or_id": "missing_op",
            "clean_profile_url": "https://www.douyin.com/user/MS4wLjABAAAA_MissingOp998877665544332211",
            "account_status": "HUMAN_VERIFIED",
        },
        {
            "person_uid": _ORG_A,
            "organization_id": _ORG_A,
            "entity_role": "CLUB",
            "canonical_name": "俱乐部A",
            "platform": "DOUYIN",
            "account_handle_or_id": "media_outlet",
            "clean_profile_url": "https://www.douyin.com/user/MS4wLjABAAAA_MediaOutlet8877665544332211",
            "account_status": "HUMAN_VERIFIED",
            "operator_type": "MEDIA_OUTLET",
        },
        {
            "person_uid": _ORG_A,
            "organization_id": _ORG_A,
            "entity_role": "CLUB",
            "canonical_name": "俱乐部A",
            "platform": "DOUYIN",
            "account_handle_or_id": "official_blue_v",
            "clean_profile_url": "https://www.douyin.com/user/MS4wLjABAAAA_OfficialBlueV877665544332211",
            "account_status": "HUMAN_VERIFIED",
            "operator_type": "CLUB_OFFICIAL_BLUE_V",
        },
    ]
    proj = project_social_for_organization(_ORG_A, profiles=profiles, visibility="public_safe")
    assert len(proj["accounts"]) == 1
    assert proj["accounts"][0]["account_handle_or_id"] == "official_blue_v"
    assert proj["accounts"][0]["operator_type"] == "CLUB_OFFICIAL_BLUE_V"


def test_round2_blocker2_generic_redacted_prefix_and_sitemap_llms_fail_closed(tmp_path: Path) -> None:
    """Any <redacted-*> or &lt;redacted- prefix fails closed across HTML, Markdown, sitemap.xml, and llms.txt."""
    from cba_kb.static_site_builder import build_public_site

    base_club = {
        "schema": "cba-kb.club-card.v1",
        "visibility": "public_safe",
        "organization_id": _ORG_A,
        "club_name": "俱乐部A",
        "markdown": "# 俱乐部A\n",
        "citations": [],
    }
    for bad_tok in ("<redacted-secret>", "<redacted-api-key>", "<redacted-token", "&lt;redacted-custom&gt;"):
        bad_club = {**base_club, "markdown": f"# 俱乐部A\n\n- {bad_tok}\n"}
        with pytest.raises(ValueError, match="PUBLIC_SITE_REDACTED_DEAD_LINK"):
            build_public_site(club_card=bad_club, person_cards=[], output_dir=tmp_path / "bad_md")

    # Also test llms.txt / sitemap.xml failure path (e.g. lead_plain_text injected with &lt;redacted-token)
    bad_person = {
        "schema": "cba-kb.person-card.v1",
        "visibility": "public_safe",
        "person_uid": _PERS_X,
        "person_name": "赵岩",
        "markdown": "# 赵岩\n",
        "lead_plain_text": "简介 &lt;redacted-secret",
        "citations": [],
    }
    with pytest.raises(ValueError, match="PUBLIC_SITE_REDACTED_DEAD_LINK"):
        build_public_site(club_card=base_club, person_cards=[bad_person], output_dir=tmp_path / "bad_llms")


def test_round2_major_no_unordered_clubs_hist_fallback() -> None:
    """Without registration, ledger, tenures, or current_club, reversed clubs_history never flips current_club."""
    from cba_kb.person_card_builder import build_person_card

    reg_ab = {
        "schema": "cba-kb.person-registry.v1",
        "persons": [
            {
                "person_uid": _PERS_X,
                "canonical_name": "赵岩",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "clubs_history": ["俱乐部A", "俱乐部B"],
                "role_tenures": [],
            }
        ],
    }
    reg_ba = {
        "schema": "cba-kb.person-registry.v1",
        "persons": [
            {
                "person_uid": _PERS_X,
                "canonical_name": "赵岩",
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "clubs_history": ["俱乐部B", "俱乐部A"],
                "role_tenures": [],
            }
        ],
    }
    c1 = build_person_card(_PERS_X, person_registry=reg_ab, visibility="public_safe", card_style="wiki_v241")
    c2 = build_person_card(_PERS_X, person_registry=reg_ba, visibility="public_safe", card_style="wiki_v241")
    assert c1["person"]["current_club"] is None
    assert c2["person"]["current_club"] is None
    assert c1["person"]["current_club"] == c2["person"]["current_club"]


def test_round3_major_departed_club_not_resurrected_by_fallback(tmp_path: Path) -> None:
    """Departed player with stale current_club and no new ACTIVE club must resolve current_club=None (never resurrect old club)."""
    from cba_kb.person_card_builder import build_person_card
    from cba_kb.static_site_builder import build_multi_club_public_site

    person_registry = {
        "schema": "cba-kb.person-registry.v1",
        "persons": [
            {
                "person_uid": _PERS_X,
                "canonical_name": "赵岩",
                "current_club": "俱乐部A",  # stale value in registry
                "primary_role": "PLAYER",
                "roles": ["PLAYER"],
                "linked_player_uids": ["pid_zy_1"],
                "role_tenures": [
                    {
                        "role": "PLAYER",
                        "organization_id": _ORG_A,
                        "organization_name": "俱乐部A",
                        "season_start": "2024-2025",
                        "season_end": "2025-2026",
                    }
                ],
            }
        ],
    }
    master_rows = [
        {
            "player": "赵岩",
            "player_uid": "pid_zy_1",
            "season": "2025-2026",
            "club_official": "俱乐部A",
            "contract_type": "C类",
        }
    ]
    roster_ledger = [
        {
            "club": "俱乐部A",
            "organization_id": _ORG_A,
            "season": "2026-2027",
            "person_uid": _PERS_X,
            "player_name": "赵岩",
            "movement_category": "DEPARTED_OR_TRANSFERRED",
            "status": "DEPARTED_OR_TRANSFERRED",
        }
    ]

    card = build_person_card(
        _PERS_X,
        season="2026-2027",
        master_rows=master_rows,
        person_registry=person_registry,
        roster_ledger=roster_ledger,
        visibility="public_safe",
        card_style="wiki_v241",
    )
    assert card["status"] == "BUILT"
    assert card["person"]["current_club"] is None
    assert card["registration_profile"]["current_club"] is None

    # Note 1: build_multi_club_public_site must NOT default unaffiliated person to validated_clubs[0]
    club_a = {
        "schema": "cba-kb.club-card.v1",
        "visibility": "public_safe",
        "organization_id": _ORG_A,
        "club_name": "俱乐部A",
        "short_name": "俱乐部A",
        "markdown": "# 俱乐部A\n",
        "citations": [],
    }
    site_dir = tmp_path / "site_unaffiliated"
    build_multi_club_public_site(
        club_entries=[{"club_card": club_a, "org_slug": "org-a", "active_person_uids": []}],
        person_cards=[card],
        output_dir=site_dir,
        observed_until="2026-11-29",
    )
    p_html = (site_dir / "persons" / f"{_PERS_X.lower()}.html").read_text(encoding="utf-8")
    assert '<nav class="squad-navbox">' not in p_html
    assert '"affiliation"' not in p_html


def test_round3_note2_sitemap_and_multi_club_redacted_fail_closed(tmp_path: Path) -> None:
    """sitemap.xml (via base_url) and build_multi_club_public_site independently fail closed on <redacted-*>."""
    from cba_kb.static_site_builder import build_multi_club_public_site, build_public_site

    base_club = {
        "schema": "cba-kb.club-card.v1",
        "visibility": "public_safe",
        "organization_id": _ORG_A,
        "club_name": "俱乐部A",
        "short_name": "俱乐部A",
        "markdown": "# 俱乐部A\n",
        "citations": [],
    }
    with pytest.raises(ValueError, match="PUBLIC_SITE_REDACTED_DEAD_LINK:sitemap.xml"):
        build_public_site(
            club_card=base_club,
            person_cards=[],
            output_dir=tmp_path / "bad_sitemap",
            base_url="https://example.invalid/<redacted-secret>",
        )

    bad_multi_club = {**base_club, "markdown": "# 俱乐部A\n\n- <redacted-secret>\n"}
    with pytest.raises(ValueError, match="PUBLIC_SITE_REDACTED_DEAD_LINK"):
        build_multi_club_public_site(
            club_entries=[{"club_card": bad_multi_club, "org_slug": "org-a", "active_person_uids": []}],
            person_cards=[],
            output_dir=tmp_path / "bad_multi",
        )


