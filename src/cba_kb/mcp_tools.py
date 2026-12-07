"""Safe dataset loader, 6 atomic read-only MCP tools, and 3-tier output isolation (REQ-250).

100% Python stdlib.
- Loads KB snapshot from ``--data-dir`` or ``--bundle-tarball`` (pure in-memory tarfile
  extraction with path traversal, symlink/hardlink, bomb/size, and ACL/secret rejection).
- Exposes 6 atomic read-only tools with high-precision Chinese descriptions and strict
  ``additionalProperties: false`` JSON Schemas:
  1. ``kb_status``
  2. ``resolve_entity``
  3. ``get_person_dossier``
  4. ``get_club_roster``
  5. ``query_stats_and_games``
  6. ``verify_statement``
- Physically strips internal notes, ``NEEDS_SOURCE``, ``INTERNAL_CLUE``, ``quote_span``/
  ``quote_anchors``, and ``.csv``/``.jsonl`` internal filenames for ``public`` tier;
  unlocks controlled ``quote_span`` for ``club_media``; unlocks ``internal_full`` and
  multi-filter ``game_logs`` for ``club_scout`` / ``owner``.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import os
import re
import stat
import tarfile
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .canonical_projection import display_discrepancy_zh, display_role_zh
from .club_registry import ClubRegistry
from .demand_ledger import DEMAND_LEDGER_SCHEMA, load_demand_ledger, normalize_demand_receipts, record_supply_stage
from .kc_visibility import project_bio_without_evidence_digests, project_public_bio
from .identity_links import EVIDENCE_RECEIPT, HEX_DIGEST, IdentityLinks, SYSTEMS, evidence_verified, jsonl_rows
from .known_time import HistoricalCutoff, known_instant, parse_as_of
from .official_events import FILTERS, OfficialEvents
from .mcp_auth import (
    AuthContext,
    tier_allows_internal,
    tier_allows_quote_spans,
    tier_visibility,
)

DEFAULT_MAX_COMPRESSED_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_EXTRACTED_BYTES = 128 * 1024 * 1024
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
                "club_hint": {
                    "type": "string",
                    "description": "可选俱乐部提示，配合 name 消歧。",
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
                    "enum": ["season_stats", "game_logs", "matches", "standings"],
                    "description": "查询模式：season_stats（赛季统计）、game_logs（单场日志）、matches（场次赛果与赛程）或 standings（俱乐部积分榜）。",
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
                "applicable_domain": {
                    "type": "string",
                    "description": "按适用域筛选政策（例如 CBA / MULTI_SPORT）。",
                },
                "active_on_date": {
                    "type": "string",
                    "description": "按生效日期 YYYY-MM-DD 筛选政策。",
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
                    "enum": ["game_date", "points", "rebounds", "assists", "season"],
                    "description": "排序字段。",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "最大返回条数。",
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
                "paragraph_index": {"type": "integer", "minimum": 0, "description": "目标自然段下标（从 0 开始）。"},
                "page_number": {"type": "integer", "minimum": 1, "description": "目标页码/段落序号（从 1 开始）。"},
                "context_window": {"type": "integer", "minimum": 0, "maximum": 5, "default": 1, "description": "前后展开段落数（0~5，默认 1）。"},
            },
            "required": ["source_id"],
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
for definition in TIERED_TOOL_DEFINITIONS:
    definition["inputSchema"].setdefault("properties", {})["expected_generation_id"] = {
        "type": "string",
        "description": "可选：多跳会话代次锁定，传入预期 generation_id；若发生撤权更新则立即报错。",
    }


def _is_forbidden_bundle_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    parts = [p.lower() for p in PurePosixPath(norm).parts if p and p != "."]
    for part in parts:
        for kw in _FORBIDDEN_BUNDLE_KEYWORDS:
            if kw in part:
                return True
    return False


def _validate_tar_member_name(name: str) -> str:
    if not name or "\x00" in name:
        raise ValueError(f"INVALID_TAR_MEMBER_NAME: {name!r}")
    norm = name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"ABSOLUTE_PATH_IN_TARBALL: {name!r}")
    parts = PurePosixPath(norm).parts
    if any(p == ".." for p in parts):
        raise ValueError(f"PATH_TRAVERSAL_IN_TARBALL: {name!r}")
    clean = "/".join(p for p in parts if p not in ("", "."))
    if not clean:
        raise ValueError(f"EMPTY_TAR_MEMBER_NAME: {name!r}")
    if _is_forbidden_bundle_path(clean):
        raise ValueError(f"FORBIDDEN_BUNDLE_MEMBER: {clean!r}")
    return clean


def _parse_json_bytes(data: bytes) -> Any:
    return json.loads(data.decode("utf-8"))


def _parse_json_or_jsonl_bytes(data: bytes) -> List[Dict[str, Any]]:
    text = data.decode("utf-8").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
        if isinstance(parsed, dict):
            for key in ("records", "items", "rows", "entries", "stories", "persons", "organizations"):
                if isinstance(parsed.get(key), list):
                    return [item for item in parsed[key] if isinstance(item, dict)]
            return [parsed]
        return []
    except json.JSONDecodeError:
        out: List[Dict[str, Any]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        return out


def _parse_csv_bytes(data: bytes) -> List[Dict[str, Any]]:
    text = data.decode("utf-8-sig")
    return [dict(row) for row in csv.DictReader(io.StringIO(text))]


def _normalize_text(val: Any) -> str:
    return str(val or "").strip().casefold()


def record_visible_to_tier(row: Mapping[str, Any], tier: str) -> bool:
    """Apply declared rights while preserving older rows without a rights envelope."""
    visibility = row.get("visibility")
    if visibility not in (None, "public_safe", "club_media", "internal_full"):
        return False
    if tier_allows_internal(tier):
        return True
    if visibility == "internal_full" or (visibility == "club_media" and tier == "public"):
        return False
    if "rights" in row:
        rights = row["rights"]
        return isinstance(rights, Mapping) and rights.get("public_export_allowed") is True
    return True


def stat_visible_to_tier(row: Mapping[str, Any], tier: str) -> bool:
    """Objective game/season stats are publicly projectable unless restricted or revoked."""
    visibility = row.get("visibility")
    if visibility not in (None, "public_safe", "club_media", "internal_full"):
        return False
    if tier_allows_internal(tier):
        return True
    if visibility == "internal_full" or (visibility == "club_media" and tier == "public"):
        return False
    if row.get("public_rights_revoked") is True:
        return False
    if "rights" in row:
        rights = row["rights"]
        if not isinstance(rights, Mapping):
            return False
        raw_cls = rights.get("classification")
        if raw_cls is not None and not isinstance(raw_cls, str):
            return False
        classification = str(raw_cls or "").strip().upper()
        if classification in ("RESTRICTED", "REVOKED", "PRIVATE"):
            return False
        if rights.get("public_export_allowed") is True:
            return True
        if classification in ("PUBLIC_FACTUAL_STATS", "UNKNOWN_FOR_REDISTRIBUTION"):
            return True
        if classification == "COPYRIGHTED":
            has_narrative = any(
                isinstance(row.get(k), str) and len(str(row.get(k)).strip()) > 0
                for k in ("body", "content", "narrative", "article_text", "full_text")
            )
            if not has_narrative:
                return True
        return False
    return True


def standings_visible_to_tier(row: Mapping[str, Any], tier: str) -> bool:
    """Standings visibility: explicit public_export_allowed=False always denies non-internal tiers."""
    if not tier_allows_internal(tier):
        rights = row.get("rights")
        if isinstance(rights, Mapping) and rights.get("public_export_allowed") is False:
            return False
    return stat_visible_to_tier(row, tier)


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
    }

    candidates: List[Path] = []
    env_dir = os.environ.get("CBA_KB_APPROVED_RUNTIME_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    else:
        if approved_dir is not None:
            candidates.append(Path(approved_dir))
        if instance_dir is not None:
            inst = Path(instance_dir)
            candidates.append(inst)
            candidates.append(inst.parent.parent)
        if shard_dir is not None:
            sd = Path(shard_dir)
            candidates.append(sd.parent.parent / "approved")
            candidates.append(sd.parent / "approved")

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

    out: Dict[str, Any] = {
        "last_status": last_status,
        "consecutive_failures": consecutive_failures,
        "last_attempt_at": last_attempt_at,
        "last_success_at": last_success_at,
        "last_error_class": last_error_class,
        "last_error_detail": last_error_detail,
        "is_degraded": is_degraded,
    }
    if consecutive_failures_truncated:
        out["consecutive_failures_truncated"] = True
        out["consecutive_failures_lower_bound"] = consecutive_failures_lower_bound
    return out


_SENSITIVE_DOMAINS = frozenset({
    "contract_financial",
    "medical_private",
    "internal_scouting",
    "unverified_rumor",
    "minor_private_social",
})
_VALID_RECIPIENT_TIERS = frozenset({"public", "internal_ops", "privileged_research"})
_RECIPIENT_TIER_RANK = {"public": 0, "internal_ops": 1, "privileged_research": 2}
_AUTH_MAX_RECIPIENT_RANK = {"public": 0, "club_media": 0, "club_scout": 1, "owner": 2}
_DOSSIER_INTERNAL_EXT_RE = re.compile(r"\.(json|jsonl|csv|parquet)\b", re.IGNORECASE)
_PUBLIC_BLOCKED_VISIBILITIES = frozenset({"internal_full", "club_scout", "club_media", "private"})


def _resolve_authorized_recipient_tier(auth_tier: str, requested_tier: Any) -> str:
    """Enforce auth_context ceiling: requested recipient_tier may only narrow, never escalate."""
    max_rank = _AUTH_MAX_RECIPIENT_RANK.get(str(auth_tier or "").strip().lower(), 0)
    req_s = str(requested_tier or "public").strip().lower()
    if req_s not in _RECIPIENT_TIER_RANK:
        return "public"
    eff_rank = min(max_rank, _RECIPIENT_TIER_RANK[req_s])
    for name, rk in _RECIPIENT_TIER_RANK.items():
        if rk == eff_rank:
            return name
    return "public"


def _is_public_record_allowed(row: Mapping[str, Any]) -> bool:
    domain = str(row.get("sensitivity_domain") or "public").strip().lower()
    if domain in _SENSITIVE_DOMAINS:
        return False
    vis = str(row.get("visibility") or "").strip().lower()
    if vis in _PUBLIC_BLOCKED_VISIBILITIES:
        return False
    if row.get("public_export_allowed") is False or row.get("public_rights_revoked") is True:
        return False
    vp = row.get("visibility_policy")
    if isinstance(vp, Mapping) and vp.get("public_export_allowed") is False:
        return False
    rights = row.get("rights")
    if isinstance(rights, Mapping) and rights.get("public_export_allowed") is False:
        return False
    return True


def filter_by_recipient_tier(payload: Any, recipient_tier: str = "public") -> Any:
    """Pre-filter sensitive domains, restricted visibilities, and raw_full_text at Engine egress (Fail-Closed).

    Sports-equality invariant: youth matches (CBDL/U-series), young players, and rotation
    players carry sensitivity_domain="public" and are 100% preserved across all tiers.
    """
    norm_tier = str(recipient_tier or "").strip().lower()
    if norm_tier not in _VALID_RECIPIENT_TIERS:
        norm_tier = "public"
    if norm_tier != "public":
        return copy.deepcopy(payload)

    def _walk(node: Any) -> Any:
        if isinstance(node, Mapping):
            if not _is_public_record_allowed(node):
                return None
            out_d: Dict[str, Any] = {}
            for k, v in node.items():
                if k == "raw_full_text":
                    continue
                if k == "short_excerpt" and isinstance(v, str):
                    if _DOSSIER_INTERNAL_EXT_RE.search(v):
                        continue
                    out_d[k] = v if len(v) <= 160 else (v[:159] + "…")
                    continue
                if isinstance(v, str) and _DOSSIER_INTERNAL_EXT_RE.search(v):
                    out_d[k] = None
                    continue
                cleaned = _walk(v)
                if cleaned is not None or v is None:
                    out_d[k] = cleaned
            return out_d
        if isinstance(node, list):
            out_l: List[Any] = []
            for item in node:
                if isinstance(item, Mapping) and not _is_public_record_allowed(item):
                    continue
                cleaned_item = _walk(item)
                if cleaned_item is not None or item is None:
                    out_l.append(cleaned_item)
            return out_l
        if isinstance(node, str) and _DOSSIER_INTERNAL_EXT_RE.search(node):
            return None
        return copy.deepcopy(node)

    return _walk(payload)


def _scrub_stat_value(val: Any, blocked_keys: set[str]) -> Any:
    if isinstance(val, Mapping):
        return {
            sk: _scrub_stat_value(sv, blocked_keys)
            for sk, sv in val.items()
            if sk not in blocked_keys and not str(sk).endswith("_sha256")
        }
    if isinstance(val, list):
        return [_scrub_stat_value(item, blocked_keys) for item in val]
    if isinstance(val, tuple):
        return [_scrub_stat_value(item, blocked_keys) for item in val]
    return copy.deepcopy(val)


def project_public_stat_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Strip internal provenance, hashes, raw_metrics, and identity_resolution from stats."""
    blocked_keys = {"provenance", "raw_metrics", "identity_resolution", "rights"}
    return _scrub_stat_value(row, blocked_keys)


def _sanitize_value_for_tier(value: Any, tier: str) -> Any:
    """Recursively scrub internal-only fields, filenames, and quote spans per tier."""
    if tier_allows_internal(tier):
        return copy.deepcopy(value)

    allow_quotes = tier_allows_quote_spans(tier)

    if isinstance(value, str):
        if _INTERNAL_FILE_EXT_RE.search(value):
            return None
        for marker in _INTERNAL_MARKER_SUBSTRINGS:
            if marker in value:
                return None
        return value

    if isinstance(value, list):
        cleaned_list = []
        for item in value:
            cleaned = _sanitize_value_for_tier(item, tier)
            if cleaned is not None:
                cleaned_list.append(cleaned)
        return cleaned_list

    if isinstance(value, dict):
        # Drop objects explicitly tagged as NEEDS_SOURCE / INTERNAL_CLUE
        status_val = str(value.get("status") or value.get("verification_status") or "").strip().upper()
        if status_val in ("NEEDS_SOURCE", "INTERNAL_CLUE"):
            return None

        cleaned_dict: Dict[str, Any] = {}
        for k, v in value.items():
            k_low = str(k).lower()
            if k_low in (
                "internal_verbatim_or_note",
                "internal_clue",
                "needs_source_note",
                "attribute_provenance",
                "provenance",
                "source_file",
            ):
                continue
            if "internal" in k_low or "needs_source" in k_low:
                continue
            if not allow_quotes and k_low in ("quote_anchors", "quote_span"):
                continue

            cleaned_v = _sanitize_value_for_tier(v, tier)
            if cleaned_v is None and isinstance(v, (str, dict)):
                # Stripped internal/filename string or NEEDS_SOURCE/INTERNAL_CLUE nested dict
                continue
            cleaned_dict[k] = cleaned_v
        return cleaned_dict

    return value


def _extract_https_urls(obj: Any) -> List[str]:
    urls: List[str] = []
    seen: Set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            s = node.strip()
            if s.startswith("https://") and s not in seen:
                seen.add(s)
                urls.append(s)
        elif isinstance(node, Mapping):
            for v in node.values():
                _walk(v)
        elif isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)

    _walk(obj)
    return urls


def _is_pre_flattened_season(raw: Mapping[str, Any]) -> bool:
    uid = raw.get("person_uid")
    if not isinstance(uid, str) or not uid.startswith("PERS-"):
        return False
    if not str(raw.get("club") or "").strip():
        return False
    metrics = raw.get("metrics")
    if isinstance(metrics, Mapping) and any(raw.get(f) is None and f in metrics for f in ("games_played", "points_per_game", "rebounds_per_game", "assists_per_game")):
        return False
    return True


def _is_pre_flattened_game(raw: Mapping[str, Any]) -> bool:
    uid = raw.get("person_uid")
    if not isinstance(uid, str) or not uid.startswith("PERS-"):
        return False
    if not str(raw.get("club") or "").strip() or not str(raw.get("opponent") or "").strip():
        return False
    metrics = raw.get("metrics")
    if isinstance(metrics, Mapping) and any(raw.get(f) is None and f in metrics for f in ("points", "rebounds", "assists")):
        return False
    return True


