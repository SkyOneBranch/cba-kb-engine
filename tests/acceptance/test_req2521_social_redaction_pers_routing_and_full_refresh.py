"""Acceptance tests for REQ-2521 (cba-kb-engine v2.5.2.1).

Covers:
- P0-E1: Public social URL redaction exemption (douyin/iesdouyin/xiaohongshu/xhslink/weibo),
  m.douyin.com / iesdouyin.com URL normalization, club official blue-V projection,
  and fail-closed zero-<redacted-*> dead-link gate.
- P0-E2: PERS-* primary-key contract mounting (master_rows/foreign_rows) and
  deterministic authoritative current_club resolution (fixing unordered clubs_hist[-1]).
- P0-E3: Full wiki card refresh in instance_refresh (eliminating 2-line minimal stub),
  multi-club shared /persons/pers-*.html routing, active-season squad-navbox filtering,
  longest-full-name entity linking with middle-dot guard, and club homepage blue-V section.
- P0-E4: Pre-flattened stats fast-path (<0.2s) and sanitized Oracle Japan templates.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest


_ORG_SZ = "ORG-CBA-SZ"
_ORG_GD = "ORG-CBA-GD"

_PERS_ZHOU = "PERS-01627b33f08e8956"
_PERS_HE = "PERS-22b47c88d91e4a01"
_PERS_CHRIS = "PERS-33c58d99e02f5b02"
_PERS_ALIZE = "PERS-44d69e00f13a6c03"
_PERS_WIGGINS = "PERS-55e70f11a24b7d04"

_DOUYIN_SEC_UID = "MS4wLjABAAAA_PFdvwFoxTGK90S7K_f8WEKCid-Uf_g2FcFywQaBmLM"
_DOUYIN_SEC_UID_2 = "MS4wLjABAAAA_K9xLmNpQrStUvWxYz23456789AbCdEfGhIjKlMnOpQ"
_SHA_A = "a" * 64
_SHA_B = "b" * 64


def test_p0_e1_social_url_redaction_exemption_and_normalization(tmp_path: Path) -> None:
    """Whitelisted public social URLs survive consumer redaction; spoofed/Drive URLs still scrub; <redacted-*> links fail-closed."""
    from cba_kb.consumer_surface import scrub_raw_drive_ids_for_consumer
    from cba_kb.social_workbench import clean_social_url_and_share_text, project_social_for_organization
    from cba_kb.static_site_builder import build_public_site

    douyin_url = f"https://www.douyin.com/user/{_DOUYIN_SEC_UID}"
    xhs_url = "https://www.xiaohongshu.com/user/profile/5f8a9b0c2d3e4f5a6b7c8d9e"
    weibo_url = "https://weibo.com/u/28491029384756102938"
    sub_douyin = f"https://v.douyin.com/user/{_DOUYIN_SEC_UID}"

    # 1) Whitelisted public social URLs are preserved verbatim
    for url in (douyin_url, xhs_url, weibo_url, sub_douyin):
        scrubbed = scrub_raw_drive_ids_for_consumer(f"主页：{url}")
        assert url in scrubbed
        assert "<redacted-drive-id>" not in scrubbed

    # 2) Non-whitelisted / spoofed domain / bare token / Drive URL / local path MUST still be redacted
    spoofed = f"https://evil-douyin.com/user/{_DOUYIN_SEC_UID}"
    assert "<redacted-drive-id>" in scrub_raw_drive_ids_for_consumer(spoofed)
    assert _DOUYIN_SEC_UID not in scrub_raw_drive_ids_for_consumer(spoofed)

    bare = f"raw token {_DOUYIN_SEC_UID}"
    assert "<redacted-drive-id>" in scrub_raw_drive_ids_for_consumer(bare)
    assert _DOUYIN_SEC_UID not in scrub_raw_drive_ids_for_consumer(bare)

    drive_url = "https://" + "drive" + ".google." + "com/file/d/2AbCdEfGhIjKlMnOpQrStUvWxYz/view"
    assert scrub_raw_drive_ids_for_consumer(drive_url) == "<redacted-drive-url>"

    known_id = "2KnownDriveIdToken9876543210"
    mixed_query = f"{douyin_url}?ref={known_id}"
    scrubbed_mixed = scrub_raw_drive_ids_for_consumer(mixed_query, known_drive_ids=[known_id])
    assert douyin_url in scrubbed_mixed
    assert known_id not in scrubbed_mixed
    assert "<redacted-drive-id>" in scrubbed_mixed

    # 3) Mobile / iesdouyin share URL normalization
    assert (
        clean_social_url_and_share_text(
            f"复制打开抖音 https://m.douyin.com/share/user/{_DOUYIN_SEC_UID}?utm_source=copy_link"
        )
        == douyin_url
    )
    assert (
        clean_social_url_and_share_text(
            f"https://www.iesdouyin.com/share/user/{_DOUYIN_SEC_UID}/?share_id=9988"
        )
        == douyin_url
    )

    # 4) Club official blue-V projection
    profiles = [
        {
            "person_uid": _ORG_GD,
            "organization_id": _ORG_GD,
            "canonical_name": "广东宏远华南虎",
            "platform": "DOUYIN",
            "account_handle_or_id": "gd_hongyuan_official",
            "clean_profile_url": f"https://www.douyin.com/user/{_DOUYIN_SEC_UID_2}",
            "verification_badge": "官方蓝V认证",
            "account_status": "HUMAN_VERIFIED",
            "operator_type": "CLUB_OFFICIAL_BLUE_V",
        },
        {
            "person_uid": _ORG_GD,
            "organization_id": _ORG_GD,
            "canonical_name": "广东宏远粉丝号",
            "platform": "DOUYIN",
            "account_handle_or_id": "gd_fan_unverified",
            "clean_profile_url": f"https://www.douyin.com/user/{_DOUYIN_SEC_UID}",
            "account_status": "CANDIDATE_UNVERIFIED",
            "operator_type": "FAN_REPOST_WARNING",
        },
    ]
    proj = project_social_for_organization(_ORG_GD, profiles=profiles, visibility="public_safe")
    assert len(proj["accounts"]) == 1
    assert proj["accounts"][0]["operator_type"] == "CLUB_OFFICIAL_BLUE_V"

    # 5) Exported site with <redacted-drive-id> in href or social URL fails closed
    bad_club_card = {
        "schema": "cba-kb.club-card.v1",
        "visibility": "public_safe",
        "organization_id": _ORG_GD,
        "club_name": "广东东阳光",
        "markdown": "# 广东东阳光\n\n- 抖音：[官号](https://www.douyin.com/user/<redacted-drive-id>)\n",
        "citations": [],
    }
    with pytest.raises(ValueError):
        build_public_site(
            club_card=bad_club_card,
            person_cards=[],
            output_dir=tmp_path / "bad_site",
            observed_until="2026-11-28",
        )


def test_p0_e2_pers_contract_mounting_and_authoritative_current_club(tmp_path: Path) -> None:
    """PERS-* queries mount master/foreign registration & contract details and resolve authoritative current_club."""
    from cba_kb.person_card_builder import (
        build_person_card,
        resolve_authoritative_current_club,
        resolve_person_query,
    )

    person_registry = {
        "schema": "cba-kb.person-registry.v1",
        "persons": [
            {
                "person_uid": _PERS_ZHOU,
                "canonical_name": "周鹏",
                "primary_club": "广东宏远",
                "current_club": "深圳马可波罗",  # stale value that must be overridden by 2026-2027 authoritative roster
                "linked_player_uids": ["pid_zp_11"],
                "provider_player_ids": ["cba_zp_11"],
                "role_tenures": [
                    # Deliberately unordered: 2026-2027 Guangdong first, 2022-2026 Shenzhen last
                    {"role": "PLAYER", "organization_id": _ORG_GD, "organization_name": "广东东阳光", "season_start": "2026-2027", "season_end": "2026-2027"},
                    {"role": "PLAYER", "organization_id": _ORG_SZ, "organization_name": "深圳马可波罗", "season_start": "2022-2023", "season_end": "2025-2026"},
                ],
            },
            {
                "person_uid": _PERS_HE,
                "canonical_name": "贺希宁",
                "primary_club": "深圳马可波罗",
                "current_club": "北京控股",  # stale historical loan club
                "linked_player_uids": ["pid_hxn_3"],
                "provider_player_ids": ["cba_hxn_3"],
                "role_tenures": [
                    {"role": "PLAYER", "organization_id": _ORG_SZ, "organization_name": "深圳马可波罗", "season_start": "2018-2019", "season_end": "2026-2027"},
                    {"role": "PLAYER", "organization_id": "ORG-CBA-BK", "organization_name": "北京控股", "season_start": "2015-2016", "season_end": "2017-2018"},
                ],
            },
            {
                "person_uid": _PERS_CHRIS,
                "canonical_name": "约书亚·克里斯托弗",
                "linked_player_uids": ["pid_chris_9"],
                "role_tenures": [
                    {"role": "PLAYER", "organization_id": _ORG_SZ, "organization_name": "深圳马可波罗", "season_start": "2026-2027", "season_end": "2026-2027"},
                ],
            },
        ],
    }
    master_rows = [
        {
            "player": "周鹏",
            "player_uid": "pid_zp_11",
            "season": "2025-2026",
            "club_official": "深圳马可波罗",
            "contract_type": "C类",
            "contract_term": "1年",
            "jersey_number": "11",
        },
        {
            "player": "周鹏",
            "player_uid": "pid_zp_11",
            "season": "2026-2027",
            "club_official": "广东东阳光",
            "contract_type": "C类",
            "contract_term": "2年",
            "jersey_number": "11",
        },
        {
            "player": "贺希宁",
            "player_uid": "pid_hxn_3",
            "season": "2026-2027",
            "club_official": "深圳马可波罗",
            "contract_type": "D类",
            "contract_term": "4年",
            "jersey_number": "3",
        },
    ]
    foreign_rows = [
        {
            "player_zh": "约书亚·克里斯托弗",
            "player_en": "Joshua Christopher",
            "player_uid": "pid_chris_9",
            "season": "2026-2027",
            "club": "深圳马可波罗",
            "jersey_number": "9",
            "position": "后卫",
            "nationality": "美国",
        }
    ]

    # 1) resolve_person_query by PERS-* mounts master_rows & resolves 2026-2027 club
    res_zhou = resolve_person_query(
        _PERS_ZHOU,
        master_rows=master_rows,
        foreign_rows=foreign_rows,
        person_registry=person_registry,
    )
    assert res_zhou["status"] == "RESOLVED"
    assert len(res_zhou["person"]["domestic_records"]) == 2
    assert res_zhou["person"]["current_club"] == "广东东阳光"

    # 2) build_person_card by PERS-* renders C类 / D类 contracts and authoritative club
    card_zhou = build_person_card(
        _PERS_ZHOU,
        season="2026-2027",
        master_rows=master_rows,
        foreign_rows=foreign_rows,
        person_registry=person_registry,
        visibility="public_safe",
        card_style="wiki_v241",
    )
    assert card_zhou["status"] == "BUILT"
    assert "广东东阳光" in card_zhou["markdown"]
    assert "C类" in card_zhou["markdown"]
    assert card_zhou["person"]["current_club"] == "广东东阳光"

    card_he = build_person_card(
        _PERS_HE,
        season="2026-2027",
        master_rows=master_rows,
        foreign_rows=foreign_rows,
        person_registry=person_registry,
        visibility="public_safe",
        card_style="wiki_v241",
    )
    assert card_he["status"] == "BUILT"
    assert card_he["person"]["current_club"] == "深圳马可波罗"
    assert "D类" in card_he["markdown"]

    card_chris = build_person_card(
        _PERS_CHRIS,
        season="2026-2027",
        master_rows=master_rows,
        foreign_rows=foreign_rows,
        person_registry=person_registry,
        visibility="public_safe",
        card_style="wiki_v241",
    )
    assert card_chris["status"] == "BUILT"
    assert len(card_chris["person"]["foreign_records"]) == 1

    # 3) Direct unit check for resolve_authoritative_current_club priority & DEPARTED exclusion
    assert (
        resolve_authoritative_current_club(
            target_season="2026-2027",
            roster_ledger=[
                {"season": "2026-2027", "club": "深圳马可波罗", "status": "DEPARTED_OR_TRANSFERRED"},
                {"season": "2026-2027", "club": "广东东阳光", "status": "ACTIVE"},
            ],
            role_tenures=[
                {"organization_name": "深圳马可波罗", "season_start": "2022-2023", "season_end": "2025-2026"},
            ],
        )
        == "广东东阳光"
    )


def test_p0_e3_full_wiki_refresh_shared_person_pool_navbox_and_longest_name_links(tmp_path: Path) -> None:
    """refresh_instance_shards produces full wiki cards, shared /persons/pers-*.html, active-season navbox, whole-name foreign links & club blue-V."""
    from cba_kb.instance_refresh import refresh_instance_shards

    inst = tmp_path / "inst_v2521"
    inst.mkdir(parents=True, exist_ok=True)

    (inst / "operational_checkpoint.json").write_text(
        json.dumps({"release_id": "v2.5.2.1-inst", "observed_until": "2026-11-29"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (inst / "organization_profiles.json").write_text(
        json.dumps(
            {
                "schema": "cba-kb.organization.v1",
                "organizations": [
                    {
                        "organization_id": _ORG_SZ,
                        "canonical_name": "深圳新世纪烈豹",
                        "short_name": "深圳马可波罗",
                        "aliases": ["深圳", "深圳马可波罗"],
                        "external_ids": {"cba_team_id": "team_sz"},
                    },
                    {
                        "organization_id": _ORG_GD,
                        "canonical_name": "广东宏远华南虎",
                        "short_name": "广东东阳光",
                        "aliases": ["广东", "广东宏远"],
                        "external_ids": {"cba_team_id": "team_gd"},
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (inst / "person_registry.json").write_text(
        json.dumps(
            {
                "schema": "cba-kb.person-registry.v1",
                "persons": [
                    {
                        "person_uid": _PERS_ZHOU,
                        "canonical_name": "周鹏",
                        "primary_club": "广东宏远",
                        "current_club": "广东东阳光",
                        "primary_role": "PLAYER",
                        "roles": ["PLAYER"],
                        "linked_player_uids": ["pid_zp_11"],
                        "role_tenures": [
                            {"role": "PLAYER", "organization_id": _ORG_SZ, "organization_name": "深圳马可波罗", "season_start": "2022-2023", "season_end": "2025-2026"},
                            {"role": "PLAYER", "organization_id": _ORG_GD, "organization_name": "广东东阳光", "season_start": "2026-2027", "season_end": "2026-2027"},
                        ],
                    },
                    {
                        "person_uid": _PERS_HE,
                        "canonical_name": "贺希宁",
                        "primary_club": "深圳马可波罗",
                        "current_club": "深圳马可波罗",
                        "primary_role": "PLAYER",
                        "roles": ["PLAYER"],
                        "linked_player_uids": ["pid_hxn_3"],
                        "role_tenures": [
                            {"role": "PLAYER", "organization_id": _ORG_SZ, "organization_name": "深圳马可波罗", "season_start": "2018-2019", "season_end": "2026-2027"},
                        ],
                    },
                    {
                        "person_uid": _PERS_CHRIS,
                        "canonical_name": "约书亚·克里斯托弗",
                        "aliases": ["克里斯托弗"],
                        "primary_club": "深圳马可波罗",
                        "current_club": "深圳马可波罗",
                        "primary_role": "PLAYER",
                        "roles": ["PLAYER"],
                        "role_tenures": [
                            {"role": "PLAYER", "organization_id": _ORG_SZ, "organization_name": "深圳马可波罗", "season_start": "2026-2027", "season_end": "2026-2027"},
                        ],
                    },
                    {
                        "person_uid": _PERS_ALIZE,
                        "canonical_name": "阿立兹·约翰逊",
                        "aliases": ["阿立兹"],
                        "primary_club": "深圳马可波罗",
                        "current_club": "深圳马可波罗",
                        "primary_role": "PLAYER",
                        "roles": ["PLAYER"],
                        "role_tenures": [
                            {"role": "PLAYER", "organization_id": _ORG_SZ, "organization_name": "深圳马可波罗", "season_start": "2026-2027", "season_end": "2026-2027"},
                        ],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (inst / "master_rows.json").write_text(
        json.dumps(
            [
                {"player": "周鹏", "player_uid": "pid_zp_11", "season": "2025-2026", "club_official": "深圳马可波罗", "contract_type": "C类", "jersey_number": "11"},
                {"player": "周鹏", "player_uid": "pid_zp_11", "season": "2026-2027", "club_official": "广东东阳光", "contract_type": "C类", "jersey_number": "11"},
                {"player": "贺希宁", "player_uid": "pid_hxn_3", "season": "2026-2027", "club_official": "深圳马可波罗", "contract_type": "D类", "jersey_number": "3"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # 德马吉奥·维金斯 is present in foreign_rows / roster_ledger even if omitted from person_registry
    (inst / "foreign_rows.json").write_text(
        json.dumps(
            [
                {"player_zh": "约书亚·克里斯托弗", "player_en": "Joshua Christopher", "season": "2026-2027", "club": "深圳马可波罗", "jersey_number": "9"},
                {"player_zh": "阿立兹·约翰逊", "player_en": "Alize Johnson", "season": "2026-2027", "club": "深圳马可波罗", "jersey_number": "24"},
                {"player_zh": "德马吉奥·维金斯", "player_en": "Demajeo Wiggins", "season": "2025-2026", "club": "深圳马可波罗", "jersey_number": "35"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (inst / "club_season_roster_ledger.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"club": "深圳马可波罗", "organization_id": _ORG_SZ, "season": "2025-2026", "person_uid": _PERS_ZHOU, "player_name": "周鹏", "movement_category": "RETAINED", "status": "ACTIVE"}, ensure_ascii=False),
                json.dumps({"club": "深圳马可波罗", "organization_id": _ORG_SZ, "season": "2026-2027", "person_uid": _PERS_ZHOU, "player_name": "周鹏", "movement_category": "DEPARTED_OR_TRANSFERRED", "status": "DEPARTED_OR_TRANSFERRED"}, ensure_ascii=False),
                json.dumps({"club": "广东东阳光", "organization_id": _ORG_GD, "season": "2026-2027", "person_uid": _PERS_ZHOU, "player_name": "周鹏", "movement_category": "JOINED", "status": "ACTIVE"}, ensure_ascii=False),
                json.dumps({"club": "深圳马可波罗", "organization_id": _ORG_SZ, "season": "2026-2027", "person_uid": _PERS_HE, "player_name": "贺希宁", "movement_category": "RETAINED", "status": "ACTIVE"}, ensure_ascii=False),
                json.dumps({"club": "深圳马可波罗", "organization_id": _ORG_SZ, "season": "2026-2027", "person_uid": _PERS_CHRIS, "player_name": "约书亚·克里斯托弗", "movement_category": "JOINED", "status": "ACTIVE"}, ensure_ascii=False),
                json.dumps({"club": "深圳马可波罗", "organization_id": _ORG_SZ, "season": "2026-2027", "person_uid": _PERS_ALIZE, "player_name": "阿立兹·约翰逊", "movement_category": "JOINED", "status": "ACTIVE"}, ensure_ascii=False),
                json.dumps({"club": "深圳马可波罗", "organization_id": _ORG_SZ, "season": "2025-2026", "person_uid": _PERS_WIGGINS, "player_name": "德马吉奥·维金斯", "movement_category": "DEPARTED_OR_TRANSFERRED", "status": "DEPARTED_OR_TRANSFERRED"}, ensure_ascii=False),
            ]
        ) + "\n",
        encoding="utf-8",
    )
    (inst / "story_records.jsonl").write_text(
        json.dumps(
            {
                "schema": "cba-kb.story-record.v1",
                "story_id": "story_a1b2c3d4a1b2c3d4a1b2c3d4",
                "title": "深圳队外援轮换报道",
                "occurred_season": "2026-2027",
                "occurred_date": "2026-11-28",
                "published_at": "2026-11-28T10:00:00Z",
                "canonical_source": {"title": "CBA官网新闻", "url": "https://www.cbaleague.com/news/20261128"},
                "deduped_reprints": [],
                "participants": [
                    {
                        "person_uid": _PERS_CHRIS,
                        "role": "SUBJECT_INTERVIEWEE",
                        "display_name": "约书亚·克里斯托弗",
                        "public_perspective_summary": "约书亚·克里斯托弗在深圳队训练中表现活跃。",
                        "internal_verbatim_or_note": None,
                    }
                ],
                "organization_ids": [_ORG_SZ],
                "organization_summary": "约书亚·克里斯托弗与阿立兹·约翰逊在训练中状态良好，克里斯托弗外线手感火热。",
                "visibility_policy": {"public_export": True, "public_safe_allowed": True},
                "review_status": "VERIFIED",
            },
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )
    (inst / "social_profiles.json").write_text(
        json.dumps(
            {
                "schema": "cba-kb.social-profiles.v1",
                "profiles": [
                    {
                        "person_uid": _PERS_ZHOU,
                        "platform": "DOUYIN",
                        "account_handle_or_id": "dy_zhoupeng_11",
                        "clean_profile_url": f"https://www.douyin.com/user/{_DOUYIN_SEC_UID}",
                        "verification_badge": "个人认证",
                        "account_status": "HUMAN_VERIFIED",
                        "operator_type": "ATHLETE_SELF",
                    },
                    {
                        "person_uid": _ORG_GD,
                        "organization_id": _ORG_GD,
                        "canonical_name": "广东宏远华南虎",
                        "platform": "DOUYIN",
                        "account_handle_or_id": "gd_hongyuan_official",
                        "clean_profile_url": f"https://www.douyin.com/user/{_DOUYIN_SEC_UID_2}",
                        "verification_badge": "官方蓝V认证",
                        "account_status": "HUMAN_VERIFIED",
                        "operator_type": "CLUB_OFFICIAL_BLUE_V",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    out_dir = tmp_path / "refresh_out"
    receipt = refresh_instance_shards(inst, out_dir, reject_synthetic_stubs=True)
    assert receipt["audit_passed"] is True
    assert receipt["audits"]["broken_links"] == 0

    site = out_dir / "public_site"
    assert (site / "index.html").is_file()
    sz_index = site / "clubs" / "org-cba-sz" / "index.html"
    gd_index = site / "clubs" / "org-cba-gd" / "index.html"
    assert sz_index.is_file()
    assert gd_index.is_file()

    # Shared lifetime person pool: only ONE page for Zhou Peng
    zhou_page = site / "persons" / f"{_PERS_ZHOU.lower()}.html"
    assert zhou_page.is_file()
    assert not (site / "clubs" / "org-cba-sz" / "persons").exists()
    assert not (site / "clubs" / "org-cba-gd" / "persons").exists()

    zhou_html = zhou_page.read_text(encoding="utf-8")
    # Full wiki card (NOT 2-line minimal stub)
    assert "infobox" in zhou_html
    assert "C类" in zhou_html
    assert "广东东阳光" in zhou_html
    # Intact Douyin URL with 0 <redacted-drive-id>
    assert _DOUYIN_SEC_UID in zhou_html
    assert "redacted-drive-id" not in zhou_html

    # Shenzhen page links to shared ../../persons/pers-01627b33f08e8956.html
    sz_html = sz_index.read_text(encoding="utf-8")
    assert f"../../persons/{_PERS_ZHOU.lower()}.html" in sz_html
    # Whole-name foreign linking (zero half-links across middle dot)
    assert ">约书亚·克里斯托弗</a>" in sz_html
    assert ">阿立兹·约翰逊</a>" in sz_html
    assert "约书亚·<a" not in sz_html
    assert "</a>·约翰逊" not in sz_html

    # Demajeo Wiggins page generated (zero missing pages)
    person_htmls = list((site / "persons").glob("*.html"))
    assert any("德马吉奥·维金斯" in p.read_text(encoding="utf-8") for p in person_htmls)

    # Active-season squad-navbox isolation: He Xining's navbox on Shenzhen excludes departed Zhou Peng
    he_html = (site / "persons" / f"{_PERS_HE.lower()}.html").read_text(encoding="utf-8")
    assert '<nav class="squad-navbox">' in he_html
    he_navbox = he_html.split('<nav class="squad-navbox">')[1].split("</nav>")[0]
    assert "周鹏" not in he_navbox

    # Guangdong club homepage renders official blue-V social section
    gd_html = gd_index.read_text(encoding="utf-8")
    assert "官方社交媒体" in gd_html
    assert _DOUYIN_SEC_UID_2 in gd_html


def test_p0_e4_flattened_stats_fast_path_and_oracle_japan_templates() -> None:
    """Pre-flattened PERS-* stats short-circuit in <0.2s and Oracle Japan templates exist with zero real secrets."""
    from cba_kb.mcp_tools import _normalize_and_bridge_stats_records
    import subprocess
    import sys

    season_rows = [
        {
            "person_uid": f"PERS-FAST-{i:04d}",
            "season": "2026-2027",
            "club": "广东东阳光",
            "games_played": 20,
            "points_per_game": 15.5,
            "rebounds_per_game": 4.2,
            "assists_per_game": 3.1,
        }
        for i in range(1000)
    ]
    game_rows = [
        {
            "person_uid": f"PERS-FAST-{i:04d}",
            "season": "2026-2027",
            "game_date": "2026-11-20",
            "club": "广东东阳光",
            "opponent": "深圳马可波罗",
            "points": 22,
            "rebounds": 5,
            "assists": 4,
        }
        for i in range(1000)
    ]

    t0 = time.perf_counter()
    norm_s, norm_g = _normalize_and_bridge_stats_records(season_rows, game_rows, [], [])
    elapsed = time.perf_counter() - t0
    assert len(norm_s) == 1000
    assert len(norm_g) == 1000
    assert norm_s[0]["points_per_game"] == 15.5
    assert norm_g[0]["points"] == 22
    assert elapsed < 0.2

    repo_root = Path(__file__).resolve().parents[2]
    oj_dir = repo_root / "config" / "oracle_japan"
    caddy = oj_dir / "Caddyfile.example"
    service = oj_dir / "cba-kb-mcp.service.example"
    backup = oj_dir / "weekly_r2_cold_backup.sh.example"
    for f in (caddy, service, backup):
        assert f.is_file(), f"Missing template: {f}"

    caddy_txt = caddy.read_text(encoding="utf-8")
    assert ":443" in caddy_txt
    assert "127.0.0.1:8787" in caddy_txt
    assert "/mcp" in caddy_txt
    assert "/healthz" in caddy_txt
    assert "/wiki" in caddy_txt

    svc_txt = service.read_text(encoding="utf-8")
    assert "127.0.0.1" in svc_txt
    assert "8787" in svc_txt

    bak_txt = backup.read_text(encoding="utf-8")
    assert ".tar.zst" in bak_txt

    proc = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "check_secrets.py"), str(caddy), str(service), str(backup)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
