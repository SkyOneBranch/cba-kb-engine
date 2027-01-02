"""MCP tool definitions & shared constants (REQ-269 M2)."""
from __future__ import annotations

import copy
import re
from typing import Any, Dict, List, Tuple

from ..official_events import FILTERS

DEFAULT_MAX_COMPRESSED_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_EXTRACTED_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_MEMBERS = 5000
DEFAULT_PUBLIC_GAME_LOGS_CAP = 5

_FORBIDDEN_BUNDLE_KEYWORDS = ("mcp_acl", "secret", "token")
_INTERNAL_FILE_EXT_RE = re.compile(r"\.(csv|jsonl)\b", re.IGNORECASE)
_INTERNAL_MARKER_SUBSTRINGS = (
    "NEEDS_SOURCE",
    "INTERNAL_CLUE",
    "INTERNAL_ONLY_NOTE",
)
_SEASON_RE = re.compile(r"20\d{2}-20\d{2}")
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?;\n]+")

_YOUTH_STAGE_LABELS_ZH: Dict[str, str] = {
    "TRAINING_CAMP_CALLUP": "入选集训",
    "WARMUP_APPEARANCE": "热身赛出场",
    "FINAL_TOURNAMENT_ROSTER": "正赛最终名单",
    "OFFICIAL_TOURNAMENT_STATS": "正赛技术统计",
}

_ALL_DOSSIER_SECTIONS: Tuple[str, ...] = (
    "summary",
    "bio",
    "career_stats",
    "recent_games",
    "youth_national",
    "overseas",
    "stories",
    "social",
    "references",
    "official_events",
)