def _normalize_and_bridge_stats_records(
    season_stats: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    persons: Sequence[Mapping[str, Any]],
    organizations: Sequence[Mapping[str, Any]],
    identity_links: IdentityLinks | None = None,
    cutoff: HistoricalCutoff | None = None,
    *,
    allow_name_bridge: bool = True,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deterministically bridge collector-native nested stats/game_logs to top-level PERS-* & flat metrics."""
    s_list = [r for r in (season_stats or ()) if isinstance(r, Mapping)]
    g_list = [r for r in (game_logs or ()) if isinstance(r, Mapping)]
    if allow_name_bridge and not identity_links and all(_is_pre_flattened_season(r) for r in s_list) and all(_is_pre_flattened_game(r) for r in g_list):
        return [dict(r) for r in s_list], [dict(r) for r in g_list]

    org_name_by_token: Dict[str, str] = {}
    for o in organizations or ():
        if not isinstance(o, Mapping):
            continue
        display = str(o.get("short_name") or o.get("canonical_name") or o.get("organization_id") or "").strip()
        ext = o.get("external_ids") if isinstance(o.get("external_ids"), Mapping) else {}
        for tok in (
            o.get("organization_id"),
            o.get("team_id"),
            o.get("cba_team_id"),
            ext.get("cba_team_id"),
            ext.get("team_id"),
            o.get("canonical_name"),
            o.get("short_name"),
            *(o.get("aliases") or ()),
        ):
            s = str(tok or "").strip().casefold()
            if s and display:
                org_name_by_token[s] = display

    by_cba_id: Dict[str, set[str]] = {}
    by_player_uid: Dict[str, str] = {}
    by_club_name: Dict[Tuple[str, str], List[str]] = {}
    by_name: Dict[str, List[str]] = {}

    for p in persons or ():
        if not isinstance(p, Mapping):
            continue
        uid = str(p.get("person_uid") or "").strip()
        if not uid:
            continue
        ext = p.get("external_ids") if isinstance(p.get("external_ids"), Mapping) else {}
        declared_links = [
            link["record_key"].partition(":")[2] for link in p.get("record_links") or ()
            if isinstance(link, Mapping) and str(link.get("record_key", "")).startswith("cba_player_id:")
            and link.get("link_status", "same") == "same"
        ]
        for cid_val in (
            *declared_links, *(p.get("provider_player_ids") or ()),
            p.get("cba_player_id"),
            ext.get("cba_player_id"),
            ext.get("provider_player_id"),
            p.get("provider_player_id"),
        ):
            k = str(cid_val or "").strip()
            if k:
                by_cba_id.setdefault(k, set()).add(uid)
        for puid_val in (p.get("player_uid"), ext.get("player_uid")):
            k = str(puid_val or "").strip()
            if k:
                by_player_uid[k] = uid

        p_names = [p.get("canonical_name"), *(p.get("aliases") or ())]
        p_clubs = [p.get("current_club"), p.get("primary_club")]
        for t in p.get("role_tenures") or ():
            if isinstance(t, Mapping):
                p_clubs.append(t.get("organization_name"))
                p_clubs.append(t.get("organization_id"))
        for nm in p_names:
            n_norm = _normalize_text(nm)
            if not n_norm:
                continue
            by_name.setdefault(n_norm, [])
            if uid not in by_name[n_norm]:
                by_name[n_norm].append(uid)
            for cl in p_clubs:
                c_norm = _normalize_text(cl)
                if c_norm:
                    by_club_name.setdefault((c_norm, n_norm), [])
                    if uid not in by_club_name[(c_norm, n_norm)]:
                        by_club_name[(c_norm, n_norm)].append(uid)

    def _resolve_uid(row: Mapping[str, Any]) -> str:
        cur = str(row.get("person_uid") or "").strip()
        external = str(row.get("cba_player_id") or row.get("provider_player_id") or "").strip()
        if identity_links is not None and identity_links.manages("CBA_PLAYER_ID", external):
            confirmed = identity_links.lookup("CBA_PLAYER_ID", external, cutoff)
            return next(iter(confirmed)) if len(confirmed) == 1 else ""
        if cur.startswith("PERS-"):
            registered = by_cba_id.get(external, set())
            return cur if not registered or registered == {cur} else ""
        stable_player = str(row.get("player_uid") or "")
        if stable_player.startswith("PERS-"):
            return stable_player
        for key in ("player_uid",):
            val = str(row.get(key) or "").strip()
            if val in by_player_uid:
                return by_player_uid[val]
        for key in ("cba_player_id", "provider_player_id"):
            val = str(row.get(key) or "").strip()
            if val in by_cba_id:
                matches = by_cba_id[val]
                return next(iter(matches)) if len(matches) == 1 else ""
        if not allow_name_bridge or row.get("unresolved_refresh_identity"):
            return ""
        pname = _normalize_text(row.get("player_name") or row.get("canonical_name"))
        if pname:
            for c_key in (row.get("club"), row.get("team_name"), row.get("team_id")):
                c_norm = _normalize_text(c_key)
                if c_norm and (c_norm, pname) in by_club_name and len(by_club_name[(c_norm, pname)]) == 1:
                    return by_club_name[(c_norm, pname)][0]
                mapped = org_name_by_token.get(str(c_key or "").strip().casefold())
                if mapped:
                    m_norm = _normalize_text(mapped)
                    if (m_norm, pname) in by_club_name and len(by_club_name[(m_norm, pname)]) == 1:
                        return by_club_name[(m_norm, pname)][0]
            if pname in by_name and len(by_name[pname]) == 1:
                return by_name[pname][0]
        return cur

    def _resolve_club_display(row: Mapping[str, Any], name_key: str, id_key: str) -> str:
        explicit = str(row.get(name_key) or "").strip()
        if explicit:
            return explicit
        tid = str(row.get(id_key) or "").strip().casefold()
        if tid and tid in org_name_by_token:
            return org_name_by_token[tid]
        return str(row.get(id_key) or "").strip()

    def is_unconfirmed_managed_row(row: Mapping[str, Any], uid: str) -> bool:
        external = str(row.get("cba_player_id") or row.get("provider_player_id") or "").strip()
        return not uid and identity_links is not None and identity_links.manages("CBA_PLAYER_ID", external)

    norm_season: List[Dict[str, Any]] = []
    for raw in season_stats or ():
        if not isinstance(raw, Mapping):
            continue
        item = copy.deepcopy(dict(raw))
        uid = _resolve_uid(item)
        if is_unconfirmed_managed_row(item, uid):
            continue
        if uid:
            item["person_uid"] = uid
        else:
            item.pop("person_uid", None)
        if not str(item.get("club") or "").strip():
            club_disp = _resolve_club_display(item, "team_name", "team_id")
            if club_disp:
                item["club"] = club_disp
        metrics = item.get("metrics") if isinstance(item.get("metrics"), Mapping) else {}
        for fld in ("games_played", "points_per_game", "rebounds_per_game", "assists_per_game"):
            if item.get(fld) is None and fld in metrics:
                item[fld] = metrics[fld]
        norm_season.append(item)

    norm_games: List[Dict[str, Any]] = []
    for raw in game_logs or ():
        if not isinstance(raw, Mapping):
            continue
        item = copy.deepcopy(dict(raw))
        uid = _resolve_uid(item)
        if is_unconfirmed_managed_row(item, uid):
            continue
        if uid:
            item["person_uid"] = uid
        else:
            item.pop("person_uid", None)
        if not str(item.get("club") or "").strip():
            club_disp = _resolve_club_display(item, "team_name", "team_id")
            if club_disp:
                item["club"] = club_disp
        if not str(item.get("opponent") or "").strip():
            opp_disp = _resolve_club_display(item, "opponent_team_name", "opponent_team_id")
            if opp_disp:
                item["opponent"] = opp_disp
        metrics = item.get("metrics") if isinstance(item.get("metrics"), Mapping) else {}
        for fld in ("points", "rebounds", "assists"):
            if item.get(fld) is None and fld in metrics:
                item[fld] = metrics[fld]
        norm_games.append(item)

    return norm_season, norm_games


class _ActiveRosterDict(dict):
    """Dict preserving {'domestic': [...], 'foreign': [...]} indexing and iterating over player rows."""

    def __iter__(self):
        yield from self.get("domestic") or ()
        yield from self.get("foreign") or ()


class KnowledgeDataset:
    """In-memory read-only CBA-KB snapshot backing the 6 atomic MCP tools."""

    def __init__(
        self,
        *,
        persons: List[Dict[str, Any]],
        bio_profiles: Dict[str, Dict[str, Any]],
        organizations: List[Dict[str, Any]],
        master_rows: List[Dict[str, Any]],
        season_stats: List[Dict[str, Any]],
        game_logs: List[Dict[str, Any]],
        stories: List[Dict[str, Any]],
        roster_ledger: List[Dict[str, Any]],
        registration_time_slices: List[Dict[str, Any]],
        coach_role_facets: Dict[str, Any],
        overseas_tenures: List[Dict[str, Any]],
        youth_tenures: List[Dict[str, Any]],
        coverage_ledger: Dict[str, Any],
        operational_checkpoint: Dict[str, Any],
        shenzhen_pilot_context: Dict[str, Any],
        club_contexts: Optional[Dict[str, Dict[str, Any]]] = None,
        social_profiles: Optional[List[Dict[str, Any]]] = None,
        social_posts: Optional[List[Dict[str, Any]]] = None,
        demand_ledger_path: Optional[Path | str] = None,
        identity_links: IdentityLinks | None = None,
        official_events: OfficialEvents | None = None,
        rulesets: Sequence[Mapping] = (),
        supports_official_events: bool = False,
        published_projection_view: Optional[Dict[str, Any]] = None,
        canonical_facts: Optional[List[Dict[str, Any]]] = None,
        foreign_rows: Optional[List[Dict[str, Any]]] = None,
        pinyin_lookup: Optional[Mapping[str, Any]] = None,
        active_status_reconcile_signals: Optional[Mapping[str, Any]] = None,
        club_season_standings: Optional[List[Dict[str, Any]]] = None,
        club_honors: Optional[Mapping[str, Any]] = None,
        evidence_docs: Optional[List[Dict[str, Any]]] = None,
        changes_ledger: Optional[Mapping[str, Any]] = None,
        match_results: Optional[List[Dict[str, Any]]] = None,
        physical_combine_metrics: Optional[List[Dict[str, Any]]] = None,
        person_relationships: Optional[List[Dict[str, Any]]] = None,
        resolver_decisions: Optional[List[Dict[str, Any]]] = None,
        unmerge_rows: Optional[List[Dict[str, Any]]] = None,
        withheld_anomalies: Optional[List[Dict[str, Any]]] = None,
        verified_evidence_shas: Optional[Set[str]] = None,
        content_envelopes: Optional[List[Dict[str, Any]]] = None,
        news_articles: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        # Deduplicate persons by person_uid so cross-club shards never split lifetime PERS-*
        dedup_persons: List[Dict[str, Any]] = []
        person_by_uid: Dict[str, Dict[str, Any]] = {}
        for p in persons:
            if not isinstance(p, Mapping):
                continue
            uid = str(p.get("person_uid") or "").strip()
            if not uid:
                dedup_persons.append(dict(p))
                continue
            if uid not in person_by_uid:
                p_copy = copy.deepcopy(dict(p))
                person_by_uid[uid] = p_copy
                dedup_persons.append(p_copy)
            else:
                existing = person_by_uid[uid]
                ex_tenures = existing.setdefault("role_tenures", [])
                for t in p.get("role_tenures") or ():
                    if t not in ex_tenures:
                        ex_tenures.append(copy.deepcopy(t))
                ex_aliases = existing.setdefault("aliases", [])
                for a in p.get("aliases") or ():
                    if a not in ex_aliases:
                        ex_aliases.append(a)

        self.persons = dedup_persons
        self.bio_profiles = bio_profiles
        self.organizations = organizations
        self.master_rows = master_rows
        self.foreign_rows = list(foreign_rows or [])
        self.published_projection_view = copy.deepcopy(published_projection_view) if isinstance(published_projection_view, Mapping) else {}
        self.canonical_facts = [copy.deepcopy(dict(f)) for f in (canonical_facts or ()) if isinstance(f, Mapping)]
        norm_season, norm_games = _normalize_and_bridge_stats_records(
            season_stats, game_logs, dedup_persons, organizations, identity_links
        )
        from .game_stats import compute_match_key_players
        from .phase2_guardrails import (
            filter_sourced_relationships,
            resolve_grassroots_bridges,
            withhold_and_flag_implausible_official_numbers,
        )
        from .refresh_inputs import deduplicate_match_results, deduplicate_stats

        norm_games = deduplicate_stats(norm_games, games=True)
        clean_bios, clean_combines, clean_games, auto_anomalies = withhold_and_flag_implausible_official_numbers(
            bio_profiles, physical_combine_metrics or (), norm_games
        )
        self.bio_profiles = clean_bios
        self.season_stats = norm_season
        self.game_logs = clean_games
        self.physical_combine_metrics = clean_combines
        self.person_relationships = filter_sourced_relationships(person_relationships or ())
        self.withheld_anomalies = list(withheld_anomalies or auto_anomalies)
        self.grassroots_bridges = resolve_grassroots_bridges(
            resolver_decisions or (),
            unmerge_rows or (),
            frozenset(verified_evidence_shas or ()),
        )
        self._raw_match_results = [copy.deepcopy(dict(m)) for m in (match_results or ()) if isinstance(m, Mapping)]
        self._raw_physical_combine_metrics = [
            copy.deepcopy(dict(c)) for c in (physical_combine_metrics or ()) if isinstance(c, Mapping)
        ]
        dedup_matches = deduplicate_match_results(self._raw_match_results, organizations=organizations)
        public_games_for_kp = [g for g in self.game_logs if stat_visible_to_tier(g, "public")]
        for m_row in dedup_matches:
            if str(m_row.get("status") or "").strip().upper() == "FINAL":
                m_row["key_players"] = compute_match_key_players(m_row, public_games_for_kp)
        self.match_results = dedup_matches
        self.stories = stories
        self.roster_ledger = roster_ledger
        self.registration_time_slices = registration_time_slices
        self.coach_role_facets = coach_role_facets
        self.overseas_tenures = overseas_tenures
        self.youth_tenures = youth_tenures
        self.coverage_ledger = coverage_ledger
        self.operational_checkpoint = operational_checkpoint
        self.shenzhen_pilot_context = shenzhen_pilot_context
        self.club_contexts = club_contexts if club_contexts is not None else (
            {"ORG-CBA-SHENZHEN": dict(shenzhen_pilot_context)} if shenzhen_pilot_context else {}
        )
        self.social_profiles = list(social_profiles or [])
        self.social_posts = list(social_posts or [])
        self.content_envelopes = list(content_envelopes or [])
        self.news_articles = list(news_articles or [])
        self.club_season_standings = list(club_season_standings or [])
        self.club_honors = dict(club_honors or {})
        if demand_ledger_path is not None:
            self.demand_ledger_path: Optional[Path] = Path(demand_ledger_path)
        else:
            env_ledger = os.environ.get("CBA_KB_DEMAND_LEDGER_PATH", "").strip()
            self.demand_ledger_path = Path(env_ledger) if env_ledger else None

        self._person_by_uid = person_by_uid
        self.pinyin_lookup: Dict[str, Any] = copy.deepcopy(dict(pinyin_lookup)) if isinstance(pinyin_lookup, Mapping) else {}
        self.active_status_reconcile_signals: Dict[str, Any] = (
            copy.deepcopy(dict(active_status_reconcile_signals))
            if isinstance(active_status_reconcile_signals, Mapping)
            else {}
        )
        self.club_registry = ClubRegistry(self.organizations, pinyin_lookup=self.pinyin_lookup or None)
        self._person_by_pinyin: Dict[str, List[str]] = {}
        self._person_by_initials: Dict[str, List[str]] = {}
        self._build_person_pinyin_indexes()
        self.by_person_uid: Mapping[str, Dict[str, Any]] = MappingProxyType(person_by_uid)
        self.by_org_id: Mapping[str, Dict[str, Any]] = MappingProxyType(
            {
                str(o.get("organization_id")): o
                for o in self.organizations
                if isinstance(o, Mapping) and o.get("organization_id")
            }
        )
        self.by_org_season: Mapping[Tuple[str, str], Tuple[Dict[str, Any], ...]] = self._build_org_season_index()
        self._demand_miss_counts: Dict[Tuple[str, str], int] = {}
        self.identity_links = identity_links
        self.official_events = official_events or OfficialEvents({})
        self.rulesets = rulesets
        self.supports_official_events = supports_official_events
        self.published_demands: list[dict] = []
        self._loaded_demand_ids: dict[str, set[str]] = {}
        self.shard_manifest_sha256: str | None = None
        self.shard_club_count: int | None = None
        self._cutoff: HistoricalCutoff | None = None
        self._raw_season_stats = season_stats
        self._raw_game_logs = game_logs
        self.changes_ledger: Dict[str, Any] = dict(changes_ledger) if isinstance(changes_ledger, Mapping) else {}
        if evidence_docs is not None:
            self.evidence_docs: List[Dict[str, Any]] = [dict(d) for d in evidence_docs if isinstance(d, Mapping)]
        else:
            from .evidence_search import build_evidence_corpus_records

            self.evidence_docs = build_evidence_corpus_records(
                stories=self.stories,
                club_honors=self.club_honors,
            )
        # Re-enforce story/event public_export_allowed revocation state onto evidence_docs
        # without stripping authorized non-public tier access when only mcp_public was revoked (F1)
        if self.evidence_docs and self.stories:
            story_by_id: Dict[str, Mapping[str, Any]] = {
                str(st.get("story_id")): st
                for st in self.stories
                if isinstance(st, Mapping) and st.get("story_id")
            }
            for doc in self.evidence_docs:
                st_id = str(doc.get("story_id") or "").strip()
                if st_id and st_id in story_by_id:
                    st_row = story_by_id[st_id]
                    st_vis = str(st_row.get("visibility") or "").strip().lower()
                    vp = st_row.get("visibility_policy")
                    if st_vis == "internal_full":
                        doc["visibility"] = "internal_full"
                        doc["public_export_allowed"] = False
                    elif st_vis == "club_media" and str(doc.get("visibility") or "").lower() == "public_safe":
                        doc["visibility"] = "club_media"
                        doc["public_export_allowed"] = False
                    if (
                        not record_visible_to_tier(st_row, "public")
                        or (isinstance(vp, Mapping) and vp.get("public_export_allowed") is False)
                    ):
                        doc["public_export_allowed"] = False
                        rev_chs = [str(c).strip() for c in (doc.get("revoked_channels") or ()) if str(c).strip()]
                        if "mcp_public" not in rev_chs:
                            rev_chs.append("mcp_public")
                        doc["revoked_channels"] = rev_chs

    def _build_person_pinyin_indexes(self) -> None:
        """Cross-index v0.7.9 `pinyin_lookup.json['persons']` against registered PERS-* identities."""
        persons_pl = self.pinyin_lookup.get("persons") if isinstance(self.pinyin_lookup, Mapping) else None
        if not isinstance(persons_pl, Mapping):
            return
        uids_by_name: Dict[str, List[str]] = {}
        for p in self.persons:
            uid = str(p.get("person_uid") or "").strip()
            if not uid:
                continue
            for nm in (p.get("canonical_name"), *(p.get("aliases") or ())):
                norm_nm = _normalize_text(nm)
                if norm_nm:
                    uids_by_name.setdefault(norm_nm, [])
                    if uid not in uids_by_name[norm_nm]:
                        uids_by_name[norm_nm].append(uid)
        for p_name, entry in persons_pl.items():
            if not isinstance(p_name, str) or not isinstance(entry, Mapping):
                continue
            matched_uids = uids_by_name.get(_normalize_text(p_name), [])
            if not matched_uids:
                continue
            fp = _normalize_text(entry.get("full_pinyin"))
            ini = _normalize_text(entry.get("initials"))
            for uid in matched_uids:
                if fp and len(fp) >= 2:
                    lst = self._person_by_pinyin.setdefault(fp, [])
                    if uid not in lst:
                        lst.append(uid)
                if ini and len(ini) >= 2:
                    lst = self._person_by_initials.setdefault(ini, [])
                    if uid not in lst:
                        lst.append(uid)

    def _build_org_season_index(self) -> Mapping[Tuple[str, str], Tuple[Dict[str, Any], ...]]:
        """Build read-only `(organization_id, season)` index across roster_ledger, master_rows, and foreign_rows."""
        acc: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for source_tag, collection in (
            ("roster_ledger", self.roster_ledger),
            ("master_rows", self.master_rows),
            ("foreign_rows", self.foreign_rows),
        ):
            for row in collection:
                if not isinstance(row, Mapping):
                    continue
                oid_k = str(row.get("organization_id") or "").strip()
                if not oid_k:
                    res_o = self.club_registry.resolve_strict(row.get("club") or row.get("club_official"))
                    if res_o.is_resolved and res_o.organization_id:
                        oid_k = res_o.organization_id
                seas_k = str(row.get("season") or "").strip()
                if oid_k and seas_k:
                    acc.setdefault((oid_k, seas_k), []).append(
                        {"_index_source": source_tag, **row}
                    )
        return MappingProxyType({k: tuple(v) for k, v in acc.items()})

    @property
    def release_id(self) -> str:
        return str(self.operational_checkpoint.get("release_id") or "unknown")

    @property
    def code_commit(self) -> str:
        return str(self.operational_checkpoint.get("code_commit") or "unknown")

    @property
    def observed_until(self) -> str:
        return str(
            self.operational_checkpoint.get("observed_until")
            or self.coverage_ledger.get("observed_until")
            or "unknown"
        )

    @property
    def entity_count(self) -> int:
        return len(self.persons) + len(self.organizations)

    @property
    def generation_id(self) -> str:
        if self.shard_manifest_sha256:
            return f"gen-{self.shard_manifest_sha256[:12]}"
        digest = hashlib.sha256(
            json.dumps(
                {
                    "release_id": self.release_id,
                    "observed_until": self.observed_until,
                    "persons": len(self.persons),
                    "stories": len(self.stories),
                    "master_rows": len(self.master_rows),
                    "foreign_rows": len(self.foreign_rows),
                    "season_stats": len(self.season_stats),
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        return f"gen-{digest[:12]}"

    @classmethod
    def _from_file_map(
        cls,
        files: Mapping[str, bytes],
        *,
        demand_ledger_path: Optional[Path | str] = None,
        audited_shards: bool = False,
    ) -> "KnowledgeDataset":
        persons: List[Dict[str, Any]] = []
        bio_profiles: Dict[str, Dict[str, Any]] = {}
        organizations: List[Dict[str, Any]] = []
        master_rows: List[Dict[str, Any]] = []
        foreign_rows: List[Dict[str, Any]] = []
        season_stats: List[Dict[str, Any]] = []
        game_logs: List[Dict[str, Any]] = []
        stories: List[Dict[str, Any]] = []
        roster_ledger: List[Dict[str, Any]] = []
        registration_time_slices: List[Dict[str, Any]] = []
        coach_role_facets: Dict[str, Any] = {}
        overseas_tenures: List[Dict[str, Any]] = []
        youth_tenures: List[Dict[str, Any]] = []
        coverage_ledger: Dict[str, Any] = {}
        operational_checkpoint: Dict[str, Any] = {}
        shenzhen_pilot_context: Dict[str, Any] = {}
        club_contexts: Dict[str, Dict[str, Any]] = {}
        social_profiles: List[Dict[str, Any]] = []
        social_posts: List[Dict[str, Any]] = []
        pinyin_lookup: Dict[str, Any] = {}
        active_status_reconcile_signals: Dict[str, Any] = {}
        club_season_standings: List[Dict[str, Any]] = []
        club_honors: Dict[str, Any] = {}
        evidence_docs: Optional[List[Dict[str, Any]]] = None
        changes_ledger: Optional[Dict[str, Any]] = None
        match_results: List[Dict[str, Any]] = []
        physical_combine_metrics: List[Dict[str, Any]] = []
        person_relationships: List[Dict[str, Any]] = []
        resolver_decisions: List[Dict[str, Any]] = []
        unmerge_rows: List[Dict[str, Any]] = []
        withheld_anomalies: List[Dict[str, Any]] = []
        content_envelopes: List[Dict[str, Any]] = []
        news_articles: List[Dict[str, Any]] = []

        for rel_path in sorted(files.keys()):
            data = files[rel_path]
            posix = PurePosixPath(rel_path.replace("\\", "/"))
            fname = posix.name
            fname_low = fname.lower()
            parent_names = {p.lower() for p in posix.parts[:-1]}

            if fname_low == "person_registry.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict) and isinstance(parsed.get("persons"), list):
                    persons.extend(p for p in parsed["persons"] if isinstance(p, dict))
                elif isinstance(parsed, list):
                    persons.extend(p for p in parsed if isinstance(p, dict))
            elif fname_low == "person_bio_profiles.json":
                parsed = _parse_json_bytes(data)
                raw_profiles = parsed.get("profiles") if isinstance(parsed, dict) and "profiles" in parsed else parsed
                if isinstance(raw_profiles, dict):
                    for uid, prof in raw_profiles.items():
                        if isinstance(prof, dict):
                            bio_profiles[str(uid)] = prof
                elif isinstance(raw_profiles, list):
                    for prof in raw_profiles:
                        if isinstance(prof, dict) and prof.get("person_uid"):
                            bio_profiles[str(prof["person_uid"])] = prof
            elif fname_low == "organization_profiles.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict) and isinstance(parsed.get("organizations"), list):
                    organizations.extend(o for o in parsed["organizations"] if isinstance(o, dict))
                elif isinstance(parsed, list):
                    organizations.extend(o for o in parsed if isinstance(o, dict))
            elif fname_low in ("master_rows.jsonl", "master_rows.json"):
                master_rows.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("foreign_rows.jsonl", "foreign_rows.json"):
                foreign_rows.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "master.csv" or (fname_low.endswith(".csv") and ("domestic" in fname_low or "foreign" in fname_low)):
                master_rows.extend(_parse_csv_bytes(data))
            elif "game_logs" in parent_names and (fname_low.endswith(".json") or fname_low.endswith(".jsonl")):
                game_logs.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low.startswith("season_stats") and (fname_low.endswith(".json") or fname_low.endswith(".jsonl")):
                season_stats.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("story_records.jsonl", "story_records.json"):
                stories.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("club_season_roster_ledger.jsonl", "club_season_roster_ledger.json"):
                roster_ledger.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("registration_time_slices.jsonl", "registration_time_slices.json"):
                registration_time_slices.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "coach_role_facets.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    coach_role_facets = parsed
            elif fname_low in ("person_overseas_tenures.jsonl", "person_overseas_tenures.json"):
                overseas_tenures.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("youth_national_tenures.jsonl", "youth_national_tenures.json"):
                youth_tenures.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "coverage_ledger.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    coverage_ledger = parsed
            elif fname_low == "operational_checkpoint.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    operational_checkpoint = parsed
            elif fname_low == "shenzhen_pilot_context.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    shenzhen_pilot_context = parsed
                    oid = str(parsed.get("organization_id") or "ORG-CBA-SHENZHEN")
                    club_contexts.setdefault(oid, {}).update(parsed)
            elif fname_low in ("club_context.json", "club_pack.json"):
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict):
                    oid = str(parsed.get("organization_id") or "").strip()
                    if not oid and len(posix.parts) >= 2:
                        oid = posix.parts[-2]
                    if oid:
                        club_contexts.setdefault(oid, {}).update(parsed)
            elif fname_low == "social_profiles.json":
                parsed = _parse_json_bytes(data)
                if isinstance(parsed, dict) and isinstance(parsed.get("profiles"), list):
                    social_profiles.extend(p for p in parsed["profiles"] if isinstance(p, dict))
                elif isinstance(parsed, list):
                    social_profiles.extend(p for p in parsed if isinstance(p, dict))
            elif fname_low in ("social_posts.jsonl", "social_posts.json"):
                social_posts.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("content_envelopes.jsonl", "content_envelopes.json"):
                content_envelopes.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("news_articles.jsonl", "news_articles.json"):
                news_articles.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("foreign_rows.jsonl", "foreign_rows.json"):
                foreign_rows.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "pinyin_lookup.json":
                try:
                    parsed = _parse_json_bytes(data)
                    if isinstance(parsed, dict):
                        pinyin_lookup = parsed
                except (ValueError, UnicodeDecodeError):
                    pinyin_lookup = {}
            elif fname_low in ("club_season_standings.jsonl", "club_season_standings.json"):
                club_season_standings.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "club_honors.json":
                try:
                    parsed = _parse_json_bytes(data)
                    if isinstance(parsed, dict):
                        club_honors = parsed
                except (ValueError, UnicodeDecodeError):
                    club_honors = {}
            elif fname_low in ("evidence_corpus.jsonl", "evidence_corpus.json"):
                evidence_docs = _parse_json_or_jsonl_bytes(data)
            elif fname_low == "changes_ledger.json":
                try:
                    parsed = _parse_json_bytes(data)
                    if isinstance(parsed, dict):
                        changes_ledger = parsed
                except (ValueError, UnicodeDecodeError):
                    changes_ledger = {}
            elif fname_low in ("match_results.jsonl", "match_results.json"):
                match_results.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("physical_combine_metrics.jsonl", "physical_combine_metrics.json"):
                physical_combine_metrics.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("person_relationships.jsonl", "person_relationships.json"):
                person_relationships.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("resolver_decisions.jsonl", "resolver_decisions.json"):
                resolver_decisions.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("identity_unmerge_ledger.jsonl", "identity_unmerge_ledger.json"):
                unmerge_rows.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low in ("withheld_anomalies.jsonl", "withheld_anomalies.json"):
                withheld_anomalies.extend(_parse_json_or_jsonl_bytes(data))
            elif fname_low == "active_status_reconcile_signals.json":
                try:
                    parsed = _parse_json_bytes(data)
                    if isinstance(parsed, dict):
                        active_status_reconcile_signals = parsed
                except (ValueError, UnicodeDecodeError):
                    active_status_reconcile_signals = {}

        from .file_handoff import original_digest

        verified = frozenset()
        if audited_shards and EVIDENCE_RECEIPT in files:
            entries = json.loads(files[EVIDENCE_RECEIPT])
            if not isinstance(entries, list) or not all(isinstance(entry, str) and HEX_DIGEST.fullmatch(entry) for entry in entries):
                raise ValueError("INVALID_ORIGINALS_RECEIPT")
            verified = frozenset(entries)
        v_shas = {
            original_digest(k)
            for k, b in files.items()
            if k.startswith("evidence/") and original_digest(k) and hashlib.sha256(b).hexdigest() == original_digest(k)
        }
        if not audited_shards or evidence_docs is None:
            from .evidence_search import build_evidence_corpus_records

            ev_rows = _parse_json_or_jsonl_bytes(files["official_events.jsonl"]) if "official_events.jsonl" in files else []
            evidence_docs = build_evidence_corpus_records(
                stories=stories,
                official_events_rows=ev_rows,
                evidence_files=files,
                club_honors=club_honors,
                verified_shas=v_shas,
                validated_rows=verified,
            )

        dataset = cls(
            persons=persons,
            bio_profiles=bio_profiles,
            organizations=organizations,
            master_rows=master_rows,
            foreign_rows=foreign_rows,
            pinyin_lookup=pinyin_lookup or None,
            active_status_reconcile_signals=active_status_reconcile_signals or None,
            club_season_standings=club_season_standings,
            club_honors=club_honors,
            evidence_docs=evidence_docs,
            changes_ledger=changes_ledger,
            season_stats=season_stats,
            game_logs=game_logs,
            stories=stories,
            roster_ledger=roster_ledger,
            registration_time_slices=registration_time_slices,
            coach_role_facets=coach_role_facets,
            overseas_tenures=overseas_tenures,
            youth_tenures=youth_tenures,
            coverage_ledger=coverage_ledger,
            operational_checkpoint=operational_checkpoint,
            shenzhen_pilot_context=shenzhen_pilot_context,
            club_contexts=club_contexts,
            social_profiles=social_profiles,
            social_posts=social_posts,
            demand_ledger_path=demand_ledger_path,
            identity_links=IdentityLinks(files, verified) if "identity_links.jsonl" in files or "identity_unmerge_ledger.jsonl" in files else None,
            official_events=OfficialEvents(files, verified),
            supports_official_events=(
                "official_events.jsonl" in files or bool(operational_checkpoint.get("official_events_enabled"))
                or any(bool(context.get("seasons")) for context in club_contexts.values())
            ),
            rulesets=[row for row in jsonl_rows(files.get("ruleset_versions.jsonl", b""))
                      if evidence_verified(files, row, "evidence_sha256", verified) or bool(row.get("policy_id"))],
            match_results=match_results,
            physical_combine_metrics=physical_combine_metrics,
            person_relationships=person_relationships,
            resolver_decisions=resolver_decisions,
            unmerge_rows=unmerge_rows,
            withheld_anomalies=withheld_anomalies,
            content_envelopes=content_envelopes,
            news_articles=news_articles,
            verified_evidence_shas=(
                v_shas | {
                    str(s).strip().lower()
                    for s in (operational_checkpoint.get("verified_evidence_shas") or ())
                    if isinstance(s, str) and len(s.strip()) == 64
                }
                if audited_shards
                else v_shas
            ),
            published_projection_view=(
                json.loads(files["published_projection_view.json"].decode("utf-8"))
                if "published_projection_view.json" in files
                else None
            ),
            canonical_facts=(
                (lambda obj: obj.get("facts", obj) if isinstance(obj, dict) else obj)(
                    json.loads(files["canonical_facts.json"].decode("utf-8"))
                )
                if "canonical_facts.json" in files
                else None
            ),
        )

        dataset.audited_shards = bool(audited_shards)
        if audited_shards and "demand_receipts.jsonl" in files:
            dataset.published_demands = [
                row for row in jsonl_rows(normalize_demand_receipts(files["demand_receipts.jsonl"]))
                if row["stage"] == "PUBLISHED" and row["status"] == "SUCCEEDED" and row.get("result_ref")
            ]
        return dataset

    @classmethod
    def from_data_dir(
        cls,
        data_dir: Path | str,
        *,
        demand_ledger_path: Optional[Path | str] = None,
    ) -> "KnowledgeDataset":
        from .file_handoff import (
            legacy_collector_digest, pin_snapshot, read_member, snapshot_paths, validate_originals, verified_snapshot,
        )

        root = Path(data_dir)
        if not root.is_dir() and not root.is_symlink():
            raise ValueError(f"DATA_DIR_NOT_FOUND: {root}")
        root = pin_snapshot(root)
        paths = sorted(snapshot_paths(root))
        source_manifest, verified = verified_snapshot(root, paths)
        files: Dict[str, bytes] = {
            rel: verified[rel] if source_manifest else read_member(root, rel)
            for rel in paths if rel not in ("manifest.json", ".identity-links.lock") and not _is_forbidden_bundle_path(rel)
        }
        legacy_collector_digest(files.get("collector_shard_manifest.json"))
        validate_originals(files, allow_legacy_txt_gap=source_manifest is None)
        return cls._from_file_map(files, demand_ledger_path=demand_ledger_path)

    @classmethod
    def from_sharded_dir(
        cls,
        shard_dir: Path | str,
        *,
        clubs: Optional[Sequence[str]] = None,
        demand_ledger_path: Optional[Path | str] = None,
    ) -> "KnowledgeDataset":
        from .club_sharding import _load_manifest_members, _local_manifest, _parse_manifest

        root = Path(shard_dir)
        blob = _local_manifest(root)
        manifest = _parse_manifest(blob)
        files = _load_manifest_members(root, manifest, clubs)
        if _local_manifest(root) != blob:
            raise ValueError("SHARD_MANIFEST_CHANGED_DURING_LOAD")
        dataset = cls._from_shard_snapshot(
            files, manifest, blob, local_output=root.parent if root.name == "shards" else None,
            demand_ledger_path=demand_ledger_path, clubs=clubs, shard_dir=root,
        )
        dataset.record_loaded_supply()
        return dataset

    load_from_shards = from_sharded_dir

    @classmethod
    def _from_shard_snapshot(cls, files, manifest, blob, *, local_output, demand_ledger_path, clubs, shard_dir=None):
        from .club_sharding import _is_attested, find_shard_attestation_key, refresh_attestation_key

        key = find_shard_attestation_key(shard_dir, manifest=manifest) if shard_dir is not None else refresh_attestation_key(local_output)
        audited = _is_attested(manifest, key)
        if key is not None and not audited:
            raise ValueError("INVALID_ENGINE_SHARD_ATTESTATION")
        dataset = cls._from_file_map(files, demand_ledger_path=demand_ledger_path, audited_shards=audited)
        dataset.shard_manifest_sha256 = hashlib.sha256(blob).hexdigest()
        dataset._publication_rights_root = local_output
        dataset._shard_dir = Path(shard_dir) if shard_dir is not None else None
        dataset._publication_rights_generation = manifest.get("public_rights_generation")
        if not dataset.public_rights_current():
            raise ValueError("PUBLIC_SCOPE_BLOCKED")
        dataset.shard_club_count = len(set(clubs)) if clubs else len(manifest.get("shards") or {})
        return dataset

    def public_rights_current(self) -> bool:
        from .club_sharding import local_public_rights_generation

        output = getattr(self, "_publication_rights_root", None)
        if output is None:
            return True
        try:
            return local_public_rights_generation(output) == self._publication_rights_generation
        except (OSError, ValueError):
            return False

    @classmethod
    def from_bundle_tarball(
        cls,
        tarball_path: Path | str,
        *,
        max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
        max_extracted_bytes: int = DEFAULT_MAX_EXTRACTED_BYTES,
        max_members: int = DEFAULT_MAX_MEMBERS,
    ) -> "KnowledgeDataset":
        path = Path(tarball_path)
        if not path.is_file():
            raise ValueError(f"BUNDLE_TARBALL_NOT_FOUND: {path}")
        compressed_size = path.stat().st_size
        if compressed_size > max_compressed_bytes:
            raise ValueError(
                f"TARBALL_COMPRESSED_SIZE_EXCEEDED: {compressed_size} > {max_compressed_bytes}"
            )

        files: Dict[str, bytes] = {}
        total_extracted = 0
        member_count = 0

        with tarfile.open(path, "r:*") as tf:
            for member in tf:
                member_count += 1
                if member_count > max_members:
                    raise ValueError(f"TARBALL_TOO_MANY_MEMBERS: > {max_members}")

                if (
                    member.issym()
                    or member.islnk()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                ):
                    raise ValueError(f"UNSAFE_TAR_MEMBER_TYPE: {member.name!r}")

                clean_name = _validate_tar_member_name(member.name)

                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError(f"UNSUPPORTED_TAR_MEMBER: {member.name!r}")
                if member.size < 0 or member.size > max_extracted_bytes:
                    raise ValueError(f"TARBALL_MEMBER_TOO_LARGE: {member.name!r}")

                extracted_stream = tf.extractfile(member)
                if extracted_stream is None:
                    continue

                buf = io.BytesIO()
                while True:
                    chunk = extracted_stream.read(65536)
                    if not chunk:
                        break
                    total_extracted += len(chunk)
                    if total_extracted > max_extracted_bytes:
                        raise ValueError(
                            f"TARBALL_EXTRACTED_SIZE_EXCEEDED: > {max_extracted_bytes}"
                        )
                    buf.write(chunk)
                files[clean_name] = buf.getvalue()

        return cls._from_file_map(files)

    # ------------------------------------------------------------------
    # Entity & club lookup helpers (unified ClubRegistry, zero bidirectional `in`)
    # ------------------------------------------------------------------
    def _club_aliases_for(self, club_query: str) -> Set[str]:
        res = self.club_registry.resolve_search(club_query)
        if res.is_resolved and res.organization_id:
            aliases = self.club_registry.all_aliases_for(res.organization_id)
            org = self.by_org_id.get(res.organization_id)
            if org:
                for n in (org.get("organization_id"), org.get("canonical_name"), org.get("short_name"), *(org.get("aliases") or ())):
                    if n:
                        aliases.add(_normalize_text(n))
            return aliases
        q_cf = _normalize_text(club_query)
        return {q_cf} if q_cf else set()

    def _club_matches(self, candidate_club: Any, club_query: str) -> bool:
        if not club_query:
            return True
        c_raw = str(candidate_club or "").strip()
        if not c_raw:
            return False
        q_res = self.club_registry.resolve_search(club_query)
        c_res = self.club_registry.resolve_strict(c_raw)
        if q_res.is_resolved and c_res.is_resolved:
            return q_res.organization_id == c_res.organization_id
        c_cf = _normalize_text(c_raw)
        if q_res.is_resolved and q_res.organization_id:
            return c_cf in self._club_aliases_for(club_query)
        return c_cf == _normalize_text(club_query)

    def _resolve_club_info(self, club_query: str) -> Tuple[str, Optional[str], Set[str]]:
        res = self.club_registry.resolve_search(club_query)
        if res.is_resolved and res.organization_id:
            org = self.by_org_id.get(res.organization_id)
            if org is not None:
                display = str(org.get("short_name") or org.get("canonical_name") or res.short_name or club_query)
                return display, res.organization_id, self._club_aliases_for(club_query)
            return str(res.short_name or res.canonical_name or club_query), res.organization_id, self._club_aliases_for(club_query)
        return club_query.strip(), None, {_normalize_text(club_query)}

    def _person_match_dict(self, p: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "entity_id": str(p.get("person_uid") or ""),
            "entity_kind": "person",
            "canonical_name": str(p.get("canonical_name") or ""),
            "club": str(p.get("current_club") or p.get("primary_club") or ""),
            "role": str(p.get("primary_role") or ""),
            "aliases": list(p.get("aliases") or []),
        }

    def _org_match_dict(self, o: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "entity_id": str(o.get("organization_id") or ""),
            "entity_kind": "organization",
            "canonical_name": str(o.get("canonical_name") or ""),
            "club": str(o.get("short_name") or o.get("canonical_name") or ""),
            "role": "CLUB",
            "aliases": list(o.get("aliases") or []),
        }

    # ------------------------------------------------------------------
    # Tool 1: kb_status
    # ------------------------------------------------------------------
    def tool_kb_status(self, arguments: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        tier = auth_context.effective_tier
        if tier_allows_internal(tier):
            story_count = len(self.stories)
        else:
            story_count = sum(
                1
                for s in self.stories
                if isinstance(s.get("visibility_policy"), Mapping)
                and s["visibility_policy"].get("public_export_allowed") is True
            )

        freshness = (
            self.published_projection_view.get("freshness")
            or self.operational_checkpoint.get("freshness")
            or {
                "as_of": self.observed_until,
                "source_health": "UNKNOWN",
                "is_stale": False,
                "notice_zh": f"数据观察截止至 {self.observed_until}",
                "domains": {},
            }
        )
        return {
            "release_id": self.release_id,
            "code_commit": self.code_commit,
            "observed_until": self.observed_until,
            "freshness": freshness,
            "upstream_collector_health": probe_upstream_collector_health(
                shard_dir=getattr(self, "_shard_dir", None),
            ),
            "entity_counts": {
                "persons": len(self.persons),
                "organizations": len(self.organizations),
            },
            "story_count": story_count,
            "overseas_tenure_count": len(self.overseas_tenures),
            "youth_tenure_count": len(self.youth_tenures),
            "effective_tier": tier,
            "capabilities": {
                "visibility": tier_visibility(tier),
                "quote_spans_allowed": tier_allows_quote_spans(tier),
                "internal_clues_allowed": tier_allows_internal(tier),
                "full_game_logs_filter": tier != "public",
            },
        }

    # ------------------------------------------------------------------
    # Tool 2: resolve_entity
    # ------------------------------------------------------------------
    def tool_resolve_entity(self, arguments: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValueError("Missing required argument: query")
        entity_kind = str(arguments.get("entity_kind") or "any").strip()
        club_hint = str(arguments.get("club_hint") or "").strip()
        system, separator, external = query.partition(":")
        if self.identity_links is not None and separator and system in SYSTEMS and entity_kind in ("any", "person"):
            matches = [
                self._person_match_dict(self._person_by_uid[uid])
                for uid in sorted(self.identity_links.lookup(system, external, self._cutoff))
                if uid in self._person_by_uid
            ]
            return self._resolve_response(matches, query, club_hint)
        q_cf = _normalize_text(query)

        exact_id_matches: List[Dict[str, Any]] = []
        exact_name_matches: List[Dict[str, Any]] = []
        alias_or_partial_matches: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()

        if entity_kind in ("any", "person"):
            for p in self.persons:
                uid = str(p.get("person_uid") or "")
                cname = _normalize_text(p.get("canonical_name"))
                ename = _normalize_text(p.get("english_name"))
                aliases = [_normalize_text(a) for a in (p.get("aliases") or ()) if a]

                if uid and _normalize_text(uid) == q_cf:
                    if uid not in seen_ids:
                        seen_ids.add(uid)
                        exact_id_matches.append(self._person_match_dict(p))
                    continue

                if q_cf in (cname, ename):
                    if uid not in seen_ids:
                        seen_ids.add(uid)
                        exact_name_matches.append(self._person_match_dict(p))
                    continue

                if (
                    q_cf in aliases
                    or (q_cf and q_cf in cname)
                    or (q_cf and q_cf in ename)
                    or any(q_cf and q_cf in a for a in aliases)
                ):
                    if uid not in seen_ids:
                        seen_ids.add(uid)
                        alias_or_partial_matches.append(self._person_match_dict(p))

        correction_notice: Optional[str] = None
        if entity_kind in ("any", "organization"):
            reg_res = self.club_registry.resolve_search(query)
            if reg_res.status == "AMBIGUOUS":
                for cand in reg_res.candidates:
                    if cand.organization_id in seen_ids:
                        continue
                    seen_ids.add(cand.organization_id)
                    org = self.by_org_id.get(cand.organization_id)
                    if org is not None:
                        exact_name_matches.append(self._org_match_dict(org))
                    else:
                        exact_name_matches.append(
                            {
                                "entity_id": cand.organization_id,
                                "entity_kind": "organization",
                                "canonical_name": cand.canonical_name,
                                "short_name": cand.short_name,
                                "club": cand.canonical_name,
                                "aliases": [],
                            }
                        )
            elif reg_res.is_resolved and reg_res.organization_id:
                org = self.by_org_id.get(reg_res.organization_id)
                if org is not None and reg_res.organization_id not in seen_ids:
                    seen_ids.add(reg_res.organization_id)
                    if reg_res.match_kind == "exact":
                        exact_name_matches.append(self._org_match_dict(org))
                    else:
                        alias_or_partial_matches.append(self._org_match_dict(org))
                    if reg_res.correction_notice:
                        correction_notice = reg_res.correction_notice
            else:
                for o in self.organizations:
                    oid = str(o.get("organization_id") or "")
                    cname = _normalize_text(o.get("canonical_name"))
                    sname = _normalize_text(o.get("short_name"))
                    aliases = [_normalize_text(a) for a in (o.get("aliases") or ()) if a]

                    if oid and _normalize_text(oid) == q_cf:
                        if oid not in seen_ids:
                            seen_ids.add(oid)
                            exact_id_matches.append(self._org_match_dict(o))
                        continue
                    if q_cf in (cname, sname):
                        if oid not in seen_ids:
                            seen_ids.add(oid)
                            exact_name_matches.append(self._org_match_dict(o))
                        continue
                    if q_cf in aliases:
                        if oid not in seen_ids:
                            seen_ids.add(oid)
                            alias_or_partial_matches.append(self._org_match_dict(o))

        if exact_id_matches:
            matches = exact_id_matches
        elif exact_name_matches:
            matches = exact_name_matches
        else:
            matches = alias_or_partial_matches

        # REQ-261-1 Cut 1c: Person pinyin / initials / homophone fallback (only when standard search finds nothing)
        person_pinyin_matched = False
        if not matches and entity_kind in ("any", "person") and q_cf:
            cand_uids: List[str] = []
            if len(q_cf) >= 2 and q_cf.isascii():
                for u in (*self._person_by_pinyin.get(q_cf, ()), *self._person_by_initials.get(q_cf, ())):
                    if u not in cand_uids:
                        cand_uids.append(u)
            elif len(q_cf) >= 2 and not q_cf.isascii():
                for py_cand in self.club_registry.derive_pinyin_candidates(query):
                    for u in self._person_by_pinyin.get(py_cand, ()):
                        if u not in cand_uids:
                            cand_uids.append(u)
            if cand_uids:
                matches = [
                    self._person_match_dict(self._person_by_uid[u])
                    for u in cand_uids
                    if u in self._person_by_uid
                ]
                person_pinyin_matched = bool(matches)

        if club_hint and len(matches) > 1:
            def _match_club_hint(m: Mapping[str, Any]) -> bool:
                if self._club_matches(m.get("club"), club_hint):
                    return True
                eid = str(m.get("entity_id") or "").strip()
                p_obj = self._person_by_uid.get(eid) if eid else None
                if isinstance(p_obj, Mapping):
                    for c_val in (
                        p_obj.get("last_registered_club"),
                        p_obj.get("primary_club"),
                        p_obj.get("current_organization_id"),
                    ):
                        if c_val and self._club_matches(c_val, club_hint):
                            return True
                    for t_row in p_obj.get("role_tenures") or ():
                        if isinstance(t_row, Mapping):
                            for tk in (t_row.get("organization_name"), t_row.get("club"), t_row.get("organization_id")):
                                if tk and self._club_matches(tk, club_hint):
                                    return True
                return False

            narrowed = [m for m in matches if _match_club_hint(m)]
            if narrowed:
                matches = narrowed

        resp = self._resolve_response(matches, query, club_hint)
        if person_pinyin_matched and resp.get("status") == "RESOLVED" and matches:
            target_nm = matches[0].get("canonical_name") or matches[0].get("entity_id")
            correction_notice = f"已为您按拼音/同音匹配「{target_nm}」（输入词「{query}」）"
        if correction_notice and resp.get("status") == "RESOLVED":
            resp["correction_notice"] = correction_notice
        return resp

    def record_loaded_supply(self) -> None:
        if not self.demand_ledger_path or not self.shard_manifest_sha256 or not self.published_demands:
            return
        published_ids = {row["demand_id"] for row in self.published_demands}
        subjects = {}
        for row in load_demand_ledger(self.demand_ledger_path):
            demand = row.get("demand_id")
            if row.get("schema") != DEMAND_LEDGER_SCHEMA or not isinstance(demand, str) or demand not in published_ids:
                continue
            subject = row.get("subject_ref")
            query = row.get("query_key_normalized")
            if subject is None and self.identity_links is not None and isinstance(query, str):
                system, separator, external = query.partition(":")
                if separator and system in SYSTEMS:
                    matches = self.identity_links.lookup(system, external)
                    if len(matches) == 1:
                        subject = next(iter(matches))
            if isinstance(subject, str) and (
                subject in self._person_by_uid or any(org.get("organization_id") == subject for org in self.organizations)
            ):
                subjects.setdefault(subject, set()).add(demand)
        record_supply_stage(
            self.demand_ledger_path, demand_ids=set().union(*subjects.values()),
            published=self.published_demands, snapshot_digest=self.shard_manifest_sha256, stage="LOADED",
        )
        self._loaded_demand_ids = subjects

    def _safe_record_demand_miss(self, *, query: str, miss_reason: str, query_type: str, club_hint: str = "") -> None:
        if self.demand_ledger_path is None:
            return
        dedup_key = (miss_reason, str(query or "").strip().casefold())
        # Bounded per-process rate-limit: cap unique keys (256) and per-key writes (16)
        count = self._demand_miss_counts.get(dedup_key, 0)
        if (count == 0 and len(self._demand_miss_counts) >= 256) or count >= 16:
            return
        self._demand_miss_counts[dedup_key] = count + 1
        try:
            from .demand_ledger import record_demand_miss

            record_demand_miss(
                self.demand_ledger_path,
                query_key=query,
                miss_reason=miss_reason,
                query_type=query_type,
                club_hint=club_hint or None,
            )
        except (OSError, ValueError):
            # Graceful read-only or corrupt-file fallback
            pass

    def _resolve_response(self, matches: list[dict], query: str, club_hint: str) -> dict:
        if not matches:
            self._safe_record_demand_miss(
                query=query,
                miss_reason="ENTITY_NOT_FOUND",
                query_type="resolve_entity",
                club_hint=club_hint,
            )
            return {
                "status": "NOT_FOUND",
                "matches": [],
                "clarification_needed": False,
            }
        if len(matches) == 1:
            if self.demand_ledger_path and self.shard_manifest_sha256 and self.published_demands:
                record_supply_stage(
                    self.demand_ledger_path, demand_ids=self._loaded_demand_ids.get(matches[0]["entity_id"], set()),
                    published=self.published_demands, snapshot_digest=self.shard_manifest_sha256, stage="HIT",
                )
            return {
                "status": "RESOLVED",
                "entity_id": matches[0]["entity_id"],
                "matches": matches,
                "clarification_needed": False,
            }
        self._safe_record_demand_miss(
            query=query,
            miss_reason="AMBIGUOUS_QUERY",
            query_type="resolve_entity",
            club_hint=club_hint,
        )
        return {
            "status": "AMBIGUOUS",
            "matches": matches,
            "clarification_needed": True,
        }

    # ------------------------------------------------------------------
    # Tool 3: get_person_dossier
    # ------------------------------------------------------------------
    def _resolve_single_person(
        self,
        *,
        person_uid: Optional[str],
        name: Optional[str],
        club_hint: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        if person_uid:
            uid_s = str(person_uid).strip()
            p = self._person_by_uid.get(uid_s)
            if p is not None:
                return p, None
            return None, {"status": "NOT_FOUND", "person_uid": uid_s}

        if name:
            res = self.tool_resolve_entity(
                {"query": name, "entity_kind": "person", "club_hint": club_hint or ""},
                AuthContext("public", "internal", "internal:resolve", True),
            )
            if res["status"] == "RESOLVED":
                uid = res["matches"][0]["entity_id"]
                notice = res.get("correction_notice")
                return self._person_by_uid.get(uid), ({"correction_notice": notice} if notice else None)
            return None, res

        raise ValueError("Either person_uid or name is required")

    def tool_get_person_dossier(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        tier = auth_context.effective_tier
        person, meta_or_err = self._resolve_single_person(
            person_uid=arguments.get("person_uid"),
            name=arguments.get("name"),
            club_hint=arguments.get("club_hint"),
        )
        if person is None:
            return {
                "status": (meta_or_err or {}).get("status", "NOT_FOUND"),
                "effective_tier": tier,
                "resolution": meta_or_err,
            }

        uid = str(person["person_uid"])
        req_sections = arguments.get("sections")
        if req_sections is None:
            sections = list(_ALL_DOSSIER_SECTIONS)
        else:
            sections = [str(s) for s in req_sections if str(s) in _ALL_DOSSIER_SECTIONS]

        result: Dict[str, Any] = {
            "status": "FOUND",
            "person_uid": uid,
            "canonical_name": person.get("canonical_name"),
            "effective_tier": tier,
        }
        if isinstance(meta_or_err, Mapping) and meta_or_err.get("correction_notice"):
            result["correction_notice"] = meta_or_err["correction_notice"]

        bio = self.bio_profiles.get(uid, {})
        if not tier_allows_internal(tier):
            bio = project_public_bio(bio)
        stats_rows = [s for s in self.season_stats
                      if str(s.get("person_uid") or "") == uid and stat_visible_to_tier(s, tier)]
        game_rows = sorted(
            [g for g in self.game_logs
             if str(g.get("person_uid") or "") == uid and stat_visible_to_tier(g, tier)],
            key=lambda g: str(g.get("game_date") or ""),
            reverse=True,
        )
        def _project_overseas_for_tier(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
            if tier_allows_internal(tier):
                return [dict(o) for o in rows]
            out: List[Dict[str, Any]] = []
            for o in rows:
                if o.get("rights_verified") is False or o.get("rights_tier") != "D01_FACTUAL_INDEX_ONLY":
                    continue
                raw_refs = list(o.get("evidence_refs") or [])
                if isinstance(o.get("evidence_ref"), Mapping):
                    raw_refs.append(o["evidence_ref"])
                verified_refs = [
                    dict(r)
                    for r in raw_refs
                    if isinstance(r, Mapping)
                    and bool(r.get("raw_sha256"))
                    and r.get("evidence_verification") != "UNVERIFIED_MISSING_RAW_SHA256"
                ]
                if not verified_refs:
                    continue
                oc = dict(o)
                oc["evidence_refs"] = verified_refs
                out.append(oc)
            return out

        overseas_rows = _project_overseas_for_tier(
            [o for o in self.overseas_tenures if str(o.get("person_uid") or "") == uid]
        )
        youth_rows = [y for y in self.youth_tenures if str(y.get("person_uid") or "") == uid]

        person_stories: List[Dict[str, Any]] = []
        for s in self.stories:
            parts = s.get("participants") or []
            if not any(isinstance(pt, Mapping) and str(pt.get("person_uid") or "") == uid for pt in parts):
                continue
            pub_allowed = (
                isinstance(s.get("visibility_policy"), Mapping)
                and s["visibility_policy"].get("public_export_allowed") is True
            )
            if not tier_allows_internal(tier) and not pub_allowed:
                continue
            story_copy = copy.deepcopy(s)
            if not tier_allows_internal(tier):
                from .story_record import _is_public_export_allowed, _public_canonical_source

                if not _is_public_export_allowed(story_copy):
                    continue
                story_copy["canonical_source"] = _public_canonical_source(story_copy.get("canonical_source"))
                story_copy.pop("supporting_sources", None)
                story_copy.pop("deduped_reprints", None)
                story_copy = project_bio_without_evidence_digests(story_copy)
            person_stories.append(story_copy)

        if "summary" in sections:
            def _fact_visible(f: Mapping[str, Any]) -> bool:
                if tier_allows_internal(tier):
                    return True
                return f.get("public_export_allowed") is True and f.get("visibility") == "public_safe"

            proj_cutoff = self._cutoff
            if proj_cutoff is None:
                proj_as_of_raw = (
                    (self.published_projection_view.get("as_of") if isinstance(self.published_projection_view, Mapping) else None)
                    or (self.operational_checkpoint.get("observed_until") if isinstance(self.operational_checkpoint, Mapping) else None)
                )
                if isinstance(proj_as_of_raw, str) and proj_as_of_raw.strip():
                    try:
                        proj_cutoff = parse_as_of(proj_as_of_raw.strip())
                    except ValueError:
                        proj_cutoff = None

            def _fact_in_cutoff(f: Mapping[str, Any]) -> bool:
                if proj_cutoff is None:
                    return True
                kt = f.get("known_time") or f.get("published_at")
                et = f.get("effective_at") or f.get("published_at")
                vt = f.get("valid_to")
                if vt and proj_cutoff.includes(vt):
                    return False
                return proj_cutoff.includes(kt) and proj_cutoff.includes(et)

            person_facts = [
                f for f in self.canonical_facts
                if str(f.get("person_uid") or "") == uid and _fact_visible(f) and _fact_in_cutoff(f)
            ]
            winning_by_uid = (
                self.published_projection_view.get("winning_contracts_by_uid")
                if isinstance(self.published_projection_view, Mapping)
                else None
            )
            winning_proj = (
                winning_by_uid.get(uid)
                if self._cutoff is None and isinstance(winning_by_uid, Mapping)
                else None
            )
            contract_summary = None
            if isinstance(winning_proj, Mapping):
                contract_summary = copy.deepcopy(dict(winning_proj))
            elif person_facts:
                max_eff = max(
                    (str(f.get("effective_at") or ""), str(f.get("published_at") or ""))
                    for f in person_facts
                )
                latest_candidates = [
                    f for f in person_facts
                    if (str(f.get("effective_at") or ""), str(f.get("published_at") or "")) == max_eff
                ]
                if len(latest_candidates) > 1:
                    from .canonical_projection import resolve_atomic_contract_rows

                    flat_rows = [
                        {
                            **f,
                            **(f.get("contract") if isinstance(f.get("contract"), Mapping) else {}),
                        }
                        for f in latest_candidates
                    ]
                    win_flat, _, _ = resolve_atomic_contract_rows(flat_rows)
                    latest_fact = {
                        **win_flat,
                        "contract": {
                            "contract_category": win_flat.get("contract_category"),
                            "contract_expires_on": win_flat.get("contract_expires_on"),
                            "contract_term_raw": win_flat.get("contract_term_raw"),
                            "registration_stage": win_flat.get("registration_stage"),
                            "registration_method": win_flat.get("registration_method"),
                            "former_club_raw": win_flat.get("former_club_raw"),
                        },
                    }
                else:
                    latest_fact = latest_candidates[0]
                c = latest_fact.get("contract") if isinstance(latest_fact.get("contract"), Mapping) else {}
                contract_summary = {
                    "season": latest_fact.get("season"),
                    "organization_id": latest_fact.get("organization_id"),
                    "status_code": latest_fact.get("status_code"),
                    "display_status": latest_fact.get("display_status"),
                    "contract_category": c.get("contract_category"),
                    "contract_expires_on": c.get("contract_expires_on"),
                    "contract_term_raw": c.get("contract_term_raw"),
                    "registration_stage": c.get("registration_stage"),
                    "registration_method": c.get("registration_method"),
                    "former_club_raw": c.get("former_club_raw"),
                }
            else:
                person_master = [
                    m for m in self.master_rows
                    if str(m.get("person_uid") or m.get("player_uid") or "") == uid
                ]
                latest_master = person_master[-1] if person_master else None
                if latest_master is not None:
                    contract_summary = {
                        "season": latest_master.get("season"),
                        "organization_id": latest_master.get("organization_id"),
                        "display_status": latest_master.get("display_status") or latest_master.get("registration_status"),
                        "contract_category": latest_master.get("contract_category"),
                        "contract_expires_on": latest_master.get("contract_expires_on"),
                        "contract_term_raw": latest_master.get("contract_term_raw"),
                        "registration_method": latest_master.get("registration_method"),
                        "former_club_raw": latest_master.get("former_club_raw"),
                    }
            _raw_tenures = copy.deepcopy(person.get("role_tenures") or [])
            _dedup_tenures: List[Dict[str, Any]] = []
            _seen_tkeys: set[tuple[str, str, str, str]] = set()
            for _t in _raw_tenures:
                if not isinstance(_t, Mapping):
                    continue
                _tk = (
                    str(_t.get("organization_id") or "").strip(),
                    str(_t.get("season_start") or _t.get("season") or "").strip(),
                    str(_t.get("season_end") or _t.get("season") or "").strip(),
                    str(_t.get("role") or "PLAYER").strip().upper(),
                    str(_t.get("valid_from") or "").strip(),
                    str(_t.get("valid_to") or "").strip(),
                )
                if _tk in _seen_tkeys:
                    continue
                _seen_tkeys.add(_tk)
                _dedup_tenures.append(dict(_t))
            result["summary"] = {
                "person_uid": uid,
                "canonical_name": person.get("canonical_name"),
                "english_name": person.get("english_name"),
                "aliases": list(person.get("aliases") or []),
                "primary_club": person.get("primary_club"),
                "current_club": person.get("current_club"),
                "primary_role": person.get("primary_role"),
                "roles": list(person.get("roles") or []),
                "role_tenures": _dedup_tenures,
                "contract_summary": contract_summary,
                "temporal_registrations": [
                    {
                        "season": f.get("season"),
                        "organization_id": f.get("organization_id"),
                        "status_code": f.get("status_code"),
                        "display_status": f.get("display_status"),
                        "effective_at": f.get("effective_at"),
                        "published_at": f.get("published_at"),
                    }
                    for f in person_facts
                ],
            }
            from .canonical_projection import collect_person_registration_history
            result["registration_history"] = collect_person_registration_history(
                uid,
                self.master_rows,
                self.foreign_rows,
                self.roster_ledger,
                registry=self.club_registry,
            )

        if "bio" in sections:
            bio_out = copy.deepcopy(bio)
            if isinstance(bio_out, dict) and bio_out:
                bio_out["current_club"] = person.get("current_club")
                if "last_registered_season" in person and not bio_out.get("last_registered_season"):
                    bio_out["last_registered_season"] = person.get("last_registered_season")
                if "last_registered_club" in person and not bio_out.get("last_registered_club"):
                    bio_out["last_registered_club"] = person.get("last_registered_club")
            result["bio"] = bio_out

        if "career_stats" in sections:
            modes = {str(s.get("career_coverage_mode") or "") for s in stats_rows if s.get("career_coverage_mode")}
            coverage_mode = (
                "FULL_CBA_CAREER"
                if modes == {"FULL_CBA_CAREER"}
                else ("PARTIAL_SEASONS_OBSERVED" if stats_rows else "NO_STATS_OBSERVED")
            )
            seasons_copy = copy.deepcopy(stats_rows)
            result["career_stats"] = {
                "career_coverage_mode": coverage_mode,
                "seasons": seasons_copy,
                "season_stats": seasons_copy,
            }

        if "recent_games" in sections:
            cap = DEFAULT_PUBLIC_GAME_LOGS_CAP if not tier_allows_internal(tier) else len(game_rows)
            rg_slice = game_rows[:cap]
            result["recent_games"] = (
                [copy.deepcopy(g) for g in rg_slice]
                if tier_allows_internal(tier)
                else [project_public_stat_row(g) for g in rg_slice]
            )

        combine_rows = [
            copy.deepcopy(c) if tier_allows_internal(tier) else project_public_stat_row(c)
            for c in getattr(self, "physical_combine_metrics", ()) or ()
            if str(c.get("person_uid") or "") == uid and stat_visible_to_tier(c, tier)
        ]
        if combine_rows:
            result["combine_metrics"] = combine_rows
        rel_rows = [
            copy.deepcopy(r) for r in getattr(self, "person_relationships", ()) or ()
            if str(r.get("person_uid") or "") == uid
        ]
        if rel_rows:
            result["relationships"] = rel_rows
        bridge_rows = (getattr(self, "grassroots_bridges", {}) or {}).get(uid) or []
        if bridge_rows:
            result["grassroots_bridges"] = copy.deepcopy(bridge_rows)

        if "youth_national" in sections:
            enriched_youth = []
            for y in youth_rows:
                yc = copy.deepcopy(y)
                stage = str(yc.get("participation_stage") or "")
                if stage in _YOUTH_STAGE_LABELS_ZH:
                    yc["participation_stage_zh"] = _YOUTH_STAGE_LABELS_ZH[stage]
                enriched_youth.append(yc)
            result["youth_national"] = enriched_youth

        if "overseas" in sections:
            result["overseas"] = copy.deepcopy(overseas_rows)

        if "stories" in sections:
            result["stories"] = person_stories

        if "social" in sections:
            from .social_workbench import project_social_for_person

            social_vis = "public_safe" if tier == "public" else "internal_full"
            result["social"] = project_social_for_person(
                uid,
                profiles=[row for row in self.social_profiles if record_visible_to_tier(row, tier)],
                posts=[row for row in self.social_posts if record_visible_to_tier(row, tier)],
                visibility=social_vis,
            )

        if "official_events" in sections:
            result["official_events"], result["official_event_gap_count"] = self.official_events.select(
                {"person_uid": uid}, tier, self._cutoff,
            )

        if "references" in sections:
            registration = [row["source_url"] for row in self.roster_ledger
                            if row.get("collector_registration") and row.get("person_uid") == uid
                            and row.get("source_url")]
            ref_sources = [person, bio, stats_rows, overseas_rows, youth_rows, person_stories, registration]
            result["references"] = _extract_https_urls(ref_sources)

        return _sanitize_value_for_tier(result, tier)

    # ------------------------------------------------------------------
    # Tool 4: get_club_roster
    # ------------------------------------------------------------------
    def tool_get_club_roster(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        tier = auth_context.effective_tier
        club_query = str(arguments.get("club") or "").strip()
        season = str(arguments.get("season") or "").strip()

        if not club_query:
            if len(self.organizations) == 1:
                only_org = self.organizations[0]
                club_query = str(
                    only_org.get("short_name")
                    or only_org.get("canonical_name")
                    or only_org.get("organization_id")
                    or ""
                ).strip()
            else:
                return {
                    "status": "CLUB_PARAMETER_REQUIRED",
                    "message": "多俱乐部数据集下请指定 club 参数（如 深圳、广东 或 organization_id）。",
                    "available_clubs": [
                        {
                            "organization_id": o.get("organization_id"),
                            "canonical_name": o.get("canonical_name"),
                            "short_name": o.get("short_name"),
                        }
                        for o in self.organizations
                    ],
                    "effective_tier": tier,
                }

        club_res = self.club_registry.resolve_search(club_query, season=season or None)
        if club_res.status == "AMBIGUOUS":
            self._safe_record_demand_miss(
                query=club_query,
                miss_reason="AMBIGUOUS_CLUB",
                query_type="get_club_roster",
            )
            return {
                "status": "AMBIGUOUS",
                "clarification_needed": True,
                "message": f"「{club_query}」对应多支 CBA 俱乐部，请明确指定具体球队。",
                "candidates": [c.to_dict() for c in club_res.candidates],
                "effective_tier": tier,
            }

        club_display, org_id, _ = self._resolve_club_info(club_query)

        # Use pre-built O(1) by_org_season index when (org_id, season) are known
        indexed_rows = self.by_org_season.get((org_id, season), ()) if (org_id and season) else None
        ledger_source = (
            [r for r in indexed_rows if r.get("_index_source") == "roster_ledger"]
            if indexed_rows is not None
            else self.roster_ledger
        )
        master_source = (
            [r for r in indexed_rows if r.get("_index_source") == "master_rows"]
            if indexed_rows is not None
            else self.master_rows
        )
        foreign_source = (
            [r for r in indexed_rows if r.get("_index_source") == "foreign_rows"]
            if indexed_rows is not None
            else self.foreign_rows
        )

        ledger_entries: List[Dict[str, Any]] = []
        for entry in ledger_source:
            if not record_visible_to_tier(entry, tier):
                continue
            if indexed_rows is None:
                if not self._club_matches(entry.get("club") or entry.get("organization_id"), club_query):
                    continue
                if season and str(entry.get("season") or "").strip() != season:
                    continue
            clean_entry = {k: v for k, v in entry.items() if k != "_index_source"}
            ledger_entries.append(copy.deepcopy(clean_entry))

        movement_ledger: Dict[str, List[Dict[str, Any]]] = {}
        contract_dist: Dict[str, int] = {}
        active_domestic: List[Dict[str, Any]] = []
        active_foreign: List[Dict[str, Any]] = []

        _INACTIVE_FOREIGN_STATUSES = {
            "CANCELLED", "CANCELED", "DELETED", "REVOKED", "UNREGISTERED",
            "WAIVED", "TRANSFERRED", "INACTIVE", "DEPARTED", "取消注册", "撤销注册",
        }
        inactive_foreign_ts_by_uid: Dict[str, str] = {}
        inactive_foreign_ts_by_name: Dict[str, str] = {}
        inactive_domestic_ts_by_uid: Dict[str, str] = {}
        inactive_domestic_ts_by_name: Dict[str, str] = {}

        def _entry_ts(row: Mapping[str, Any]) -> str:
            return str(row.get("effective_at") or row.get("published_at") or "").strip()

        def _entry_names(row: Mapping[str, Any]) -> List[str]:
            vals = []
            for nk in ("player_zh", "player_name", "canonical_name", "player_en", "player"):
                nv = str(row.get(nk) or "").strip().casefold()
                if nv and nv not in vals:
                    vals.append(nv)
            return vals

        for entry in ledger_entries:
            cat = str(entry.get("movement_category") or "UNKNOWN")
            movement_ledger.setdefault(cat, []).append(entry)
            reg_type = str(entry.get("registration_type") or "").strip().upper()
            raw_ctype = str(entry.get("contract_category") or entry.get("contract_type") or "").strip()
            ctype = raw_ctype or ("外援" if reg_type == "FOREIGN" else "UNKNOWN")
            if reg_type != "STAFF":
                contract_dist[ctype] = contract_dist.get(ctype, 0) + 1
            entry_statuses = {
                str(entry.get(k) or "").strip().upper()
                for k in ("status_code", "status", "registration_status", "registration_status_raw", "display_status")
            }
            is_inactive = bool(entry_statuses & _INACTIVE_FOREIGN_STATUSES)
            is_foreign = (ctype == "外援" or reg_type == "FOREIGN" or "FOREIGN" in cat.upper())
            if is_inactive:
                e_uid = str(entry.get("person_uid") or entry.get("player_uid") or "").strip()
                e_ts = _entry_ts(entry)
                uid_map = inactive_foreign_ts_by_uid if is_foreign else inactive_domestic_ts_by_uid
                name_map = inactive_foreign_ts_by_name if is_foreign else inactive_domestic_ts_by_name
                if e_uid and e_ts >= uid_map.get(e_uid, ""):
                    uid_map[e_uid] = e_ts
                for en in _entry_names(entry):
                    if e_ts >= name_map.get(en, ""):
                        name_map[en] = e_ts
            elif str(entry.get("status") or "").upper() == "ACTIVE" and reg_type != "STAFF":
                if is_foreign:
                    active_foreign.append(entry)
                else:
                    active_domestic.append(entry)

        def _superseded_by_inactive(row: Mapping[str, Any], uid_map: Mapping[str, str], name_map: Mapping[str, str]) -> bool:
            r_ts = _entry_ts(row)
            r_uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
            if r_uid and r_uid in uid_map:
                if not r_ts or uid_map[r_uid] >= r_ts:
                    return True
            for rn in _entry_names(row):
                if rn in name_map:
                    if not r_ts or name_map[rn] >= r_ts:
                        return True
            return False

        if inactive_foreign_ts_by_uid or inactive_foreign_ts_by_name:
            active_foreign = [
                r for r in active_foreign
                if not _superseded_by_inactive(r, inactive_foreign_ts_by_uid, inactive_foreign_ts_by_name)
            ]
        if inactive_domestic_ts_by_uid or inactive_domestic_ts_by_name:
            active_domestic = [
                r for r in active_domestic
                if not _superseded_by_inactive(r, inactive_domestic_ts_by_uid, inactive_domestic_ts_by_name)
            ]
        inactive_foreign_uids = set(inactive_foreign_ts_by_uid)
        inactive_foreign_names = set(inactive_foreign_ts_by_name)

        # Supplement from master_rows / foreign_rows (using pre-built index when available)
        if not active_domestic:
            for row in master_source:
                if row.get("is_current_active") is False:
                    continue
                if not record_visible_to_tier(row, tier):
                    continue
                if indexed_rows is None:
                    if not (
                        self._club_matches(row.get("organization_id"), club_query)
                        or self._club_matches(row.get("club") or row.get("club_official"), club_query)
                    ):
                        continue
                    if season and str(row.get("season") or "").strip() != season:
                        continue
                clean_row = {k: v for k, v in row.items() if k != "_index_source"}
                active_domestic.append(copy.deepcopy(clean_row))

        for frow in foreign_source:
            if not record_visible_to_tier(frow, tier):
                continue
            f_st_vals = {
                str(frow.get(k) or "").strip().upper()
                for k in ("status_code", "status", "registration_status", "registration_status_raw", "display_status")
            }
            if f_st_vals & _INACTIVE_FOREIGN_STATUSES:
                continue
            if indexed_rows is None:
                if not (
                    self._club_matches(frow.get("organization_id"), club_query)
                    or self._club_matches(frow.get("club") or frow.get("club_official"), club_query)
                ):
                    continue
                if season and str(frow.get("season") or "").strip() != season:
                    continue
            if _superseded_by_inactive(frow, inactive_foreign_ts_by_uid, inactive_foreign_ts_by_name):
                continue
            clean_frow = {k: v for k, v in frow.items() if k != "_index_source"}
            active_foreign.append(copy.deepcopy(clean_frow))

        # Deduplicate active_domestic & active_foreign: confirmed PERS-* UIDs never merge by name alone (INV-13 / F5)
        def _dedup_active_list(rows_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            seen_u: set[str] = set()
            seen_n: set[str] = set()
            out_list: List[Dict[str, Any]] = []
            ordered = sorted(
                rows_list,
                key=lambda r: (
                    1 if str(r.get("person_uid") or r.get("player_uid") or "").strip() else 0,
                    1 if r.get("is_current_active") is not False else 0,
                    0 if "PRE_REGISTERED" in str(r.get("registration_status") or "").upper() else 1,
                    1 if str(r.get("contract_category") or "").strip() else 0,
                ),
                reverse=True,
            )
            for r in ordered:
                ru = str(r.get("person_uid") or r.get("player_uid") or "").strip().casefold()
                rnames = _entry_names(r)
                if ru:
                    if ru in seen_u:
                        continue
                    seen_u.add(ru)
                else:
                    if any(rn in seen_n for rn in rnames):
                        continue
                for rn in rnames:
                    seen_n.add(rn)
                out_list.append(r)
            return out_list

        active_domestic = _dedup_active_list(active_domestic)
        active_foreign = _dedup_active_list(active_foreign)

        # 3-facet coaching staff view
        coaching_staff: Optional[Dict[str, Any]] = None
        clubs_facets = self.coach_role_facets.get("clubs") if isinstance(self.coach_role_facets, Mapping) else None
        if isinstance(clubs_facets, Mapping):
            for c_name, c_data in clubs_facets.items():
                if self._club_matches(c_name, club_query):
                    if isinstance(c_data, Mapping):
                        if not season or str(c_data.get("season") or "") in ("", season):
                            coaching_staff = copy.deepcopy(dict(c_data))
                            if season and isinstance(coaching_staff.get("staff"), list):
                                coaching_staff["staff"] = [row for row in coaching_staff["staff"]
                                                           if row.get("season") in (None, "", season)]
                            break

        # Translate raw English role & discrepancy enums to canonical Chinese for public tier
        if tier == "public" and isinstance(coaching_staff, dict) and isinstance(coaching_staff.get("staff"), list):
            for _st in coaching_staff["staff"]:
                if not isinstance(_st, dict):
                    continue
                for _rk in ("role", "league_listed_role", "club_appointed_role", "gameday_acting_role"):
                    if _rk in _st and _st[_rk] is not None:
                        _rv = str(_st[_rk]).strip()
                        if _rv.upper() == "OBSERVED_EMPTY":
                            _st[_rk] = "未见公开任命记录"
                        elif _rv:
                            _st[_rk] = display_role_zh(_rv)
                if _st.get("discrepancy_code"):
                    _zh_disc = display_discrepancy_zh(_st.get("discrepancy_code"))
                    _st["discrepancy_label_zh"] = _zh_disc
                    _st["discrepancy_code"] = _zh_disc

        freshness = (
            self.published_projection_view.get("freshness")
            or self.operational_checkpoint.get("freshness")
            or {
                "as_of": str(self.operational_checkpoint.get("observed_until") or ""),
                "is_stale": False,
                "notice_zh": f"数据观察截止至 {self.operational_checkpoint.get('observed_until') or '未知'}",
            }
        )
        proj_clubs = self.published_projection_view.get("club_cards_by_org")
        proj_club_md: Optional[str] = None
        if tier == "public" and self._cutoff is None and org_id and isinstance(proj_clubs, Mapping):
            entry_proj = proj_clubs.get(org_id)
            if isinstance(entry_proj, Mapping) and isinstance(entry_proj.get("markdown"), str):
                proj_club_md = entry_proj["markdown"]

        club_standings = [
            copy.deepcopy(sr)
            for sr in self.club_season_standings
            if isinstance(sr, Mapping)
            and (
                (org_id and str(sr.get("organization_id") or "").strip().upper() == org_id.upper())
                or self._club_matches(sr.get("canonical_club_name") or sr.get("club") or sr.get("club_name"), club_query)
            )
            and (not season or str(sr.get("season") or "").strip() == season)
        ]
        club_standings.sort(key=lambda x: str(x.get("season") or ""), reverse=True)
        honors_clubs = self.club_honors.get("clubs") if isinstance(self.club_honors, Mapping) else None
        club_honor_entry = (
            copy.deepcopy(honors_clubs.get(org_id))
            if isinstance(honors_clubs, Mapping) and org_id and isinstance(honors_clubs.get(org_id), Mapping)
            else None
        )

        from .game_analytics import compute_club_recent_form

        recent_form = compute_club_recent_form(
            org_id,
            season,
            getattr(self, "match_results", ()),
            [g for g in self.game_logs if stat_visible_to_tier(g, tier)],
            organizations=self.organizations,
        )

        result = {
            "club": club_display,
            "organization_id": org_id,
            "season": season or "ALL",
            "movement_ledger": movement_ledger,
            "ledger_entries": ledger_entries,
            "active_roster": {
                "domestic": active_domestic,
                "foreign": active_foreign,
            },
            "contract_distribution": contract_dist,
            "coaching_staff": coaching_staff,
            "standings": club_standings,
            "club_honors": club_honor_entry,
            "recent_form": recent_form,
            "ruleset_version": self._ruleset_version(season),
            "freshness": freshness,
            "effective_tier": tier,
        }
        if proj_club_md is not None:
            result["markdown"] = proj_club_md
        if club_res.correction_notice:
            result["correction_notice"] = club_res.correction_notice
        if org_id:
            event_filter = {"organization_id": org_id}
            if season:
                event_filter["season"] = season
            result["official_events"], result["official_event_gap_count"] = self.official_events.select(
                event_filter, tier, self._cutoff,
            )
        sanitized = _sanitize_value_for_tier(result, tier)
        if isinstance(sanitized, dict) and isinstance(sanitized.get("active_roster"), dict):
            sanitized["active_roster"] = _ActiveRosterDict(sanitized["active_roster"])
        return sanitized

    # ------------------------------------------------------------------
    # Tool 5: query_stats_and_games
    # ------------------------------------------------------------------
    def tool_query_stats_and_games(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        tier = auth_context.effective_tier
        mode = str(arguments.get("mode") or "").strip()
        if mode not in ("season_stats", "game_logs", "matches", "standings"):
            raise ValueError(f"Invalid mode: {mode!r}")

        applicable_domain = str(arguments.get("applicable_domain") or "").strip() or None
        active_on_date = str(arguments.get("active_on_date") or "").strip() or None

        from .evidence_search import extract_standing_fields, format_standing_brief

        visible_standings = [
            sr
            for sr in (getattr(self, "club_season_standings", ()) or ())
            if isinstance(sr, Mapping) and standings_visible_to_tier(sr, tier)
        ]

        standings_by_org_season: Dict[Tuple[str, str], Mapping[str, Any]] = {}
        for sr in visible_standings:
            oid_s = str(sr.get("organization_id") or "").strip().upper()
            sea_s = str(sr.get("season") or "").strip()
            if oid_s and sea_s:
                standings_by_org_season[(oid_s, sea_s)] = sr

        if mode == "standings":
            club_q = str(arguments.get("club") or "").strip()
            season_q = str(arguments.get("season") or "").strip()
            if not season_q and visible_standings:
                seasons_avail = sorted(
                    {str(sr.get("season") or "").strip() for sr in visible_standings if str(sr.get("season") or "").strip()}
                )
                if seasons_avail:
                    season_q = seasons_avail[-1]
            if not season_q:
                season_q = str(self.operational_checkpoint.get("target_season") or "").strip()

            standings_rows: List[Dict[str, Any]] = []
            for sr in visible_standings:
                sr_season = str(sr.get("season") or "").strip()
                if season_q and sr_season != season_q:
                    continue
                oid_s = str(sr.get("organization_id") or "").strip()
                org_rec = self.by_org_id.get(oid_s) if oid_s else None
                spec = self.club_registry.get_spec(oid_s) if oid_s else None
                fallback_name = (
                    (org_rec.get("short_name") or org_rec.get("canonical_name"))
                    if isinstance(org_rec, Mapping)
                    else None
                ) or (spec.short_name if spec is not None else None)
                t_name = str(
                    sr.get("season_team_name")
                    or sr.get("canonical_club_name")
                    or sr.get("club_name")
                    or sr.get("club")
                    or fallback_name
                    or oid_s
                ).strip()
                if club_q and not (
                    self._club_matches(oid_s, club_q) or self._club_matches(t_name, club_q)
                ):
                    continue
                wins_i, losses_i, rank_i, is_tied = extract_standing_fields(sr)
                win_rate_str: Optional[str] = None
                win_pct = 0.0
                if wins_i is not None and losses_i is not None and (wins_i + losses_i) > 0:
                    win_pct = wins_i / (wins_i + losses_i)
                    win_rate_str = f"{win_pct * 100:.1f}%"
                row_out: Dict[str, Any] = {
                    "organization_id": oid_s,
                    "team_name": t_name,
                    "season": sr_season,
                    "wins": wins_i,
                    "losses": losses_i,
                    "win_rate": win_rate_str,
                    "rank": rank_i,
                    "standing_brief": format_standing_brief(sr),
                    "playoff_finish": sr.get("playoff_finish"),
                    "_win_pct": win_pct,
                }
                if is_tied:
                    row_out["rank_is_tied"] = True
                standings_rows.append(row_out)

            standings_rows.sort(
                key=lambda r: (
                    r["rank"] is None,
                    r["rank"] if r["rank"] is not None else 999999,
                    -r["_win_pct"],
                    -(r["wins"] if r["wins"] is not None else -1),
                    str(r["organization_id"] or ""),
                )
            )
            for r in standings_rows:
                r.pop("_win_pct", None)

            res_s = {
                "status": "FOUND" if standings_rows else "NOT_FOUND",
                "mode": "standings",
                "season": season_q,
                "count": len(standings_rows),
                "standings": standings_rows,
                "records": standings_rows,
                "effective_tier": tier,
            }
            return _sanitize_value_for_tier(res_s, tier)

        if mode == "matches":
            club_q = str(arguments.get("club") or "").strip()
            season_q = str(arguments.get("season") or "").strip()
            match_type_q = str(arguments.get("match_type") or "").strip()
            status_q = str(arguments.get("status") or "").strip().upper()
            date_from = str(arguments.get("date_from") or "").strip()
            date_to = str(arguments.get("date_to") or "").strip()
            limit = arguments.get("limit")
            visible_logs = [g for g in self.game_logs if stat_visible_to_tier(g, tier)]
            matched: List[Dict[str, Any]] = []
            for mr in getattr(self, "match_results", ()) or ():
                if not isinstance(mr, Mapping):
                    continue
                if not stat_visible_to_tier(mr, tier):
                    continue
                if season_q and str(mr.get("season") or "").strip() != season_q:
                    continue
                if match_type_q and str(mr.get("match_type") or "").strip() != match_type_q:
                    continue
                if status_q and str(mr.get("status") or "").strip().upper() != status_q:
                    continue
                gdate = str(mr.get("game_date") or "").strip()
                if date_from and gdate < date_from:
                    continue
                if date_to and gdate > date_to:
                    continue
                if club_q:
                    home_match = self._club_matches(mr.get("home_org_id") or mr.get("home_team"), club_q) or self._club_matches(mr.get("home_team"), club_q)
                    away_match = self._club_matches(mr.get("away_org_id") or mr.get("away_team"), club_q) or self._club_matches(mr.get("away_team"), club_q)
                    if not (home_match or away_match):
                        continue
                row_copy = copy.deepcopy(dict(mr)) if tier_allows_internal(tier) else project_public_stat_row(mr)
                if str(row_copy.get("status") or "").strip().upper() == "FINAL":
                    from .game_stats import compute_match_key_players, normalize_quarter_scores
                    row_copy["key_players"] = compute_match_key_players(
                        row_copy, visible_logs, organizations=self.organizations,
                    )
                    norm_qs, qs_status = normalize_quarter_scores(
                        row_copy.get("quarter_scores"),
                        home_score=row_copy.get("home_score"),
                        away_score=row_copy.get("away_score"),
                    )
                    row_copy["quarter_scores"] = norm_qs
                    row_copy["quarter_scores_status"] = qs_status
                else:
                    row_copy["quarter_scores"] = None
                m_sea = str(row_copy.get("season") or "").strip()
                h_oid = str(row_copy.get("home_org_id") or "").strip().upper()
                a_oid = str(row_copy.get("away_org_id") or "").strip().upper()
                row_copy["home_standing_brief"] = format_standing_brief(
                    standings_by_org_season.get((h_oid, m_sea))
                ) if h_oid else None
                row_copy["away_standing_brief"] = format_standing_brief(
                    standings_by_org_season.get((a_oid, m_sea))
                ) if a_oid else None
                row_copy["evidence_grade"] = "A"
                row_copy["source_badge"] = "[A·CBA官方数据]"
                row_copy["epistemic_status"] = "CANONICAL_FACT"
                matched.append(row_copy)
            matched.sort(
                key=lambda r: (str(r.get("game_date") or ""), str(r.get("game_id") or "")),
                reverse=(status_q != "SCHEDULED"),
            )
            if isinstance(limit, int) and limit > 0:
                matched = matched[:limit]
            res_m = {
                "status": "FOUND" if matched else "NOT_FOUND",
                "mode": "matches",
                "count": len(matched),
                "matches": matched,
                "records": matched,
                "effective_tier": tier,
            }
            return _sanitize_value_for_tier(res_m, tier)

        person_uid = str(arguments.get("person_uid") or "").strip()
        name = str(arguments.get("name") or "").strip()
        if not person_uid and name:
            person, unresolved = self._resolve_single_person(person_uid=None, name=name)
            if person is not None:
                person_uid = str(person["person_uid"])
            elif unresolved is not None and unresolved["status"] == "AMBIGUOUS":
                return {**unresolved, "rows": [], "count": 0}

        season = str(arguments.get("season") or "").strip()
        match_type = str(arguments.get("match_type") or "").strip()
        club = str(arguments.get("club") or "").strip()
        limit = arguments.get("limit")

        if mode == "season_stats":
            rows: List[Dict[str, Any]] = []
            for s in self.season_stats:
                if not stat_visible_to_tier(s, tier):
                    continue
                if person_uid and str(s.get("person_uid") or "") != person_uid:
                    continue
                if not person_uid and name and _normalize_text(name) not in _normalize_text(s.get("player_name")):
                    continue
                if season and str(s.get("season") or "").strip() != season:
                    continue
                if match_type and str(s.get("match_type") or "").strip() != match_type:
                    continue
                if club and not self._club_matches(s.get("club"), club):
                    continue
                rows.append(copy.deepcopy(s) if tier_allows_internal(tier) else project_public_stat_row(s))

            sort_by = str(arguments.get("sort_by") or "season")
            if sort_by == "season":
                rows.sort(key=lambda r: str(r.get("season") or ""), reverse=True)
            if isinstance(limit, int) and limit > 0:
                rows = rows[:limit]

            modes = {str(r.get("career_coverage_mode") or "") for r in rows if r.get("career_coverage_mode")}
            if not rows:
                coverage_mode = "NO_STATS_OBSERVED"
            elif modes == {"FULL_CBA_CAREER"}:
                coverage_mode = "FULL_CBA_CAREER"
            else:
                coverage_mode = "PARTIAL_SEASONS_OBSERVED"

            total_games = sum(int(r.get("games_played") or 0) for r in rows)
            if total_games > 0:
                weighted_ppg = round(
                    sum(float(r.get("points_per_game") or 0.0) * int(r.get("games_played") or 0) for r in rows)
                    / total_games,
                    2,
                )
                weighted_rpg = round(
                    sum(float(r.get("rebounds_per_game") or 0.0) * int(r.get("games_played") or 0) for r in rows)
                    / total_games,
                    2,
                )
                weighted_apg = round(
                    sum(float(r.get("assists_per_game") or 0.0) * int(r.get("games_played") or 0) for r in rows)
                    / total_games,
                    2,
                )
            else:
                weighted_ppg = weighted_rpg = weighted_apg = None

            result = {
                "status": "FOUND" if rows else "NOT_FOUND",
                "mode": "season_stats",
                "career_coverage_mode": coverage_mode,
                "count": len(rows),
                "rows": rows,
                "records": rows,
                "aggregate": {
                    "total_games_played": total_games,
                    "weighted_points_per_game": weighted_ppg,
                    "weighted_rebounds_per_game": weighted_rpg,
                    "weighted_assists_per_game": weighted_apg,
                },
                "effective_tier": tier,
                "ruleset_version": self._ruleset_version(season),
            }
            if applicable_domain or active_on_date:
                from .phase2_guardrails import filter_policies_by_domain_and_date

                result["policies"] = filter_policies_by_domain_and_date(
                    self.rulesets,
                    applicable_domain=applicable_domain,
                    active_on_date=active_on_date,
                )
            return _sanitize_value_for_tier(result, tier)

        # mode == "game_logs"
        is_public_tier = not tier_allows_internal(tier) and tier == "public"
        opponent = str(arguments.get("opponent") or "").strip()
        date_from = str(arguments.get("date_from") or "").strip()
        date_to = str(arguments.get("date_to") or "").strip()
        min_points = arguments.get("min_points")
        min_rebounds = arguments.get("min_rebounds")
        min_assists = arguments.get("min_assists")
        sort_by = str(arguments.get("sort_by") or "game_date")

        games: List[Dict[str, Any]] = []
        for g in self.game_logs:
            if not stat_visible_to_tier(g, tier):
                continue
            if person_uid and str(g.get("person_uid") or "") != person_uid:
                continue
            if not person_uid and name and _normalize_text(name) not in _normalize_text(g.get("player_name")):
                continue
            if season and str(g.get("season") or "").strip() != season:
                continue
            if match_type and str(g.get("match_type") or "").strip() != match_type:
                continue
            if club and not self._club_matches(g.get("club"), club):
                continue

            if not is_public_tier:
                if opponent and _normalize_text(opponent) not in _normalize_text(g.get("opponent")):
                    continue
                gdate = str(g.get("game_date") or "")
                if date_from and gdate < date_from:
                    continue
                if date_to and gdate > date_to:
                    continue
                if min_points is not None and float(g.get("points") or 0) < float(min_points):
                    continue
                if min_rebounds is not None and float(g.get("rebounds") or 0) < float(min_rebounds):
                    continue
                if min_assists is not None and float(g.get("assists") or 0) < float(min_assists):
                    continue

            games.append(copy.deepcopy(g) if tier_allows_internal(tier) else project_public_stat_row(g))

        if sort_by in ("points", "rebounds", "assists"):
            games.sort(key=lambda r: float(r.get(sort_by) or 0.0), reverse=True)
        else:
            games.sort(key=lambda r: str(r.get("game_date") or ""), reverse=True)

        if is_public_tier:
            eff_limit = min(int(limit) if isinstance(limit, int) and limit > 0 else DEFAULT_PUBLIC_GAME_LOGS_CAP, DEFAULT_PUBLIC_GAME_LOGS_CAP)
            games = games[:eff_limit]
        elif isinstance(limit, int) and limit > 0:
            games = games[:limit]

        result = {
            "status": "FOUND" if games else "NOT_FOUND",
            "mode": "game_logs",
            "count": len(games),
            "games": games,
            "records": games,
            "public_capped": is_public_tier,
            "effective_tier": tier,
        }
        return _sanitize_value_for_tier(result, tier)

    # ------------------------------------------------------------------
    # Tool 6: verify_statement
    # ------------------------------------------------------------------
    def _known_club_names(self) -> List[Tuple[str, str]]:
        """Return list of (alias_or_name, canonical_display) sorted longest-first."""
        pairs: List[Tuple[str, str]] = []
        seen: Set[str] = set()
        for org in self.organizations:
            display = str(org.get("short_name") or org.get("canonical_name") or "")
            for n in [org.get("canonical_name"), org.get("short_name"), *(org.get("aliases") or ())]:
                if isinstance(n, str) and n.strip() and n.strip() not in seen:
                    seen.add(n.strip())
                    pairs.append((n.strip(), display))
        for p in self.persons:
            for key in ("primary_club", "current_club"):
                val = str(p.get(key) or "").strip()
                if val and val not in seen:
                    seen.add(val)
                    pairs.append((val, val))
        for r in self.master_rows:
            val = str(r.get("club") or "").strip()
            if val and val not in seen:
                seen.add(val)
                pairs.append((val, val))
        pairs.sort(key=lambda item: len(item[0]), reverse=True)
        return pairs

    def _find_person_in_sentence(
        self,
        sentence: str,
        person_hint: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        if person_hint:
            p, _ = self._resolve_single_person(
                person_uid=person_hint if person_hint in self._person_by_uid else None,
                name=None if person_hint in self._person_by_uid else person_hint,
            )
            if p is not None:
                return p
        for p in self.persons:
            cname = str(p.get("canonical_name") or "").strip()
            if cname and cname in sentence:
                return p
            for alias in p.get("aliases") or ():
                a = str(alias or "").strip()
                if a and len(a) >= 2 and a in sentence:
                    return p
        return None

    def _verify_single_sentence(
        self,
        sentence: str,
        *,
        person_hint: Optional[str],
        club_hint: Optional[str],
        season_hint: Optional[str],
        tier: str,
    ) -> Dict[str, Any]:
        allow_quotes = tier_allows_quote_spans(tier)
        season_match = _SEASON_RE.search(sentence)
        season = season_match.group(0) if season_match else (season_hint or "")

        subject = self._find_person_in_sentence(sentence, person_hint)
        filters = {"person_uid": subject["person_uid"]} if subject is not None else {}
        if not filters and club_hint:
            clubs = [
                org["organization_id"] for org in self.organizations
                if org.get("organization_id") and any(
                    self._club_matches(org.get(field), club_hint)
                    for field in ("organization_id", "short_name", "canonical_name")
                )
            ]
            if len(clubs) == 1:
                filters["organization_id"] = clubs[0]
        if filters:
            if season:
                filters["season"] = season
            notices, _ = self.official_events.select(filters, tier, self._cutoff)
            if subject is None:
                notices = [row for row in notices if not row.get("person_uids")]
            normalized = sentence.strip().rstrip("。！？")
            match = next((row for row in notices if normalized == row["summary"].strip().rstrip("。！？")), None)
            if match is not None:
                peers = [
                    row for row in notices if row["event_domain"] == match["event_domain"]
                    and row["occurred_date"] == match["occurred_date"]
                    and row["organization_ids"] == match["organization_ids"]
                ]
                disputed = any(
                    row.get("details") != match.get("details")
                    or row["summary"].strip().rstrip("。！？") != normalized
                    for row in peers
                )
                return {
                    "sentence": sentence, "verdict": "MULTI_SOURCE_DISCREPANCY" if disputed else "VERIFIED_MATCH",
                    "citations": list(dict.fromkeys(row["source_url"] for row in peers)),
                }

        # 1) Check 3-facet coaching staff (coach_role_facets.json)
        if any(kw in sentence for kw in ("主教练", "主帅", "执教", "教练")):
            clubs_facets = (
                self.coach_role_facets.get("clubs")
                if isinstance(self.coach_role_facets, Mapping)
                else None
            )
            if isinstance(clubs_facets, Mapping):
                for c_name, c_data in clubs_facets.items():
                    if not isinstance(c_data, Mapping):
                        continue
                    if (club_hint and self._club_matches(c_name, club_hint)) or (c_name in sentence) or any(
                        al in sentence for al in self._club_aliases_for(c_name) if len(al) >= 2
                    ):
                        reg = c_data.get("official_registered_head_coach") or {}
                        ann = c_data.get("club_announced_head_coach") or {}
                        act = c_data.get("acting_or_on_court_head_coach") or {}
                        reg_name = str(reg.get("name") or "").strip()
                        act_name = str(act.get("name") or "").strip()
                        cites = _extract_https_urls(c_data)

                        if act_name and act_name in sentence and reg_name and act_name != reg_name:
                            return {
                                "sentence": sentence,
                                "verdict": "MULTI_SOURCE_DISCREPANCY",
                                "reason": str(
                                    c_data.get("discrepancy_note")
                                    or f"官方注册主教练为{reg_name}，而{act_name}为临场执行主教练。"
                                ),
                                "citations": cites,
                            }
                        if reg_name and reg_name in sentence:
                            return {
                                "sentence": sentence,
                                "verdict": "VERIFIED_MATCH",
                                "reason": f"官方注册主教练确为{reg_name}。",
                                "citations": cites,
                            }

        # 2) Resolve person for registration / stories / youth / overseas checks
        person = self._find_person_in_sentence(sentence, person_hint)
        if person is not None:
            uid = str(person["person_uid"])

            # 2a) Club affiliation check (MASTER.csv, roster_ledger, role_tenures)
            mentioned_clubs: List[str] = []
            for alias, canonical_disp in self._known_club_names():
                if alias in sentence and canonical_disp not in mentioned_clubs:
                    mentioned_clubs.append(canonical_disp)

            if mentioned_clubs and any(
                kw in sentence for kw in ("效力", "注册", "加盟", "所属", "赛季", "队", "俱乐部")
            ):
                canonical_clubs: Set[str] = set()
                cites: List[str] = []
                for row in self.master_rows:
                    if str(row.get("person_uid") or "") == uid:
                        if not season or str(row.get("season") or "") == season:
                            canonical_clubs.add(str(row.get("club") or ""))
                for entry in self.roster_ledger:
                    if str(entry.get("person_uid") or "") == uid:
                        if not season or str(entry.get("season") or "") == season:
                            canonical_clubs.add(str(entry.get("club") or ""))
                for tenure in person.get("role_tenures") or ():
                    if isinstance(tenure, Mapping):
                        canonical_clubs.add(str(tenure.get("organization_name") or ""))
                        cites.extend(_extract_https_urls(tenure))
                if not canonical_clubs and person.get("current_club"):
                    canonical_clubs.add(str(person["current_club"]))

                canonical_clubs.discard("")
                if canonical_clubs:
                    matched_any = any(
                        any(self._club_matches(cc, mc) for cc in canonical_clubs)
                        for mc in mentioned_clubs
                    )
                    if matched_any:
                        return {
                            "sentence": sentence,
                            "verdict": "VERIFIED_MATCH",
                            "reason": f"与权威注册/档案记录一致（{', '.join(sorted(canonical_clubs))}）。",
                            "citations": cites,
                        }
                    return {
                        "sentence": sentence,
                        "verdict": "CONTRADICTS_CANONICAL_DATA",
                        "reason": (
                            f"陈述提及 {', '.join(mentioned_clubs)}，但权威记录显示为 "
                            f"{', '.join(sorted(canonical_clubs))}。"
                        ),
                        "citations": cites,
                    }

            # 2b) Youth national tenure check
            youth_rows = [y for y in self.youth_tenures if str(y.get("person_uid") or "") == uid]
            for y in youth_rows:
                comp = str(y.get("competition_or_program") or "")
                stage = str(y.get("participation_stage") or "")
                stage_zh = _YOUTH_STAGE_LABELS_ZH.get(stage, "")
                if comp and (comp in sentence or (stage_zh and stage_zh in sentence)):
                    return {
                        "sentence": sentence,
                        "verdict": "VERIFIED_MATCH",
                        "reason": f"与国字号/青年赛事记录一致（{comp}：{stage_zh or stage}）。",
                        "citations": _extract_https_urls(y),
                    }

            # 2c) Overseas tenure check
            overseas_rows = [
                o for o in self.overseas_tenures
                if str(o.get("person_uid") or "") == uid
                and (
                    tier_allows_internal(tier)
                    or (
                        o.get("rights_verified") is not False
                        and o.get("rights_tier") == "D01_FACTUAL_INDEX_ONLY"
                        and any(
                            isinstance(r, Mapping)
                            and bool(r.get("raw_sha256"))
                            and r.get("evidence_verification") != "UNVERIFIED_MISSING_RAW_SHA256"
                            for r in (
                                list(o.get("evidence_refs") or [])
                                + ([o["evidence_ref"]] if isinstance(o.get("evidence_ref"), Mapping) else [])
                            )
                        )
                    )
                )
            ]
            for o in overseas_rows:
                org_name = str(o.get("organization_name") or "")
                league = str(o.get("league_name") or "")
                if (org_name and org_name in sentence) or (league and league in sentence):
                    return {
                        "sentence": sentence,
                        "verdict": "VERIFIED_MATCH",
                        "reason": f"与 D-01 海外经历事实索引一致（{league} / {org_name}）。",
                        "citations": _extract_https_urls(o),
                    }

            # 2d) StoryRecord check (with tier-controlled quote_anchors)
            for s in self.stories:
                parts = s.get("participants") or []
                if not any(isinstance(pt, Mapping) and str(pt.get("person_uid") or "") == uid for pt in parts):
                    continue
                pub_allowed = (
                    isinstance(s.get("visibility_policy"), Mapping)
                    and s["visibility_policy"].get("public_export_allowed") is True
                )
                if not tier_allows_internal(tier) and not pub_allowed:
                    continue

                corpus_parts = [
                    str(s.get("title") or ""),
                    str(s.get("organization_summary") or ""),
                ]
                for pt in parts:
                    if isinstance(pt, Mapping):
                        corpus_parts.append(str(pt.get("public_perspective_summary") or ""))
                corpus = " ".join(corpus_parts)

                # Compute CJK 2-gram overlap between sentence and story summary
                sent_clean = re.sub(r"\s+", "", sentence)
                corp_clean = re.sub(r"\s+", "", corpus)
                if len(sent_clean) >= 4:
                    sent_grams = {sent_clean[i : i + 2] for i in range(len(sent_clean) - 1)}
                    corp_grams = {corp_clean[i : i + 2] for i in range(len(corp_clean) - 1)}
                    overlap = len(sent_grams & corp_grams) / max(1, len(sent_grams))
                    if overlap >= 0.45:
                        claim_out: Dict[str, Any] = {
                            "sentence": sentence,
                            "verdict": "VERIFIED_MATCH",
                            "reason": f"与归档报道《{s.get('title') or ''}》一致。",
                            "citations": _extract_https_urls(s.get("canonical_source")),
                        }
                        if allow_quotes and s.get("quote_anchors"):
                            claim_out["quote_anchors"] = copy.deepcopy(s["quote_anchors"])
                        return claim_out

            # 2e) Social post self-claim check (SELF_CLAIM_MATCH)
            for sp in self.social_posts:
                if str(sp.get("person_uid") or "") != uid:
                    continue
                if str(sp.get("status") or "ACTIVE").upper() == "WITHDRAWN":
                    continue
                ep_kind = str(sp.get("epistemic_source_kind") or "").upper()
                if ep_kind == "DERIVED_TRANSCRIPT" and not sp.get("transcript_human_confirmed"):
                    if tier == "public":
                        continue
                sp_text = str(sp.get("summary_or_quote") or "")
                sent_clean = re.sub(r"\s+", "", sentence)
                sp_clean = re.sub(r"\s+", "", sp_text)
                if len(sent_clean) >= 4 and len(sp_clean) >= 4:
                    sent_grams = {sent_clean[i : i + 2] for i in range(len(sent_clean) - 1)}
                    sp_grams = {sp_clean[i : i + 2] for i in range(len(sp_clean) - 1)}
                    overlap = len(sent_grams & sp_grams) / max(1, len(sent_grams))
                    if overlap >= 0.35:
                        cat = str(sp.get("topic_category") or "").upper()
                        if self.demand_ledger_path is not None and cat in (
                            "INJURY_RECOVERY",
                            "SIGNING_DEPARTURE_NOTE",
                        ):
                            from .demand_ledger import record_demand_miss

                            record_demand_miss(
                                self.demand_ledger_path,
                                query_key=f"{person.get('canonical_name', '')}:{cat}",
                                miss_reason="SOCIAL_EARLY_SIGNAL_UNCONFIRMED_OFFICIALLY",
                                signal_kind=cat,
                            )
                        return {
                            "sentence": sentence,
                            "verdict": "SELF_CLAIM_MATCH",
                            "reason": "该说法与当事人在核验社媒发布的个人动态一致（SELF_STATEMENT），但尚无 CBA 官方或俱乐部公告确认，引用时须注明系本人社媒表态。",
                            "citations": [str(sp.get("clean_post_url") or "")],
                        }

        # 3) Fallback: no canonical basis
        return {
            "sentence": sentence,
            "verdict": "UNVERIFIED_NO_BASIS",
            "reason": "知识库当前快照中无支持或反驳该陈述的权威证据。",
            "citations": [],
        }

    def tool_verify_statement(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        tier = auth_context.effective_tier
        statement = str(arguments.get("statement") or "").strip()
        if not statement:
            raise ValueError("Missing required argument: statement")

        person_hint = str(arguments.get("person_hint") or "").strip() or None
        club_hint = str(arguments.get("club_hint") or "").strip() or None
        season_hint = str(arguments.get("season") or "").strip() or None

        raw_sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(statement) if s.strip()]
        if not raw_sentences:
            raw_sentences = [statement]

        claims = [
            self._verify_single_sentence(
                sent,
                person_hint=person_hint,
                club_hint=club_hint,
                season_hint=season_hint,
                tier=tier,
            )
            for sent in raw_sentences
        ]

        verdicts = [c["verdict"] for c in claims]
        if "CONTRADICTS_CANONICAL_DATA" in verdicts:
            overall = "CONTRADICTS_CANONICAL_DATA"
        elif "MULTI_SOURCE_DISCREPANCY" in verdicts:
            overall = "MULTI_SOURCE_DISCREPANCY"
        elif all(v == "VERIFIED_MATCH" for v in verdicts):
            overall = "VERIFIED_MATCH"
        elif "SELF_CLAIM_MATCH" in verdicts:
            overall = "SELF_CLAIM_MATCH"
        else:
            overall = "UNVERIFIED_NO_BASIS"

        result = {
            "statement": statement,
            "verdict": overall,
            "claims": claims,
            "effective_tier": tier,
        }
        return _sanitize_value_for_tier(result, tier)

    # ------------------------------------------------------------------
    # Unified Dispatcher
    # ------------------------------------------------------------------
    def _historical_view(self, cutoff: HistoricalCutoff, tool: str, args: Mapping, tier: str) -> tuple["KnowledgeDataset", int]:
        view = copy.copy(self)
        view._cutoff = cutoff
        view.demand_ledger_path = None
        view.published_projection_view = {}
        gaps = 0

        person_uid = args.get("person_uid") or args.get("person_hint")
        person_name = _normalize_text(args.get("name"))
        club = args.get("club") or args.get("club_hint")
        season = args.get("season") or args.get("season_hint")
        mode = args.get("mode", "season_stats")
        sections = args.get("sections", _ALL_DOSSIER_SECTIONS)
        relevant = {
            "get_person_dossier": {"persons"},
            "get_club_roster": {"organizations", "roster_ledger", "registration_time_slices", "master_rows", "club_contexts"},
            "query_stats_and_games": (
                {"season_stats"}
                if mode == "season_stats"
                else (
                    {"match_results", "club_season_standings"}
                    if mode == "matches"
                    else (
                        {"club_season_standings"}
                        if mode == "standings"
                        else {"game_logs"}
                    )
                )
            ),
            "verify_statement": set(),
        }[tool]
        if tool == "get_person_dossier":
            section_sources = {
                "summary": ("role_tenures",), "bio": ("bio_profiles",),
                "career_stats": ("season_stats",), "recent_games": ("game_logs",),
                "stories": ("stories",), "overseas": ("overseas_tenures",), "youth_national": ("youth_tenures",),
                "social": ("social_profiles", "social_posts"),
                "references": ("bio_profiles", "season_stats", "overseas_tenures", "youth_tenures", "stories"),
            }
            relevant.update(source for section in sections for source in section_sources.get(str(section), ()))

        def visible(row: Mapping) -> bool:
            visibility = row.get("visibility")
            return (
                visibility in (None, "public_safe")
                or (visibility == "club_media" and tier != "public")
                or (visibility == "internal_full" and tier_allows_internal(tier))
            )

        def allows_gap(row: Mapping, source: str) -> bool:
            if source not in relevant:
                return False
            if source in ("stories", "social_profiles", "social_posts") and not tier_allows_internal(tier):
                policy = row.get("visibility_policy")
                if source != "stories" or not isinstance(policy, Mapping) or policy.get("public_export_allowed") is not True:
                    return False
            if person_uid and row.get("person_uid") != person_uid:
                if source != "stories" or not any(
                    isinstance(subject, Mapping) and subject.get("person_uid") == person_uid
                    for subject in row.get("participants") or ()
                ):
                    return False
            if person_name:
                names = (row.get("player_name"), row.get("canonical_name"), row.get("name"))
                if person_name not in {_normalize_text(name) for name in names}:
                    return False
            if club and not any(self._club_matches(row.get(key), club) for key in (
                "club", "organization_id", "club_id", "short_name", "canonical_name",
            )):
                return False
            if season and row.get("season") != season and source not in ("organizations", "club_contexts"):
                return False
            return (
                source == "club_season_standings"
                or not args.get("match_type")
                or row.get("match_type") == args["match_type"]
            )

        def available(rows: Iterable[dict], source: str = "") -> list[dict]:
            nonlocal gaps
            kept = []
            for row in rows:
                if not visible(row):
                    continue
                instant = row.get("known_time")
                if cutoff.includes(instant):
                    kept.append(row)
                elif known_instant(instant) is None and allows_gap(row, source):
                    gaps += 1
            return kept

        for attribute in (
            "organizations", "master_rows", "stories", "roster_ledger", "registration_time_slices",
            "overseas_tenures", "youth_tenures", "social_profiles", "social_posts",
        ):
            setattr(view, attribute, available(getattr(self, attribute), attribute))
        view.canonical_facts = [
            f for f in self.canonical_facts
            if cutoff.includes(f.get("known_time") or f.get("published_at"))
            and cutoff.includes(f.get("effective_at") or f.get("published_at"))
            and (
                tier_allows_internal(tier)
                or (f.get("public_export_allowed") is True and f.get("visibility") == "public_safe")
            )
        ]
        fact_uids_at_cutoff = {
            str(f.get("person_uid") or "") for f in view.canonical_facts if f.get("person_uid")
        }
        # Re-resolve each entity's effective state at `cutoff` (reconstructing pre-cancellation active rosters)
        grouped_at_cutoff: Dict[tuple, List[Dict[str, Any]]] = {}
        for f in view.canonical_facts:
            k = (
                f.get("organization_id"),
                f.get("season"),
                f.get("role") or "PLAYER",
                f.get("registration_type") or "DOMESTIC",
                f.get("person_uid"),
            )
            grouped_at_cutoff.setdefault(k, []).append(f)

        cancelled_keys_at_cutoff: set[tuple] = set()
        reconstructed_active_rows: List[Dict[str, Any]] = []
        orgs_by_oid = {
            str(o.get("organization_id") or ""): o
            for o in self.organizations
            if isinstance(o, Mapping) and o.get("organization_id")
        }
        for k, f_list in grouped_at_cutoff.items():
            max_eff = max(
                (str(f.get("effective_at") or ""), str(f.get("published_at") or ""))
                for f in f_list
            )
            latest_list = [
                f for f in f_list
                if (str(f.get("effective_at") or ""), str(f.get("published_at") or "")) == max_eff
            ]
            if len(latest_list) > 1:
                from .canonical_projection import resolve_atomic_contract_rows

                flat_cands = [
                    {**f, **(f.get("contract") if isinstance(f.get("contract"), Mapping) else {})}
                    for f in latest_list
                ]
                win_row, _, _ = resolve_atomic_contract_rows(flat_cands)
                winner_f = {
                    **win_row,
                    "contract": {
                        "contract_category": win_row.get("contract_category"),
                        "contract_expires_on": win_row.get("contract_expires_on"),
                        "contract_term_raw": win_row.get("contract_term_raw"),
                        "registration_stage": win_row.get("registration_stage"),
                        "registration_method": win_row.get("registration_method"),
                        "former_club_raw": win_row.get("former_club_raw"),
                    },
                }
            else:
                winner_f = latest_list[0]
            st_code = str(winner_f.get("status_code") or "").upper()
            vt_k = winner_f.get("valid_to")
            is_expired_at_cutoff = bool(vt_k and cutoff.includes(vt_k))
            oid_k, season_k, role_k, kind_k, uid_k = k
            if st_code in {"CANCELLED", "CANCELED", "DELETED"} or is_expired_at_cutoff:
                cancelled_keys_at_cutoff.add((oid_k, season_k, uid_k))
            elif st_code in {"REGISTERED", "ACTIVE", "PRE_REGISTERED"} and kind_k == "DOMESTIC":
                c_map = winner_f.get("contract") if isinstance(winner_f.get("contract"), Mapping) else {}
                org_obj = orgs_by_oid.get(str(oid_k or ""), {})
                club_label = str(org_obj.get("canonical_name") or org_obj.get("short_name") or oid_k or "")
                reconstructed_active_rows.append(
                    {
                        "person_uid": uid_k,
                        "player_uid": uid_k,
                        "player": winner_f.get("canonical_name"),
                        "player_name": winner_f.get("canonical_name"),
                        "canonical_name": winner_f.get("canonical_name"),
                        "organization_id": oid_k,
                        "club": club_label,
                        "club_official": club_label,
                        "organization_name": club_label,
                        "season": season_k,
                        "role": role_k,
                        "registration_type": kind_k,
                        "status_code": st_code,
                        "display_status": winner_f.get("display_status"),
                        "registration_status": winner_f.get("display_status"),
                        "contract_category": c_map.get("contract_category"),
                        "contract_expires_on": c_map.get("contract_expires_on"),
                        "contract_term_raw": c_map.get("contract_term_raw"),
                        "registration_stage": c_map.get("registration_stage"),
                        "registration_method": c_map.get("registration_method"),
                        "former_club_raw": c_map.get("former_club_raw"),
                        "effective_at": winner_f.get("effective_at"),
                        "published_at": winner_f.get("published_at"),
                        "known_time": winner_f.get("known_time"),
                        "visibility": winner_f.get("visibility"),
                    }
                )

        if cancelled_keys_at_cutoff or reconstructed_active_rows:
            reconstructed_keys = {
                (r.get("organization_id"), r.get("season"), r.get("person_uid"))
                for r in reconstructed_active_rows
            }
            kept_master = [
                m for m in view.master_rows
                if (m.get("organization_id"), m.get("season"), m.get("person_uid") or m.get("player_uid"))
                not in (cancelled_keys_at_cutoff | reconstructed_keys)
            ]
            view.master_rows = kept_master + reconstructed_active_rows
            if cancelled_keys_at_cutoff:
                view.roster_ledger = [
                    r for r in view.roster_ledger
                    if (r.get("organization_id"), r.get("season"), r.get("person_uid") or r.get("player_uid"))
                    not in cancelled_keys_at_cutoff
                ]
        avail_persons = available(self.persons, "persons")
        avail_uids = {str(p.get("person_uid") or "") for p in avail_persons}
        for p in self.persons:
            puid = str(p.get("person_uid") or "")
            if puid and puid in fact_uids_at_cutoff and puid not in avail_uids:
                avail_persons.append(p)
                avail_uids.add(puid)
        view.persons = [
            {**person, "role_tenures": available(
                ({**row, "person_uid": person.get("person_uid")} for row in person.get("role_tenures") or ()
                 if isinstance(row, Mapping)),
                "role_tenures",
             ),
             "aliases": [
                 name for alias in person.get("aliases") or ()
                 for name in ([alias] if isinstance(alias, str) else
                              [alias.get("alias")] if isinstance(alias, Mapping)
                              and cutoff.includes(alias.get("known_time")) else [])
                 if isinstance(name, str)
             ], "current_club": None, "primary_club": None}
            for person in avail_persons
        ]
        view._person_by_uid = {person["person_uid"]: person for person in view.persons if person.get("person_uid")}
        view.bio_profiles = {
            row["person_uid"]: row for row in available(
                ({**bio, "person_uid": uid} for uid, bio in self.bio_profiles.items()), "bio_profiles",
            )
        }
        view.coach_role_facets = self.coach_role_facets if cutoff.includes(self.coach_role_facets.get("known_time")) else {}
        view.club_contexts = {
            oid: context for oid, context in self.club_contexts.items()
            if available([{**context, "organization_id": oid}], "club_contexts")
        }
        view.shenzhen_pilot_context = {}
        view.season_stats, raw_hist_games = _normalize_and_bridge_stats_records(
            available(self._raw_season_stats, "season_stats"), available(self._raw_game_logs, "game_logs"), view.persons,
            view.organizations, self.identity_links, cutoff,
        )
        from .game_stats import compute_match_key_players
        from .phase2_guardrails import withhold_and_flag_implausible_official_numbers
        from .refresh_inputs import deduplicate_match_results, deduplicate_stats

        dedup_hist_games = deduplicate_stats(raw_hist_games, games=True)
        avail_combines = available(getattr(self, "_raw_physical_combine_metrics", ()), "physical_combine_metrics")
        _, clean_hist_combines, clean_hist_games, _ = withhold_and_flag_implausible_official_numbers(
            {}, avail_combines, dedup_hist_games
        )
        view.game_logs = clean_hist_games
        view.physical_combine_metrics = clean_hist_combines

        raw_matches_src = getattr(self, "_raw_match_results", ()) or ()
        cutoff_matches = []
        for mr in raw_matches_src:
            if not isinstance(mr, Mapping):
                continue
            kt = mr.get("known_time") or mr.get("captured_at") or mr.get("game_date")
            if kt is None or not str(kt).strip():
                if "match_results" in relevant:
                    gaps += 1
                continue
            kt_s = str(kt).strip()
            if len(kt_s) == 10 and kt_s[4] == "-":
                kt_s = f"{kt_s}T00:00:00Z"
            if known_instant(kt_s) is None or not cutoff.includes(kt_s):
                if "match_results" in relevant:
                    gaps += 1
                continue
            cutoff_matches.append(mr)
        dedup_hist_matches = deduplicate_match_results(cutoff_matches, organizations=view.organizations)
        pub_hist_games = [g for g in view.game_logs if stat_visible_to_tier(g, "public")]
        for m_row in dedup_hist_matches:
            if str(m_row.get("status") or "").strip().upper() == "FINAL":
                m_row["key_players"] = compute_match_key_players(m_row, pub_hist_games)
        view.match_results = dedup_hist_matches
        view.foreign_rows = available(self.foreign_rows, "foreign_rows")
        hist_standings: List[Dict[str, Any]] = []
        for sr in getattr(self, "club_season_standings", ()) or ():
            if not isinstance(sr, Mapping) or not standings_visible_to_tier(sr, tier):
                continue
            kt_sr = sr.get("known_time") or sr.get("published_at") or sr.get("captured_at")
            if kt_sr is None or not str(kt_sr).strip():
                if allows_gap(sr, "club_season_standings"):
                    gaps += 1
                continue
            kt_sr_s = str(kt_sr).strip()
            if len(kt_sr_s) == 10 and kt_sr_s[4] == "-":
                kt_sr_s = f"{kt_sr_s}T00:00:00Z"
            if known_instant(kt_sr_s) is None or not cutoff.includes(kt_sr_s):
                if known_instant(kt_sr_s) is None and allows_gap(sr, "club_season_standings"):
                    gaps += 1
                continue
            hist_standings.append(dict(sr))
        view.club_season_standings = hist_standings
        view.by_person_uid = MappingProxyType(view._person_by_uid)
        view.by_org_season = view._build_org_season_index()
        return view, gaps

    def _ruleset_version(self, season: str) -> str:
        rows = [
            row for row in self.rulesets if row.get("season") == season
            and isinstance(row.get("ruleset_version"), str)
            and known_instant(row.get("known_time")) is not None
            and (self._cutoff is None or self._cutoff.includes(row.get("known_time")))
        ]
        if not rows:
            return "UNKNOWN"
        latest = max(known_instant(row["known_time"]) for row in rows)
        versions = {row["ruleset_version"] for row in rows if known_instant(row["known_time"]) == latest}
        return next(iter(versions)) if len(versions) == 1 else "UNKNOWN"

    def tool_query_official_events(self, args: Mapping, auth_context: AuthContext) -> dict:
        from .evidence_search import classify_evidence_grade_and_badge

        cutoff = parse_as_of(args["as_of"]) if "as_of" in args else None
        result = self.official_events.query(args, auth_context.effective_tier, self.release_id, cutoff)
        for ev in result.get("events") or ():
            if isinstance(ev, dict):
                g, b, ep = classify_evidence_grade_and_badge(ev, domain="official_events")
                ev.setdefault("evidence_grade", g)
                ev.setdefault("source_badge", b)
                ev.setdefault("epistemic_status", ep)
        return _sanitize_value_for_tier(result, auth_context.effective_tier)

    def tool_search_evidence(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        from .evidence_search import search_evidence_corpus

        return search_evidence_corpus(
            self.evidence_docs,
            str(args.get("query") or ""),
            tier=auth_context.effective_tier,
            club_registry=self.club_registry,
            persons=self.persons,
            pinyin_lookup=self.pinyin_lookup,
            limit=int(args.get("limit") or 10),
            cursor=args.get("cursor"),
        )

    def tool_read_evidence(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        from .evidence_search import read_evidence_paragraphs

        return read_evidence_paragraphs(
            self.evidence_docs,
            source_id=str(args.get("source_id") or ""),
            tier=auth_context.effective_tier,
            paragraph_index=args.get("paragraph_index"),
            page_number=args.get("page_number"),
            context_window=int(args.get("context_window") if args.get("context_window") is not None else 1),
        )

    def tool_get_game_dossier(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        """Return complete read-only dossier for a single game_id (ENG-268-M4)."""
        from . import __version__
        from .content_envelope import link_envelopes_to_games, normalize_content_envelopes
        from .game_analytics import compute_causal_game_analytics
        from .game_stats import build_team_org_resolver, normalize_quarter_scores, resolve_team_org_id

        auth_tier = auth_context.effective_tier
        effective_recipient_tier = _resolve_authorized_recipient_tier(auth_tier, arguments.get("recipient_tier"))
        effective_auth_tier = "public" if effective_recipient_tier == "public" else auth_tier

        gid = str(arguments.get("game_id") or "").strip()
        all_matches = [
            dict(mr)
            for mr in getattr(self, "match_results", ()) or ()
            if isinstance(mr, Mapping) and stat_visible_to_tier(mr, effective_auth_tier)
        ]
        target_match = next((m for m in all_matches if str(m.get("game_id") or "").strip() == gid), None)
        if target_match is None:
            return {
                "tool": "get_game_dossier",
                "version": __version__,
                "found": False,
                "recipient_tier": effective_recipient_tier,
                "game_id": gid,
                "match_header": None,
                "quarter_scores": None,
                "team_totals": None,
                "top_players": {"home": [], "away": []},
                "boxscore": {"home": [], "away": []},
                "standings_context": {"home": None, "away": None},
                "angle_candidates": [],
                "linked_content": [],
                "authoritative_claims_index": {},
            }

        visible_logs = [g for g in self.game_logs if stat_visible_to_tier(g, effective_auth_tier)]
        authorized_standings = [
            sr
            for sr in getattr(self, "club_season_standings", ()) or ()
            if isinstance(sr, Mapping) and standings_visible_to_tier(sr, effective_auth_tier)
        ]
        analytics = compute_causal_game_analytics(
            target_match,
            all_matches,
            visible_logs,
            authorized_standings,
            organizations=self.organizations,
        )
        norm_qs, qs_status = normalize_quarter_scores(
            target_match.get("quarter_scores"),
            home_score=target_match.get("home_score"),
            away_score=target_match.get("away_score"),
        )
        if norm_qs is None and target_match.get("quarter_scores_status"):
            qs_status = str(target_match.get("quarter_scores_status"))
        team_lookup = build_team_org_resolver(self.organizations)
        home_oid = resolve_team_org_id(
            target_match.get("home_org_id"), target_match.get("home_team"), target_match.get("home_team_name"),
            resolver=team_lookup,
        ) or str(target_match.get("home_org_id") or "").strip()
        away_oid = resolve_team_org_id(
            target_match.get("away_org_id"), target_match.get("away_team"), target_match.get("away_team_name"),
            resolver=team_lookup,
        ) or str(target_match.get("away_org_id") or "").strip()

        def _org_display(oid: str, fallback: Any) -> str:
            for o in self.organizations or ():
                if isinstance(o, Mapping) and str(o.get("organization_id") or "").strip() == oid:
                    return str(o.get("short_name") or o.get("canonical_name") or oid).strip()
            return str(fallback or oid).strip()

        logged_counts = analytics["team_totals"]["roster_logged_counts"]
        total_logged = logged_counts["home"] + logged_counts["away"]
        completeness = "FULL" if total_logged >= 10 else ("PARTIAL" if total_logged > 0 else "MISSING")

        match_header: Dict[str, Any] = {
            "game_id": gid,
            "season": target_match.get("season"),
            "stage": target_match.get("match_type"),
            "round": target_match.get("round_label"),
            "match_date": target_match.get("game_date"),
            "status": target_match.get("status"),
            "home_org_id": home_oid,
            "home_team_name": _org_display(home_oid, target_match.get("home_team_name") or target_match.get("home_team")),
            "home_score": target_match.get("home_score"),
            "away_org_id": away_oid,
            "away_team_name": _org_display(away_oid, target_match.get("away_team_name") or target_match.get("away_team")),
            "away_score": target_match.get("away_score"),
            "venue": target_match.get("venue"),
            "roster_completeness": completeness,
        }
        if qs_status != "AVAILABLE":
            match_header["quarter_scores_status"] = qs_status

        m_season = str(target_match.get("season") or "").strip()
        standings_ctx: Dict[str, Any] = {"home": None, "away": None}
        for sr in authorized_standings:
            if m_season and str(sr.get("season") or "").strip() != m_season:
                continue
            sr_as_of = str(sr.get("as_of_date") or sr.get("observed_until") or sr.get("snapshot_date") or "").strip()[:10]
            t_date = str(target_match.get("game_date") or "").strip()
            if t_date and sr_as_of and sr_as_of > t_date:
                continue
            s_oid = str(sr.get("organization_id") or "").strip()
            if s_oid == home_oid:
                standings_ctx["home"] = {k: sr.get(k) for k in ("organization_id", "wins", "losses", "rank") if k in sr}
            elif s_oid == away_oid:
                standings_ctx["away"] = {k: sr.get(k) for k in ("organization_id", "wins", "losses", "rank") if k in sr}

        def _row_authorized(row: Any) -> bool:
            if not isinstance(row, Mapping):
                return False
            if not record_visible_to_tier(row, effective_auth_tier):
                return False
            if effective_recipient_tier == "public" and not _is_public_record_allowed(row):
                return False
            return True

        vis_envelopes = [r for r in getattr(self, "content_envelopes", ()) or () if _row_authorized(r)]
        vis_social = [r for r in getattr(self, "social_posts", ()) or () if _row_authorized(r)]
        vis_news = [r for r in getattr(self, "news_articles", ()) or () if _row_authorized(r)]

        envelopes = normalize_content_envelopes(
            vis_envelopes,
            social_posts=vis_social,
            news_articles=vis_news,
        )
        linked_by_gid, _ = link_envelopes_to_games(envelopes, all_matches, organizations=self.organizations)
        linked_items = []
        for item in linked_by_gid.get(gid, []):
            item_copy = dict(item)
            acct = str(item_copy.get("account_type") or "").strip().lower()
            item_copy.setdefault(
                "epistemic_status",
                "SELF_STATEMENT" if acct in ("official_club", "official_league") else "ATTRIBUTED_STATEMENT",
            )
            linked_items.append(item_copy)

        raw_dossier = {
            "tool": "get_game_dossier",
            "version": __version__,
            "found": True,
            "recipient_tier": effective_recipient_tier,
            "game_id": gid,
            "match_header": match_header,
            "quarter_scores": norm_qs,
            "team_totals": analytics["team_totals"],
            "top_players": analytics["top_players"],
            "boxscore": analytics["boxscore"],
            "standings_context": standings_ctx,
            "angle_candidates": analytics["angle_candidates"],
            "linked_content": linked_items,
            "authoritative_claims_index": analytics["authoritative_claims_index"],
        }
        filtered = filter_by_recipient_tier(raw_dossier, effective_recipient_tier)
        return _sanitize_value_for_tier(filtered, "public" if effective_recipient_tier == "public" else auth_tier)

    def tool_list_changes(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        from .evidence_search import query_changes_ledger

        revoked_override: Dict[str, set[str]] = {}
        vis_override: Dict[str, str] = {}
        del_override: set[str] = set()
        vis_rank = {"internal_full": 0, "club_media": 1, "public_safe": 2}

        def _set_stricter_vis(key: str, raw_vis: Any) -> None:
            v = str(raw_vis or "").strip().lower()
            if v not in vis_rank:
                return
            if key not in vis_override or vis_rank[v] < vis_rank[vis_override[key]]:
                vis_override[key] = v

        for doc in self.evidence_docs or ():
            if not isinstance(doc, Mapping):
                continue
            if doc.get("story_id"):
                dkey = f"stories:{str(doc['story_id']).strip()}"
            elif doc.get("event_id"):
                dkey = f"official_events:{str(doc['event_id']).strip()}"
            else:
                continue
            if doc.get("deleted") is True:
                del_override.add(dkey)
            chs = {str(c).strip() for c in (doc.get("revoked_channels") or ()) if str(c).strip()}
            if doc.get("revoked") is True:
                chs.update({"mcp_public", "club_media", "public_site"})
            if doc.get("public_export_allowed") is False:
                chs.add("mcp_public")
            if chs:
                revoked_override.setdefault(dkey, set()).update(chs)
            _set_stricter_vis(dkey, doc.get("visibility"))

        for st in self.stories or ():
            if not isinstance(st, Mapping) or not st.get("story_id"):
                continue
            skey = f"stories:{str(st['story_id']).strip()}"
            vp = st.get("visibility_policy")
            if isinstance(vp, Mapping) and vp.get("public_export_allowed") is False:
                revoked_override.setdefault(skey, set()).add("mcp_public")
            _set_stricter_vis(skey, st.get("visibility"))

        return query_changes_ledger(
            self.changes_ledger,
            tier=auth_context.effective_tier,
            current_generation_id=self.generation_id,
            club_registry=self.club_registry,
            since_generation_id=args.get("since_generation_id"),
            domain=args.get("domain"),
            club=args.get("club"),
            limit=int(args.get("limit") or 50),
            cursor=args.get("cursor"),
            revoked_channels_override=revoked_override,
            visibility_override=vis_override,
            deleted_keys_override=del_override,
        )

    def list_evidence_resources(self, auth_context: AuthContext) -> List[Dict[str, Any]]:
        from .evidence_search import tier_can_access_doc

        resources: List[Dict[str, Any]] = []
        for doc in self.evidence_docs:
            if not tier_can_access_doc(doc, auth_context.effective_tier):
                continue
            sid = str(doc.get("source_id") or "").strip()
            if not sid:
                continue
            resources.append(
                {
                    "uri": f"cba-kb://evidence/{sid}",
                    "name": str(doc.get("title") or sid),
                    "mimeType": "text/plain",
                    "description": f"{doc.get('epistemic_status') or 'ATTRIBUTED_STATEMENT'}",
                }
            )
        return resources

    def read_evidence_resource(self, uri: str, auth_context: AuthContext) -> Dict[str, Any]:
        from .evidence_search import tier_can_access_doc

        prefix = "cba-kb://evidence/"
        raw_uri = str(uri or "").strip()
        if not raw_uri.startswith(prefix):
            raise ValueError("RESOURCE_NOT_FOUND_OR_FORBIDDEN")
        sid = raw_uri[len(prefix) :].strip()
        for doc in self.evidence_docs:
            if str(doc.get("source_id") or "").strip() == sid:
                if not tier_can_access_doc(doc, auth_context.effective_tier):
                    # Uniform error for non-existent & forbidden docs to prevent existence side-channel (F4)
                    raise ValueError("RESOURCE_NOT_FOUND_OR_FORBIDDEN")
                paras = [str(p) for p in (doc.get("paragraphs") or ()) if str(p).strip()]
                text = "\n\n".join(paras) if paras else str(doc.get("title") or "")
                return {
                    "uri": raw_uri,
                    "mimeType": "text/plain",
                    "text": text,
                }
        raise ValueError("RESOURCE_NOT_FOUND_OR_FORBIDDEN")

    def _attach_mcp_envelope(self, result: Dict[str, Any], tool_name: str) -> Dict[str, Any]:
        out = dict(result)
        out.setdefault("generation_id", self.generation_id)
        out.setdefault("observed_until", self.observed_until)
        cov_status = str(
            out.get("coverage_status")
            or self.coverage_ledger.get("coverage_status")
            or self.operational_checkpoint.get("coverage_status")
            or "OBSERVED_UNTIL_HORIZON"
        )
        out["coverage_status"] = cov_status
        default_ep = {
            "kb_status": "FACT",
            "resolve_entity": "FACT",
            "get_person_dossier": "MIXED_FACT_AND_STATEMENT",
            "get_club_roster": "FACT",
            "query_stats_and_games": "FACT",
            "verify_statement": "STATEMENT_VERIFICATION",
            "query_official_events": "FACT",
            "search_evidence": "ATTRIBUTED_STATEMENT",
            "read_evidence": "ATTRIBUTED_STATEMENT",
            "list_changes": "FACT",
            "get_game_dossier": "MIXED_FACT_AND_STATEMENT",
        }.get(tool_name, "FACT")
        out.setdefault("epistemic_status", default_ep)
        out.setdefault("truncated", bool(out.get("next_cursor") is not None))
        out.setdefault("next_cursor", None)
        if "next_read_hints" not in out:
            hints: List[Dict[str, Any]] = []
            if tool_name == "search_evidence" and (out.get("matches") or []):
                first = out["matches"][0]
                hints.append(
                    {
                        "tool": "read_evidence",
                        "arguments": {
                            "source_id": first.get("source_id"),
                            "paragraph_index": first.get("paragraph_index", 0),
                            "context_window": 1,
                        },
                    }
                )
            elif tool_name == "kb_status":
                hints.append({"tool": "list_changes", "arguments": {"since_generation_id": self.generation_id}})
            out["next_read_hints"] = hints
        return out

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        dispatch = {
            "kb_status": self.tool_kb_status,
            "resolve_entity": self.tool_resolve_entity,
            "get_person_dossier": self.tool_get_person_dossier,
            "get_club_roster": self.tool_get_club_roster,
            "query_stats_and_games": self.tool_query_stats_and_games,
            "verify_statement": self.tool_verify_statement,
            "query_official_events": self.tool_query_official_events,
            "search_evidence": self.tool_search_evidence,
            "read_evidence": self.tool_read_evidence,
            "list_changes": self.tool_list_changes,
            "get_game_dossier": self.tool_get_game_dossier,
        }
        handler = dispatch.get(tool_name)
        if handler is None or (tool_name == "query_official_events" and not self.supports_official_events):
            raise KeyError(f"Unknown tool: {tool_name}")

        # Enforce additionalProperties: false from TIERED_TOOL_DEFINITIONS
        tool_def = next(t for t in TIERED_TOOL_DEFINITIONS if t["name"] == tool_name)
        allowed_keys = set(tool_def["inputSchema"].get("properties", {}).keys())
        extra_keys = set(arguments.keys()) - allowed_keys
        if extra_keys:
            raise ValueError(f"Unexpected arguments for {tool_name}: {sorted(extra_keys)}")

        # Unconditional revocation check: never allow stale Dataset generation bypass even when expected_generation_id matches (F7)
        if not self.public_rights_current():
            raise ValueError("GENERATION_REVOKED_RESTART_REQUIRED")

        exp_gen = arguments.get("expected_generation_id")
        if exp_gen is not None and str(exp_gen).strip():
            exp_clean = str(exp_gen).strip()
            if exp_clean != self.generation_id:
                revoked_gens = set(self.changes_ledger.get("revoked_generations") or ())
                if (
                    exp_clean in revoked_gens
                    or bool(self.changes_ledger.get("revoked_since_prior"))
                    or not self.public_rights_current()
                ):
                    raise ValueError("GENERATION_REVOKED_RESTART_REQUIRED")
                raise ValueError("GENERATION_MISMATCH_RELOAD_DETECTED")

        call_args = {k: v for k, v in arguments.items() if k != "expected_generation_id"}

        if "as_of" in call_args and tool_name in _HISTORICAL_TOOLS:
            cutoff = parse_as_of(call_args["as_of"])
            view, gaps = self._historical_view(cutoff, tool_name, call_args, auth_context.effective_tier)
            result = getattr(view, handler.__name__)(call_args, auth_context)
            out = self._attach_mcp_envelope({**result, "effective_as_of": cutoff.label, "gap_count": gaps}, tool_name)
        else:
            out = self._attach_mcp_envelope(handler(call_args, auth_context), tool_name)
        if not self.public_rights_current():
            raise ValueError("GENERATION_REVOKED_RESTART_REQUIRED")
        return out
