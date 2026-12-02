"""Strictly synthetic regression tests for REQ-260-2 (v2.6.0-2):
1. Cross-source same-season domestic & foreign deduplication + ABSORBED_SAME_EVENT accounting;
2. Verified PERS-* person page full contract block restoration;
3. Club card coaching staff season split & adjacent-season offseason diff;
4. Club card current-season-top / historical-reverse-order layout.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from cba_kb.canonical_projection import (
    deduplicate_cross_source_domestic_rows,
    deduplicate_cross_source_foreign_rows,
    deterministic_official_pers_uid,
    normalize_cn_date_to_iso,
)
from cba_kb.club_card_builder import build_club_panorama_card
from cba_kb.person_card_builder import build_person_card

SZ_ORG = "ORG-CBA-SHENZHEN"
BAYI_ORG = "ORG-CBA-BAYI"


def test_req260_2_domestic_dedup_merges_cn_date_and_preserves_temporal_states_and_conflicts() -> None:
    sha = hashlib.sha256(b"req260-2-dom").hexdigest()
    uid_a = deterministic_official_pers_uid("910001")
    uid_b = deterministic_official_pers_uid("910002")

    assert normalize_cn_date_to_iso("2028年7月31日") == "2028-07-31"
    assert normalize_cn_date_to_iso("2028-07-31") == "2028-07-31"

    rows = [
        # Same player, same season, same status (注册完成), Chinese date vs ISO date + "/" vs "未记录" -> MUST merge to 1
        {
            "organization_id": SZ_ORG,
            "season": "2026-2027",
            "player": "合成球员甲",
            "contract_category": "A1类",
            "contract_term_raw": "2028年7月31日",
            "registration_method": "自行培养",
            "former_club_raw": "/",
            "display_status": "注册完成",
            "_source_sha256": sha,
        },
        {
            "organization_id": SZ_ORG,
            "season": "2026-2027",
            "person_uid": uid_a,
            "player_uid": uid_a,
            "player": "合成球员甲",
            "contract_category": "A1类",
            "contract_expires_on": "2028-07-31",
            "registration_method": "自行培养",
            "former_club_raw": "未记录",
            "display_status": "注册完成",
            "collector_registration": True,
            "_source_sha256": sha,
        },
        # Same player, same season, DIFFERENT temporal state (预注册完成) -> MUST be preserved separately
        {
            "organization_id": SZ_ORG,
            "season": "2026-2027",
            "person_uid": uid_a,
            "player": "合成球员甲",
            "contract_category": "A1类",
            "contract_expires_on": "2028-07-31",
            "display_status": "预注册完成",
            "_source_sha256": sha,
        },
        # Substantive conflict on same player/season/status (C类 vs D类) -> merge to 1 winner + record conflict
        {
            "organization_id": SZ_ORG,
            "season": "2026-2027",
            "person_uid": uid_b,
            "player": "合成球员乙",
            "contract_category": "C类",
            "contract_expires_on": "2027-07-31",
            "display_status": "注册完成",
            "collector_registration": True,
            "_source_sha256": sha,
        },
        {
            "organization_id": SZ_ORG,
            "season": "2026-2027",
            "person_uid": uid_b,
            "player": "合成球员乙",
            "contract_category": "D类",
            "contract_expires_on": "2028-07-31",
            "display_status": "注册完成",
            "_source_sha256": sha,
        },
    ]

    deduped, absorbed, conflicts = deduplicate_cross_source_domestic_rows(rows, fallback_sha256=sha)
    assert len(deduped) == 3  # 甲(注册完成) + 甲(预注册完成) + 乙(注册完成)
    assert len(absorbed) == 2
    assert all(e["disposition"] == "ABSORBED_SAME_EVENT" for e in absorbed)
    assert len(conflicts) == 1
    assert conflicts[0]["winner_contract_category"] == "C类"
    assert conflicts[0]["challenger_contract_category"] == "D类"

    a_reg = [r for r in deduped if r["player"] == "合成球员甲" and r["display_status"] == "注册完成"][0]
    assert a_reg["person_uid"] == uid_a
    assert a_reg["contract_expires_on"] == "2028-07-31"
    assert a_reg["former_club_raw"] == "未记录"


def test_req260_2_foreign_dedup_inherits_en_position_jersey_and_drops_empty_shell() -> None:
    sha = hashlib.sha256(b"req260-2-for").hexdigest()
    uid_f = deterministic_official_pers_uid("920001")
    rows = [
        {
            "organization_id": SZ_ORG,
            "season": "2025-2026",
            "player_zh": "合成外援甲",
            "player_en": "SYNTH FOREIGN",
            "position": "C",
            "jersey_number": "16",
            "nationality": "SEN",
            "_source_sha256": sha,
        },
        {
            "organization_id": SZ_ORG,
            "season": "2025-2026",
            "person_uid": uid_f,
            "player_zh": "合成外援甲",
            "player_en": "-",
            "position": "-",
            "jersey_number": "-",
            "collector_registration": True,
            "_source_sha256": sha,
        },
    ]
    deduped, absorbed = deduplicate_cross_source_foreign_rows(rows, fallback_sha256=sha)
    assert len(deduped) == 1
    assert len(absorbed) == 1
    assert absorbed[0]["disposition"] == "ABSORBED_SAME_EVENT"
    assert deduped[0]["player_en"] == "SYNTH FOREIGN"
    assert deduped[0]["position"] == "C"
    assert deduped[0]["jersey_number"] == "16"
    assert deduped[0]["person_uid"] == uid_f


def test_req260_2_person_card_restores_contract_block_for_pers_uid() -> None:
    uid = deterministic_official_pers_uid("930001")
    pr = {
        "schema": "cba-kb.person-registry.v1",
        "persons": [
            {
                "person_uid": uid,
                "canonical_name": "合成老将丙",
                "roles": ["PLAYER"],
                "current_club": "深圳新世纪",
                "provider_player_ids": ["930001"],
                "record_links": [{"record_key": "cba_player_id:930001", "link_status": "same"}],
            }
        ],
    }
    master_rows = [
        {
            "person_uid": uid,
            "player_uid": uid,
            "player": "合成老将丙",
            "organization_id": SZ_ORG,
            "club_official": "深圳新世纪",
            "season": "2026-2027",
            "contract_category": "C类",
            "contract_expires_on": "2027-07-31",
            "registration_method": "合同期内",
            "display_status": "注册完成",
        },
        {
            "person_uid": uid,
            "player_uid": uid,
            "player": "合成老将丙",
            "organization_id": SZ_ORG,
            "club_official": "深圳新世纪",
            "season": "2025-2026",
            "contract_category": "C类",
            "contract_expires_on": "2026-07-31",
            "registration_method": "延续",
            "display_status": "注册完成",
        },
    ]
    card = build_person_card(
        uid,
        season="2026-2027",
        master_rows=master_rows,
        person_registry=pr,
        visibility="public_safe",
        card_style="wiki_v241",
    )
    assert card["status"] == "BUILT"
    md = card["markdown"]
    assert "## 注册与合同信息" in md
    assert "C类" in md
    assert "2027-07-31" in md
    assert "2025-2026" in md


def test_req260_2_club_layout_current_top_historical_reverse_and_adjacent_offseason_diff() -> None:
    org = {
        "organization_id": SZ_ORG,
        "canonical_name": "深圳新世纪",
        "short_name": "深圳",
        "league": "CBA",
        "city": "深圳",
    }
    master_rows = [
        {"organization_id": SZ_ORG, "club_official": "深圳新世纪", "season": "2017-2018", "player": "历史甲", "display_status": "注册完成"},
        {"organization_id": SZ_ORG, "club_official": "深圳新世纪", "season": "2025-2026", "player": "现役乙", "contract_category": "B类", "contract_expires_on": "2027-07-31", "display_status": "注册完成"},
        {"organization_id": SZ_ORG, "club_official": "深圳新世纪", "season": "2026-2027", "player": "现役乙", "contract_category": "B类", "contract_expires_on": "2027-07-31", "display_status": "注册完成"},
    ]
    staff = [
        {"organization_id": SZ_ORG, "season": "2025-2026", "person_name": "教练甲", "role": "HEAD_COACH"},
        {"organization_id": SZ_ORG, "season": "2026-2027", "person_name": "教练乙", "role": "HEAD_COACH"},
        {
            "organization_id": SZ_ORG,
            "season": "2026-2027",
            "person_uid": deterministic_official_pers_uid("940001"),
            "person_name": "教练乙",
            "role": "主教练",
        },
    ]
    coach_facets = [
        {
            "organization_id": SZ_ORG,
            "season": "2026-2027",
            "person_uid": deterministic_official_pers_uid("940002"),
            "person_name": "教练丙",
            "league_listed_role": "助理教练",
            "club_appointed_role": "总教练",
            "gameday_acting_role": "OBSERVED_EMPTY",
            "has_institutional_discrepancy": True,
            "discrepancy_code": "LEAGUE_VS_CLUB_ROLE_DISCREPANCY",
            "discrepancy_explanation": "League registration lists 助理教练 while club appointed 总教练.",
        }
    ]
    staff.append({"organization_id": SZ_ORG, "season": "2026-2027", "person_name": "教练丙", "role": "ASSISTANT_COACH"})
    res = build_club_panorama_card(
        "深圳",
        seasons=["2017-2018", "2025-2026", "2026-2027"],
        organization_profile=org,
        master_rows=master_rows,
        staff_snapshots=staff,
        coach_role_facets=coach_facets,
        visibility="public_safe",
        card_style="wiki_v241",
    )
    md = res["markdown"]
    # Offseason diff must compare adjacent latest seasons (2025-2026 -> 2026-2027), NOT 2017-2018 -> 2026-2027
    assert "对比周期：2025-2026 -> 2026-2027" in md
    assert "## 休赛期阵容变动" in md
    # Current season appears BEFORE historical archive; historical seasons appear in strict reverse order
    idx_curr = md.index("### 2026-2027 国内球员名单")
    idx_staff = md.index("## 教练组与治理角色")
    idx_off = md.index("## 休赛期阵容变动")
    idx_hist = md.index("## 跨赛季阵容名单（历史赛季档案 · 倒序）")
    idx_2526 = md.index("### 2025-2026 国内球员名单")
    idx_1718 = md.index("### 2017-2018 国内球员名单")
    assert idx_curr < idx_staff < idx_off < idx_hist < idx_2526 < idx_1718
    # Same-season duplicate staff (HEAD_COACH vs 主教练) deduped to 1; historical staff separated into 2025-2026
    assert md.count("教练乙（2026-2027）") == 1
    assert md.count("教练丙（2026-2027）") == 1
    assert "俱乐部任命 `总教练`" in md
    assert "联赛注册与俱乐部任命口径差异" in md
    assert "LEAGUE_VS_CLUB_ROLE_DISCREPANCY" not in md
    assert "OBSERVED_EMPTY" not in md
    assert "### 2025-2026 历史教练组与治理角色" in md
    assert "教练甲（2025-2026）" in md