TIERED_TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "kb_status",
        "description": (
            "查询当前 CBA 知识库快照版本、观测地平线（observed_until）、实体与故事统计数量、"
            "以及当前调用者的有效权限等级与能力范围（只读）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "resolve_entity",
        "description": (
            "按中文全名、英文名、姓氏、别名或俱乐部简称解析唯一人物或俱乐部实体 ID。"
            "遇到重名或共用姓氏（如“史密斯”）时返回 AMBIGUOUS 与候选列表，绝不擅自猜测。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "待解析的人物姓名、别名、person_uid 或俱乐部名称/简称。",
                },
                "entity_kind": {
                    "type": "string",
                    "enum": ["any", "person", "organization"],
                    "default": "any",
                    "description": "限定实体类型：any（默认）、person 或 organization。",
                },
                "club_hint": {
                    "type": "string",
                    "description": "可选俱乐部提示，用于在重名候选间辅助消歧。",
                },
                "club": {
                    "type": "string",
                    "description": "可选俱乐部名称/简称/ORG-ID，用于严格消歧（绝不静默丢弃）。",
                },
                "team": {
                    "type": "string",
                    "description": "可选球队名称/简称，用于严格消歧（与 club 等价）。",
                },
                "organization_id": {
                    "type": "string",
                    "description": "可选标准俱乐部 ID（如 ORG-CBA-QINGDAO），用于严格消歧。",
                },
                "season": {
                    "type": "string",
                    "description": "可选赛季（如 2026-2027），用于按赛季注册/履历严格消歧。",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_person_dossier",
        "description": (
            "按 person_uid 或姓名获取人物结构化档案，并支持按需切片返回指定板块"
            "（summary、bio、career_stats、recent_games、youth_national、overseas、stories、social、references）。"
            "严格执行三级可见性物理隔离。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "person_uid": {
                    "type": "string",
                    "description": "人物唯一标识符（推荐优先使用 resolve_entity 返回的 entity_id）。",
                },
                "name": {
                    "type": "string",
                    "description": "人物姓名或别名（当未提供 person_uid 时用于解析）。",
                },
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 30,
                    "description": "可选：批量查询人物姓名列表（单次最多 30 人），返回紧凑 summary 与三元地理属性。",
                },
                "club_hint": {
                    "type": "string",
                    "description": "可选俱乐部提示，配合 name 消歧。",
                },
                "season": {
                    "type": "string",
                    "description": "可选目标赛季（如 2025-2026），用于显式限定 shot_zone_profile 所属赛季；该赛季无记录时绝不跨季回退。",
                },
                "sections": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": list(_ALL_DOSSIER_SECTIONS),
                    },
                    "description": "需要返回的档案板块列表；省略则返回全部板块。",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_club_roster",
        "description": (
            "查询指定 CBA 俱乐部与赛季的五向人员变动台账（留队、新签外援/内援、离队、租借、青训上调）、"
            "现役内外援名单、合同分布以及教练组三面视图（官方注册/俱乐部官宣/临场执教）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "club": {
                    "type": "string",
                    "description": "俱乐部名称、简称或 organization_id（多俱乐部数据集下必填）。",
                },
                "season": {
                    "type": "string",
                    "description": "目标赛季，例如 2025-2026 或 2026-2027。",
                },
                "include_player_origins": {
                    "type": "boolean",
                    "default": False,
                    "description": "可选：为每位在册球员内联三元地理属性（native_place / birth_place / supplying_unit）。",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "query_stats_and_games",
        "description": (
            "在 Python 引擎内执行确定性的赛季统计聚合（season_stats）或单场技术统计多维筛选（game_logs），"
            "诚实标注生涯覆盖模式（FULL_CBA_CAREER / PARTIAL_SEASONS_OBSERVED）。"
            "public 档位仅返回近期公开摘要，club_scout/owner 档位解锁全量多维条件筛选。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["season_stats", "game_logs", "matches", "standings", "daily_slate", "team_leaders", "registration_summary", "situational_splits", "streaks", "milestone_watchlist", "scouting_watchlist_digest", "player_trajectory", "get_player_trajectory", "tactical_game_attribution", "team_tactical_profile"],
                    "description": "查询模式：season_stats（赛季统计）、game_logs（单场日志）、matches（场次赛果与赛程）、standings（俱乐部积分榜）、daily_slate（指定比赛日全量盘面）、team_leaders（球队在册球员多指标榜单）、tactical_game_attribution（单场高阶战术归因与分差波动）或 team_tactical_profile（球队赛季/近N场战术画像）。",
                },
                "competition_scope": {
                    "type": "string",
                    "description": "可选赛事范围：CBA（默认）、WCBA、NBL、SDZQ（全国三大球运动会）、YOUTH_U_SERIES（全国青少年U系列）、3X3（超三联赛）或 ALL。",
                },
                "subsystem": {
                    "type": "string",
                    "description": "可选非 CBA 子系统别名（与 competition_scope 等价，如 three_big_ball / youth_u_series / three_on_three）。",
                },
                "person_uid": {
                    "type": "string",
                    "description": "按人物 person_uid 筛选。",
                },
                "name": {
                    "type": "string",
                    "description": "按球员姓名筛选。",
                },
                "season": {
                    "type": "string",
                    "description": "按赛季筛选，例如 2025-2026。",
                },
                "match_type": {
                    "type": "string",
                    "description": "按赛事阶段筛选，例如 常规赛 / 季后赛。",
                },
                "club": {
                    "type": "string",
                    "description": "按所属俱乐部筛选。",
                },
                "status": {
                    "type": "string",
                    "description": "按比赛状态筛选（matches 模式），例如 FINAL / SCHEDULED / POSTPONED。",
                },
                "scope": {
                    "type": "string",
                    "enum": ["all", "upcoming", "completed"],
                    "description": "按赛程范围筛选（matches 模式）：all（全部）、upcoming（未赛，按日期升序）或 completed（已赛，按日期降序）。",
                },
                "active_roster_only": {
                    "type": "boolean",
                    "description": "team_leaders 模式下是否严格仅含本季在册球员（默认 true，自动剔除历史离队旧将）。",
                },
                "min_games": {
                    "type": "integer",
                    "description": "team_leaders 模式下最低出场门槛（未指定时自动按球队已完赛场次动态取值：>=5场取3，否则取1）。",
                },
                "applicable_domain": {
                    "type": "string",
                    "description": "按适用域筛选政策（例如 CBA / MULTI_SPORT）。",
                },
                "active_on_date": {
                    "type": "string",
                    "description": "按生效日期 YYYY-MM-DD 筛选政策。",
                },
                "game_date": {
                    "type": "string",
                    "description": "按比赛日期筛选（YYYY-MM-DD，与 active_on_date 等价）。",
                },
                "opponent": {
                    "type": "string",
                    "description": "按对手俱乐部筛选（game_logs 模式）。",
                },
                "date_from": {
                    "type": "string",
                    "description": "起始比赛日期 YYYY-MM-DD（game_logs 模式）。",
                },
                "date_to": {
                    "type": "string",
                    "description": "截止比赛日期 YYYY-MM-DD（game_logs 模式）。",
                },
                "min_points": {
                    "type": "number",
                    "description": "单场最低得分阈值（game_logs 模式）。",
                },
                "min_rebounds": {
                    "type": "number",
                    "description": "单场最低篮板阈值（game_logs 模式）。",
                },
                "min_assists": {
                    "type": "number",
                    "description": "单场最低助攻阈值（game_logs 模式）。",
                },
                "sort_by": {
                    "type": "string",
                    "enum": ["game_date", "season", "minutes", "points", "rebounds", "assists", "steals", "blocks", "tpm", "ts_pct", "efg_pct"],
                    "description": "排序字段。",
                },
                "as_of_game": {
                    "type": "string",
                    "description": "按指定比赛 game_id 截断因果视野（team_leaders / daily_slate 模式，未知场次将拒绝）。",
                },
                "seasons": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选多赛季列表（registration_summary 模式）。",
                },
                "registration_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选注册类型筛选列表（registration_summary 模式，如 选秀 / 自行培养）。",
                },
                "registration_type": {
                    "type": "string",
                    "description": "可选单个注册类型筛选（registration_summary 模式）。",
                },
                "opponent_org_id": {
                    "type": "string",
                    "description": "按对手俱乐部 organization_id 筛选（situational_splits 模式）。",
                },
                "game_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选指定 game_id 列表（situational_splits 模式）。",
                },
                "game_id": {
                    "type": "string",
                    "description": "可选目标比赛 game_id（tactical_game_attribution 模式）。",
                },
                "window_games": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "可选近 N 场窗口大小（team_tactical_profile 模式，默认 5）。",
                },
                "person_uids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选关注球员 person_uid 列表（scouting_watchlist_digest 模式）。",
                },
                "age_group": {
                    "type": "string",
                    "description": "可选年龄段筛选（FIBA / 青少年赛事，如 U16 / U17 / U18 / U19 / SENIOR）。",
                },
                "format": {
                    "type": "string",
                    "description": "可选赛制筛选（如 5V5 / 3X3）。",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "最大返回条数（team_leaders 默认 10）。",
                },
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
    },
    {
        "name": "verify_statement",
        "description": (
            "对输入陈述按句拆分并与权威注册名单、赛季统计、教练三面视图、公开故事、国字号经历与核验社媒动态逐句核验，"
            "输出核验结论（VERIFIED_MATCH / MULTI_SOURCE_DISCREPANCY / CONTRADICTS_CANONICAL_DATA / "
            "SELF_CLAIM_MATCH / UNVERIFIED_NO_BASIS）及溯源链接。仅 club_media 及以上档位返回受控原文引文锚点。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "statement": {
                    "type": "string",
                    "description": "待核验的中文或双语事实陈述文本。",
                },
                "person_hint": {
                    "type": "string",
                    "description": "可选人物提示（姓名或 person_uid）。",
                },
                "club_hint": {
                    "type": "string",
                    "description": "可选俱乐部提示。",
                },
                "season": {
                    "type": "string",
                    "description": "可选赛季提示，例如 2025-2026。",
                },
            },
            "required": ["statement"],
            "additionalProperties": False,
        },
    },
]


