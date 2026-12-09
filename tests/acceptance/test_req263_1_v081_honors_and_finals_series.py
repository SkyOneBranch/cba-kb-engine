"""REQ-263-1 (v2.6.3-1) Acceptance Tests: v081 club_honors, standings win-rate & RUNNER_UP series flip.

100% synthetic/sanitized fixtures mirroring `cba-kb.club-season-standing.v1` and `cba-kb.club-honors.v1`.
"""
from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_auth import AuthContext
from cba_kb.mcp_tools import KnowledgeDataset
from cba_kb.semantic_invariants import run_semantic_invariants


def _write_synthetic_v081_snapshot(
    inst: Path,
    *,
    include_honors: bool = True,
    pack_in_shared_core: bool = False,
) -> None:
    inst.mkdir(parents=True, exist_ok=True)
    (inst / "operational_checkpoint.json").write_text(
        json.dumps({"release_id": "v2.6.3-1-syn", "observed_until": "2026-12-03"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (inst / "organization_profiles.json").write_text(
        json.dumps(
            {
                "schema": "cba-kb.organization.v1",
                "organizations": [
                    {
                        "organization_id": "ORG-CBA-GUANGDONG",
                        "canonical_name": "广东宏远华南虎",
                        "short_name": "广东东阳光",
                        "aliases": ["广东", "广东宏远", "广东东莞银行"],
                        "status": "ACTIVE",
                    },
                    {
                        "organization_id": "ORG-CBA-JIANGSU",
                        "canonical_name": "江苏肯帝亚龙",
                        "short_name": "江苏肯帝亚",
                        "aliases": ["江苏", "江苏南钢", "江苏龙"],
                        "status": "ACTIVE",
                    },
                    {
                        "organization_id": "ORG-CBA-QINGDAO",
                        "canonical_name": "青岛国信海天雄鹰",
                        "short_name": "青岛国信制药",
                        "aliases": ["青岛", "青岛国信海天"],
                        "status": "ACTIVE",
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
                        "person_uid": "PERS-SYN-0001",
                        "canonical_name": "胡明轩",
                        "primary_club": "广东宏远华南虎",
                        "current_club": "广东东阳光",
                        "primary_role": "PLAYER",
                        "roles": ["PLAYER"],
                        "role_tenures": [
                            {
                                "organization_id": "ORG-CBA-GUANGDONG",
                                "organization_name": "广东东阳光",
                                "season_start": "2025-2026",
                                "season_end": "2025-2026",
                                "role": "PLAYER",
                            },
                            {
                                "organization_id": "ORG-CBA-GUANGDONG",
                                "organization_name": "广东东阳光",
                                "season_start": "2025-2026",
                                "season_end": "2025-2026",
                                "role": "PLAYER",
                            },
                        ],
                    },
                    {
                        "person_uid": "PERS-SYN-0002",
                        "canonical_name": "刘泽希",
                        "primary_club": "江苏肯帝亚",
                        "current_club": "江苏肯帝亚",
                        "primary_role": "PLAYER",
                        "roles": ["PLAYER"],
                        "role_tenures": [
                            {
                                "organization_id": "ORG-CBA-JIANGSU",
                                "organization_name": "江苏肯帝亚",
                                "season_start": "2025-2026",
                                "season_end": "2025-2026",
                                "role": "PLAYER",
                            }
                        ],
                    },
                    {
                        "person_uid": "PERS-SYN-0003",
                        "canonical_name": "王睿泽",
                        "primary_club": "青岛国信制药",
                        "current_club": "青岛国信制药",
                        "primary_role": "PLAYER",
                        "roles": ["PLAYER"],
                        "role_tenures": [
                            {
                                "organization_id": "ORG-CBA-QINGDAO",
                                "organization_name": "青岛国信制药",
                                "season_start": "2025-2026",
                                "season_end": "2025-2026",
                                "role": "PLAYER",
                            }
                        ],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (inst / "master_rows.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "person_uid": "PERS-SYN-0001",
                        "player": "胡明轩",
                        "season": "2025-2026",
                        "organization_id": "ORG-CBA-GUANGDONG",
                        "club_official": "广东东阳光",
                        "contract_category": "D",
                        "contract_expires_on": "2028-07-31",
                        "registration_method": "延续合同",
                        "display_status": "注册完成",
                        "display_coverage_status": "完整",
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "person_uid": "PERS-SYN-0002",
                        "player": "刘泽希",
                        "season": "2025-2026",
                        "organization_id": "ORG-CBA-JIANGSU",
                        "club_official": "江苏肯帝亚",
                        "contract_category": "B",
                        "contract_expires_on": "2027-07-31",
                        "registration_method": "延续合同",
                        "display_status": "注册完成",
                        "display_coverage_status": "完整",
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "person_uid": "PERS-SYN-0003",
                        "player": "王睿泽",
                        "season": "2025-2026",
                        "organization_id": "ORG-CBA-QINGDAO",
                        "club_official": "青岛国信制药",
                        "contract_category": "C",
                        "contract_expires_on": "2027-07-31",
                        "registration_method": "延续合同",
                        "display_status": "注册完成",
                        "display_coverage_status": "完整",
                    },
                    ensure_ascii=False,
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    standings_lines = [
        {
            "schema": "cba-kb.club-season-standing.v1",
            "record_id": "ORG-CBA-GUANGDONG:2004-2005",
            "organization_id": "ORG-CBA-GUANGDONG",
            "canonical_club_name": "广东宏远华南虎",
            "season_team_name": "广东宏远宝玛仕",
            "season": "2004-2005",
            "reg_games": 38,
            "reg_wins": 30,
            "reg_losses": 8,
            "reg_win_rate": "78.9%",
            "reg_rank": 1,
            "playoff_finish_code": "CHAMPION",
            "playoff_finish": "总冠军",
            "finals_series_record": "3-2",
            "finals_opponent_org_id": "ORG-CBA-JIANGSU",
        },
        {
            "schema": "cba-kb.club-season-standing.v1",
            "record_id": "ORG-CBA-JIANGSU:2004-2005",
            "organization_id": "ORG-CBA-JIANGSU",
            "canonical_club_name": "江苏肯帝亚龙",
            "season_team_name": "江苏南钢龙",
            "season": "2004-2005",
            "reg_games": 38,
            "reg_wins": 35,
            "reg_losses": 3,
            "reg_win_rate": "92.1%",
            "reg_rank": 1,
            "playoff_finish_code": "RUNNER_UP",
            "playoff_finish": "亚军",
            "finals_series_record": "3-2",
            "finals_opponent_org_id": "ORG-CBA-GUANGDONG",
        },
        {
            "schema": "cba-kb.club-season-standing.v1",
            "record_id": "ORG-CBA-QINGDAO:2024-2025",
            "organization_id": "ORG-CBA-QINGDAO",
            "canonical_club_name": "青岛国信海天雄鹰",
            "season_team_name": "青岛国信制药",
            "season": "2024-2025",
            "reg_games": 46,
            "reg_wins": 31,
            "reg_losses": 15,
            "reg_win_rate": "67.4%",
            "reg_rank": 8,
            "playoff_finish_code": "QUARTERFINALS",
            "playoff_finish": "八强",
        },
    ]
    standings_bytes = ("\n".join(json.dumps(r, ensure_ascii=False) for r in standings_lines) + "\n").encode("utf-8")

    honors_obj = {
        "schema": "cba-kb.club-honors.v1",
        "generated_at": "2026-12-03T07:00:00Z",
        "completed_seasons_range": "1995-1996 ~ 2024-2025",
        "summary": {
            "total_championships_awarded": 11,
            "champion_clubs_count": 1,
            "official_award_records_count": 1,
            "sourced_retired_jerseys_count": 0,
        },
        "clubs": {
            "ORG-CBA-GUANGDONG": {
                "organization_id": "ORG-CBA-GUANGDONG",
                "canonical_club_name": "广东宏远华南虎",
                "championship_count": 11,
                "championship_seasons": ["2004-2005"],
                "championships": [
                    {
                        "season": "2004-2005",
                        "season_team_name": "广东宏远宝玛仕",
                        "runner_up_org_id": "ORG-CBA-JIANGSU",
                        "runner_up_team_name": "江苏南钢龙",
                        "finals_series_record": "3-2",
                        "finals_mvp": "朱芳雨",
                    }
                ],
                "runner_up_count": 5,
                "major_individual_awards": [
                    {
                        "season": "2020-2021",
                        "award_key": "fmvp",
                        "award_name": "总决赛MVP",
                        "player_name": "胡明轩",
                        "team_name": "广东东莞大益",
                    }
                ],
                "retired_jerseys": [],
            },
            "ORG-CBA-QINGDAO": {
                "organization_id": "ORG-CBA-QINGDAO",
                "canonical_club_name": "青岛国信海天雄鹰",
                "championship_count": 0,
                "championship_seasons": [],
                "championships": [],
                "runner_up_count": 0,
                "major_individual_awards": [],
                "retired_jerseys": [],
            },
        },
    }
    honors_bytes = json.dumps(honors_obj, ensure_ascii=False).encode("utf-8")

    if pack_in_shared_core:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for arcname, payload in [
                ("data/club_season_standings.jsonl", standings_bytes),
                *(
                    [("data/club_honors.json", honors_bytes)]
                    if include_honors
                    else []
                ),
            ]:
                ti = tarfile.TarInfo(name=arcname)
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
        (inst / "shared_core.tar.gz").write_bytes(buf.getvalue())
    else:
        (inst / "club_season_standings.jsonl").write_bytes(standings_bytes)
        if include_honors:
            (inst / "club_honors.json").write_bytes(honors_bytes)


def test_ac263_1_s1_standings_win_rate_and_runner_up_series_flip(tmp_path: Path) -> None:
    """AC-263-1-S1: Render season_team_name, reg_win_rate, CHAMPION & flipped RUNNER_UP series with club links."""
    inst = tmp_path / "inst_s1"
    out = tmp_path / "out_s1"
    _write_synthetic_v081_snapshot(inst, include_honors=True, pack_in_shared_core=True)

    refresh_instance_shards(inst, out, reject_synthetic_stubs=True)
    gd_html = (out / "public_site" / "clubs" / "org-cba-guangdong" / "index.html").read_text(encoding="utf-8")
    js_html = (out / "public_site" / "clubs" / "org-cba-jiangsu" / "index.html").read_text(encoding="utf-8")

    # Standings table includes season_team_name & win-rate
    assert "广东宏远宝玛仕" in gd_html
    assert "78.9%" in gd_html
    assert "总冠军（3–2 胜" in gd_html

    # Runner-up flips 3-2 -> 2–3 负广东... and opponent club is hyperlinked
    assert "江苏南钢龙" in js_html
    assert "92.1%" in js_html
    assert "亚军（2–3 负" in js_html
    assert "org-cba-guangdong/index.html" in js_html


def test_ac263_1_h1_club_honors_section_and_championship_signal(tmp_path: Path) -> None:
    """AC-263-1-H1: Render club_honors section & championship signal; hide empty sub-tables for 0-honor clubs."""
    inst = tmp_path / "inst_h1"
    out = tmp_path / "out_h1"
    _write_synthetic_v081_snapshot(inst, include_honors=True, pack_in_shared_core=False)

    refresh_instance_shards(inst, out, reject_synthetic_stubs=True)
    gd_html = (out / "public_site" / "clubs" / "org-cba-guangdong" / "index.html").read_text(encoding="utf-8")
    qd_html = (out / "public_site" / "clubs" / "org-cba-qingdao" / "index.html").read_text(encoding="utf-8")

    assert "11 次 CBA 总冠军" in gd_html
    assert "队史荣誉与官方奖项" in gd_html
    assert "朱芳雨" in gd_html
    assert "总决赛MVP" in gd_html
    assert "胡明轩" in gd_html
    # Empty retired_jerseys sub-table must render honest UNCOLLECTED notice (v2.7.0 E3)
    assert "暂未收录官方出处" in gd_html and "无退役球衣" not in gd_html

    # 0-title & 0-award club hides honors section entirely (Unknown != 0)
    assert "队史荣誉与官方奖项" not in qd_html
    assert "次 CBA 总冠军" not in qd_html


def test_ac263_1_m1_mcp_club_roster_standings_honors_and_tenure_dedup(tmp_path: Path) -> None:
    """AC-263-1-M1: MCP shards expose standings & club_honors, and deduplicate summary.role_tenures."""
    inst = tmp_path / "inst_m1"
    out = tmp_path / "out_m1"
    _write_synthetic_v081_snapshot(inst, include_honors=True, pack_in_shared_core=False)

    refresh_instance_shards(inst, out, reject_synthetic_stubs=True)
    ds = KnowledgeDataset.from_sharded_dir(out / "shards")
    assert ds.audited_shards is True

    auth = AuthContext(effective_tier="owner", client_kind="local", principal_masked="owner", authenticated=True)
    roster = ds.tool_get_club_roster({"club": "广东"}, auth)
    assert isinstance(roster.get("standings"), list) and len(roster["standings"]) == 1
    assert roster["standings"][0]["season"] == "2004-2005"
    assert isinstance(roster.get("club_honors"), dict)
    assert roster["club_honors"]["championship_count"] == 11

    dossier = ds.tool_get_person_dossier({"person_uid": "PERS-SYN-0001"}, auth)
    tenures = dossier["summary"]["role_tenures"]
    keys = [
        (t.get("organization_id"), t.get("season_start"), t.get("season_end"), t.get("role"))
        for t in tenures
    ]
    assert len(keys) == len(set(keys)), f"Duplicate role_tenures found: {tenures}"


def test_ac263_1_g1_backward_compat_no_honors_and_invariants_green(tmp_path: Path) -> None:
    """AC-263-1-G1: Works smoothly without club_honors.json and passes INV-01..12 with 0 broken links."""
    inst = tmp_path / "inst_g1"
    out = tmp_path / "out_g1"
    _write_synthetic_v081_snapshot(inst, include_honors=False, pack_in_shared_core=False)

    refresh_instance_shards(inst, out, reject_synthetic_stubs=True)
    rep = run_semantic_invariants(out, fail_closed=True)
    assert rep["passed"] is True
    assert rep["total_violations"] == 0
    assert rep["counter_metrics"]["broken_links_total"] == 0
    assert rep["counter_metrics"]["enabled_invariants"] >= 12