_HISTORICAL_TOOLS = frozenset({
    "get_person_dossier", "get_club_roster", "query_stats_and_games", "verify_statement",
})
for definition in TIERED_TOOL_DEFINITIONS:
    if definition["name"] in _HISTORICAL_TOOLS:
        definition["inputSchema"]["properties"]["as_of"] = {"type": "string"}
TIERED_TOOL_DEFINITIONS.extend([
    {
        "name": "query_official_events",
        "description": "查询带出处、修订记录和公开权利校验的官方事件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                **{field: {"type": "string"} for field in (*FILTERS, "as_of", "cursor")},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "search_evidence",
        "description": (
            "基于中文篮球专名增强与 ClubRegistry 同义词扩展的全文检索（SQLite FTS5/BM25），"
            "在候选评分前即严格按权限过滤，返回 source_id、snippet、epistemic_status、paragraph_index 与分页游标。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索关键词（支持球队别名、历史冠名、球员与事件词）。"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                "cursor": {"type": "string", "description": "分页游标（由上一页 next_cursor 返回）。"},
                "applicable_domain": {"type": "string", "description": "适用领域过滤，例如 CBA_5V5 或 MULTI_SPORT。"},
                "active_on_date": {"type": "string", "description": "生效日期过滤（YYYY-MM-DD），匹配 [effective_from, effective_to]。"},
                "authority_tier": {"type": "string", "description": "权威度分档过滤，例如 OFFICIAL_CBA。"},
                "club": {"type": "string", "description": "俱乐部名称、简称或 organization_id 过滤。"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_evidence",
        "description": (
            "按 source_id 与 paragraph_index（或 page_number）及 context_window 展开阅读原文相邻完整段落、"
            "epistemic_status 与原始出处 URL；严格校验权限。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string", "description": "证据文档唯一标识符（由 search_evidence 返回）。"},
                "evidence_id": {"type": "string", "description": "可选别名（与 source_id 等价，支持 official_events:<event_id> 直连阅读）。"},
                "paragraph_index": {"type": "integer", "minimum": 0, "description": "目标自然段下标（从 0 开始）。"},
                "source_page": {"type": "integer", "minimum": 1, "description": "目标物理页码（与原文 PDF 一致）。"},
                "page_number": {"type": "integer", "minimum": 1, "description": "目标物理页码兼容字段（与 source_page 一致）。"},
                "context_window": {"type": "integer", "minimum": 0, "maximum": 5, "default": 1, "description": "前后展开段落数（0~5，默认 1）。"},
                "as_of": {"type": "string", "description": "可选历史截止时间点（ISO-8601），用于按时点读取官方事件修订版本。"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_changes",
        "description": (
            "对比跨代次增量变化并基于四时间模型严格拆分为 newly_occurred_changes（近期新发事件）"
            "与 historical_backfills_and_corrections（历史补档与勘误）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_generation_id": {"type": "string", "description": "基线代次 generation_id。"},
                "domain": {"type": "string", "description": "可选领域过滤（stories/official_events/domestic_registrations/foreign_registrations/season_stats）。"},
                "club": {"type": "string", "description": "可选俱乐部过滤（名称、简称或 organization_id）。"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "cursor": {"type": "string", "description": "分页游标。"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_game_dossier",
        "description": (
            "按 game_id 返回单场赛事的完整只读档案袋：赛果头部、可选四节小分、团队统计、"
            "主客各 Top 3 核心球员、全员不截断出场名单、积分榜背景、6 类确定性看点候选池"
            "angle_candidates[]、确定性挂载的合规内容信封 linked_content 及权威查表字典。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "game_id": {"type": "string", "description": "目标比赛唯一标识 game_id。"},
                "recipient_tier": {
                    "type": "string",
                    "description": "受众可见性级别：public（默认）、internal_ops 或 privileged_research。",
                    "default": "public",
                },
            },
            "required": ["game_id"],
            "additionalProperties": False,
        },
    },
])
TIERED_TOOL_DEFINITIONS.extend([
    {
        "name": "get_player_form",
        "description": (
            "确定性计算球员高阶统计（ts_pct、efg_pct、approx_usg_pct、per_36）、近5/10场滚动均值与差值、"
            "主客场/背靠背/强弱对手拆分及状态拐点标签 form_inflection_flags（严格遵循 as_of 因果视界与 Unknown != 0）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "person_uid": {"type": "string", "description": "球员唯一标识符 person_uid。"},
                "name": {"type": "string", "description": "球员姓名或别名（未提供 person_uid 时使用）。"},
                "club": {"type": "string", "description": "可选俱乐部名称、简称或 organization_id（未提供 person_uid/name 时返回该队在册球员批量状态）。"},
                "organization_id": {"type": "string", "description": "可选俱乐部 organization_id 别名。"},
                "club_hint": {"type": "string", "description": "可选俱乐部消歧提示（用于同音或队内编辑距离=1纠错）。"},
                "season": {"type": "string", "description": "可选赛季，如 2026-2027。"},
                "as_of": {"type": "string", "description": "可选因果截止日期 YYYY-MM-DD。"},
                "as_of_game": {"type": "string", "description": "可选因果截止场次 game_id（仅纳入该场及之前的完赛记录）。"},
                "window_games": {"type": "integer", "minimum": 1, "maximum": 30, "default": 5},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_team_profile",
        "description": (
            "确定性计算球队高阶轮廓：pace_est、off_rtg_est/def_rtg_est/net_rtg_est、四因素（efg_pct、tov_pct、"
            "orb_pct_est、ftr）及近5/10场净效率走势（严格遵循 as_of 因果视界与 Unknown != 0）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "club": {"type": "string", "description": "俱乐部名称、简称或 organization_id。"},
                "organization_id": {"type": "string", "description": "可选 organization_id 别名。"},
                "season": {"type": "string", "description": "可选赛季，如 2026-2027。"},
                "as_of": {"type": "string", "description": "可选因果截止日期 YYYY-MM-DD。"},
                "as_of_game": {"type": "string", "description": "可选因果截止场次 game_id（仅纳入该场及之前的完赛记录）。"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_research_pack",
        "description": (
            "按调用方 effective_tier 前置物理裁剪，单次返回 Wire Schema v3.1 规定的 6 大顶层研究块："
            "entity_profile、advanced_form、event_timeline、matchup_context、orthogonal_evidence、claims_whitelist。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject": {"type": "string", "description": "目标人物 person_uid/姓名或俱乐部 organization_id/名称。"},
                "season": {"type": "string", "description": "可选赛季。"},
                "window_games": {"type": "integer", "minimum": 1, "maximum": 30, "default": 5},
                "opponent": {"type": "string", "description": "可选对位俱乐部（用于构建 matchup_context）。"},
                "as_of": {"type": "string", "description": "可选因果截止日期 YYYY-MM-DD。"},
                "as_of_game": {"type": "string", "description": "可选因果截止场次 game_id。"},
                "club_hint": {"type": "string", "description": "可选俱乐部消歧提示（用于同音或队内编辑距离=1纠错）。"},
                "club": {"type": "string", "description": "可选俱乐部消歧提示别名。"},
            },
            "required": ["subject"],
            "additionalProperties": False,
        },
    },
    {
        "name": "resolve_assertions",
        "description": (
            "对定量断言列表读取 baseline_generation_id / baseline_date 之后的 FINAL 官方赛果进行确定性判卷，"
            "返回 CONFIRMED / REFUTED / PENDING_GAMES / INCONCLUSIVE 与核验场次列表。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "assertions": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "待判卷的定量断言对象数组。",
                },
            },
            "required": ["assertions"],
            "additionalProperties": False,
        },
    },
])
for definition in TIERED_TOOL_DEFINITIONS:
    definition["inputSchema"].setdefault("properties", {})["expected_generation_id"] = {
        "type": "string",
        "description": "可选：多跳会话代次锁定，传入预期 generation_id；若发生撤权更新则立即报错。",
    }


_TOOL_RESPONSE_SKELETONS: Dict[str, Dict[str, Any]] = {
    "kb_status": {
        "engine_version": "string", "collector_version": "string|null", "mcp_tools_count": 15,
        "observed_until": "YYYY-MM-DD", "generation_id": "string", "effective_tier": "string",
        "entity_counts": {"persons": "int", "organizations": "int"}, "domain_freshness": "object",
    },
    "resolve_entity": {
        "status": "RESOLVED|AMBIGUOUS|NOT_FOUND", "entity_kind": "person|organization",
        "entity_id": "string|null", "canonical_name": "string|null", "candidates": "array",
    },
    "get_person_dossier": {
        "status": "FOUND|AMBIGUOUS|NOT_FOUND", "person_uid": "string|null", "summary": "object",
        "bio": "object", "career_stats": "object", "recent_games": "array", "effective_tier": "string",
    },
    "get_club_roster": {
        "status": "FOUND|NOT_FOUND", "organization_id": "string", "season": "string",
        "roster_movements": "object", "active_roster": "array", "coaching_staff": "object",
    },
    "query_stats_and_games": {
        "status": "FOUND|NOT_FOUND|UNAVAILABLE", "mode": "string", "count": "int",
        "records": "array", "tactical_attribution": "object|optional",
        "score_flow_analysis": "object|optional", "effective_tier": "string",
    },
    "verify_statement": {
        "overall_verdict": "string", "sentence_verdicts": "array", "evidence_refs": "array", "effective_tier": "string",
    },
    "query_official_events": {
        "status": "FOUND|NOT_FOUND", "count": "int", "events": "array", "next_cursor": "string|null",
    },
    "search_evidence": {
        "query": "string", "count": "int", "matches": "array", "next_cursor": "string|null",
    },
    "read_evidence": {
        "status": "FOUND|NOT_FOUND", "source_id": "string", "paragraphs": "array", "epistemic_status": "string",
    },
    "list_changes": {
        "since_generation_id": "string", "newly_occurred_changes": "array",
        "historical_backfills_and_corrections": "array", "next_cursor": "string|null",
    },
    "get_game_dossier": {
        "tool": "get_game_dossier", "found": "bool", "game_id": "string", "match_header": "object|null",
        "team_names": "object", "quarter_scores": "object|null", "team_totals": "object|null",
        "boxscore": "object", "standings_context": "object", "tactical_attribution": "object",
        "score_flow_analysis": "object", "atomic_fact_units": "array", "linked_content": "array",
    },
    "get_player_form": {
        "status": "FOUND|NOT_FOUND", "person_uid": "string|null", "window_games": "int",
        "rolling_metrics": "object", "form_inflection_flags": "array", "effective_tier": "string",
    },
    "get_team_profile": {
        "status": "FOUND|NOT_FOUND", "organization_id": "string", "season": "string",
        "team_names": "object", "four_factors": "object", "net_rtg_est": "float|null",
    },
    "get_research_pack": {
        "entity_profile": "object", "advanced_form": "object", "event_timeline": "array",
        "matchup_context": "object", "orthogonal_evidence": "array", "claims_whitelist": "array",
    },
    "resolve_assertions": {
        "status": "RESOLVED", "results": "array", "summary": "object", "effective_tier": "string",
    },
}


def export_mcp_tool_contract_bundle() -> Dict[str, Any]:
    """Export machine-readable contract bundle for all 15 MCP tools (inputSchema + response skeletons)."""
    from .. import __version__ as _engine_ver

    tools_list: List[Dict[str, Any]] = []
    tools_by_name: Dict[str, Dict[str, Any]] = {}
    for tdef in TIERED_TOOL_DEFINITIONS:
        name = str(tdef["name"])
        entry: Dict[str, Any] = {
            "name": name,
            "description": str(tdef.get("description") or ""),
            "inputSchema": copy.deepcopy(tdef["inputSchema"]),
            "response_skeleton": copy.deepcopy(_TOOL_RESPONSE_SKELETONS.get(name, {"status": "string"})),
        }
        tools_list.append(entry)
        tools_by_name[name] = entry
    return {
        "contract_bundle_version": "1.0.0",
        "engine_version": str(_engine_ver),
        "wire_contract_version": "3.6.0",
        "mcp_tools_count": len(tools_list),
        "tool_names": [t["name"] for t in tools_list],
        "tools": tools_list,
        "tools_by_name": tools_by_name,
    }
