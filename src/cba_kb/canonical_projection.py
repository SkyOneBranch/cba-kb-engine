"""REQ-260 (v2.6.0) Canonical Temporal Facts, Published Projection View, Atomic Contracts & Lineage Ledger.

Pure Python standard library (`dataclass(frozen=True)`); zero new third-party dependencies.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import csv
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
import hashlib
import html
import io
import json
from pathlib import Path
import re
import shutil
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 1. 21-Club Legacy Pinyin Mapping & 26 Historical Official Names
# ---------------------------------------------------------------------------

LEGACY_CLUB_ID_TO_ORG_ID: MappingProxyType[str, str] = MappingProxyType(
    {
        "bayi": "ORG-CBA-BAYI",
        "beijing_konggu": "ORG-CBA-BEIKONG",
        "beijing_shougang": "ORG-CBA-BEIJING",
        "fujian_xunxing": "ORG-CBA-FUJIAN",
        "guangdong_hongyuan": "ORG-CBA-GUANGDONG",
        "guangzhou_longshi": "ORG-CBA-GUANGZHOU",
        "jiangsu_kendiya": "ORG-CBA-JIANGSU",
        "jilin_jiutai": "ORG-CBA-JILIN",
        "liaoning_shenyang_sansheng": "ORG-CBA-LIAONING",
        "nanjing_tongxi": "ORG-CBA-NANJING",
        "ningbo_fubang": "ORG-CBA-NINGBO",
        "qingdao_guoxin_haitian": "ORG-CBA-QINGDAO",
        "shandong_gaosu": "ORG-CBA-SHANDONG",
        "shanghai_jiushi": "ORG-CBA-SHANGHAI",
        "shanxi_fenjiu": "ORG-CBA-SHANXI",
        "shenzhen_xinshiji": "ORG-CBA-SHENZHEN",
        "sichuan_jincheng": "ORG-CBA-SICHUAN",
        "tianjin_ronggang": "ORG-CBA-TIANJIN",
        "xinjiang_guanghui": "ORG-CBA-XINJIANG",
        "zhejiang_chouzhou": "ORG-CBA-ZHEJIANG",
        "zhejiang_guangsha": "ORG-CBA-GUANGSHA",
    }
)

ORG_ID_TO_HISTORICAL_NAMES: MappingProxyType[str, Tuple[str, ...]] = MappingProxyType(
    {
        "ORG-CBA-BAYI": ("八一富邦",),
        "ORG-CBA-BEIKONG": ("北京控股",),
        "ORG-CBA-BEIJING": ("北京首钢", "北京北汽"),
        "ORG-CBA-FUJIAN": ("福建浔兴",),
        "ORG-CBA-GUANGDONG": ("广东宏远", "广东东阳光"),
        "ORG-CBA-GUANGZHOU": ("广州龙狮", "龙狮"),
        "ORG-CBA-JIANGSU": ("江苏肯帝亚",),
        "ORG-CBA-JILIN": ("吉林东北虎", "吉林九台农商行"),
        "ORG-CBA-LIAONING": ("辽宁沈阳三生", "辽宁本钢"),
        "ORG-CBA-NANJING": ("南京同曦",),
        "ORG-CBA-NINGBO": ("宁波富邦",),
        "ORG-CBA-QINGDAO": ("青岛国信海天",),
        "ORG-CBA-SHANDONG": ("山东山高", "山东高速"),
        "ORG-CBA-SHANGHAI": ("上海久事",),
        "ORG-CBA-SHANXI": ("山西汾酒",),
        "ORG-CBA-SHENZHEN": ("深圳新世纪", "深圳马可波罗"),
        "ORG-CBA-SICHUAN": ("四川", "四川金强", "四川锦城"),
        "ORG-CBA-TIANJIN": ("天津荣钢",),
        "ORG-CBA-XINJIANG": ("新疆广汇",),
        "ORG-CBA-ZHEJIANG": ("浙江稠州",),
        "ORG-CBA-GUANGSHA": ("浙江广厦",),
    }
)

BAYI_HISTORICAL_ORG_PROFILE: MappingProxyType[str, Any] = MappingProxyType(
    {
        "organization_id": "ORG-CBA-BAYI",
        "canonical_name": "八一富邦",
        "short_name": "八一富邦",
        "aliases": ["八一富邦", "八一南昌", "八一双鹿电池", "八一"],
        "status": "HISTORICAL_DISSOLVED",
        "seasons": ["2017-2018", "2018-2019", "2019-2020"],
        "notes": "历史归档俱乐部（2020年退出CBA联赛，不计入当季现役20队编制）",
    }
)

PRE_SALARY_CAP_SEASONS = frozenset({"2017-2018", "2018-2019", "2019-2020"})

# ---------------------------------------------------------------------------
# 2. Controlled 4-Class Null/Unknown & Status Vocabulary + Coach Normalization
# ---------------------------------------------------------------------------

NULL_STATE_DISPLAY_ZH: MappingProxyType[str, str] = MappingProxyType(
    {
        "SOURCE_COLUMN_ABSENT": "来源未提供此列",
        "SOURCE_CELL_BLANK": "未记录",
        "OBSERVED_EMPTY": "未见公开任命记录",
        "UNKNOWN": "待核实",
        "FORMAT_ANOMALY_PENDING_CHECK": "原表格式异常待核",
    }
)

# Explicit League Institutional Era Table: only these (season, field_name) pairs have
# documented league institutional basis for displaying "当季制度未设" when column is absent.
INSTITUTIONAL_ERA_ABSENT_LABELS: MappingProxyType[Tuple[str, str], str] = MappingProxyType(
    {
        (season, "contract_category"): "当季制度未设"
        for season in PRE_SALARY_CAP_SEASONS
    }
)

DISCREPANCY_CODE_TO_ZH: MappingProxyType[str, str] = MappingProxyType(
    {
        "LEAGUE_VS_CLUB_ROLE_DISCREPANCY": "联赛注册与俱乐部任命口径差异",
        "CROSS_SOURCE_SAME_SEASON_CONTRACT_DIFF": "跨来源同赛季合同信息差异",
        "FORMAT_ANOMALY_PENDING_CHECK": "原表格式异常待核",
    }
)

_COACH_ROLE_TO_CANONICAL_CODE: MappingProxyType[str, str] = MappingProxyType(
    {
        "HEAD_COACH": "HEAD_COACH",
        "主教练": "HEAD_COACH",
        "执行主教练": "HEAD_COACH",
        "代理主教练": "HEAD_COACH",
        "ASSISTANT_COACH": "ASSISTANT_COACH",
        "助理教练": "ASSISTANT_COACH",
        "助教": "ASSISTANT_COACH",
        "GENERAL_MANAGER": "GENERAL_MANAGER",
        "总经理": "GENERAL_MANAGER",
        "TEAM_LEADER": "TEAM_LEADER",
        "领队": "TEAM_LEADER",
        "STRENGTH_COACH": "STRENGTH_COACH",
        "体能教练": "STRENGTH_COACH",
        "TEAM_DOCTOR": "TEAM_DOCTOR",
        "队医": "TEAM_DOCTOR",
        "TRANSLATOR": "TRANSLATOR",
        "翻译": "TRANSLATOR",
        "CHRONICLER": "CHRONICLER",
        "编年史官": "CHRONICLER",
        "SCOUT": "SCOUT",
        "球探": "SCOUT",
        "MANAGER": "MANAGER",
        "经理": "MANAGER",
        "球队经理": "MANAGER",
        "VIDEO_COACH": "VIDEO_COACH",
        "录像分析师": "VIDEO_COACH",
        "ATHLETIC_TRAINER": "ATHLETIC_TRAINER",
        "运动防护师": "ATHLETIC_TRAINER",
        "STAFF": "STAFF",
        "工作人员": "STAFF",
    }
)

_COACH_CODE_TO_ZH: MappingProxyType[str, str] = MappingProxyType(
    {
        "HEAD_COACH": "主教练",
        "ASSISTANT_COACH": "助理教练",
        "GENERAL_MANAGER": "总经理",
        "TEAM_LEADER": "领队",
        "STRENGTH_COACH": "体能教练",
        "TEAM_DOCTOR": "队医",
        "TRANSLATOR": "翻译",
        "CHRONICLER": "编年史官",
        "SCOUT": "球探",
        "MANAGER": "球队经理",
        "VIDEO_COACH": "录像分析师",
        "ATHLETIC_TRAINER": "运动防护师",
        "STAFF": "工作人员",
        "PLAYER": "球员",
    }
)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CBA_OFFICIAL_ID_RE = re.compile(r"^CBA_OFFICIAL_(\d+)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_DISPLAY_SLOT_FORBIDDEN_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("ORG_ID_TOKEN", re.compile(r"org-cba-[a-z0-9_-]+", re.IGNORECASE)),
    ("PERS_ID_TOKEN", re.compile(r"\bpers-[a-z0-9_-]+", re.IGNORECASE)),
    ("CBA_OFFICIAL_TOKEN", re.compile(r"\bcba_official_[a-z0-9_-]+", re.IGNORECASE)),
    ("RAW_OBSERVED_EMPTY", re.compile(r"\bOBSERVED_EMPTY\b", re.IGNORECASE)),
    ("RAW_UNKNOWN", re.compile(r"\bUNKNOWN\b", re.IGNORECASE)),
    ("RAW_NEEDS_SOURCE", re.compile(r"\bNEEDS_SOURCE\b", re.IGNORECASE)),
    ("RAW_VERIFICATION_KEY", re.compile(r"\boverall_verification_status\b", re.IGNORECASE)),
    ("RAW_REDACTED_TAG", re.compile(r"<redacted-", re.IGNORECASE)),
)


def normalize_coach_role_code(role: Optional[str]) -> str:
    raw = str(role or "").strip()
    if not raw:
        return "STAFF"
    upper = raw.upper()
    if upper in _COACH_ROLE_TO_CANONICAL_CODE:
        return _COACH_ROLE_TO_CANONICAL_CODE[upper]
    if raw in _COACH_ROLE_TO_CANONICAL_CODE:
        return _COACH_ROLE_TO_CANONICAL_CODE[raw]
    return upper


def display_role_zh(role: Optional[str]) -> str:
    code = normalize_coach_role_code(role)
    if code in _COACH_CODE_TO_ZH:
        return _COACH_CODE_TO_ZH[code]
    raw = str(role or "").strip()
    if not raw or raw.isascii():
        return "工作人员"
    return raw


def display_discrepancy_zh(code: Optional[str]) -> str:
    """Translate internal institutional/conflict discrepancy enum codes into Chinese labels."""
    norm = str(code or "").strip().upper()
    if not norm:
        return "多源口径差异"
    if norm in DISCREPANCY_CODE_TO_ZH:
        return DISCREPANCY_CODE_TO_ZH[norm]
    if not norm.isascii():
        return str(code).strip()
    return "多源口径差异"


def normalize_registration_status_zh(status: Optional[str], raw_status: Optional[str] = None) -> Tuple[str, str]:
    """Return `(canonical_status_code, controlled_display_zh)` without conflating 取消注册 with 离队."""
    raw = str(raw_status or "").strip()
    code = str(status or "").strip().upper()
    if raw == "预注册完成" or code == "PRE_REGISTERED":
        return "PRE_REGISTERED", "预注册完成"
    if raw in {"取消注册", "撤销注册"} or code in {"CANCELLED", "CANCELED"}:
        return "CANCELLED", "取消注册"
    if raw in {"公示", "公示中", "完成注册/公示"} or code == "NOTICE":
        return "NOTICE", "公示中"
    if raw in {"注册完成", "完成注册", "完成注册并官宣"} or code in {"REGISTERED", "ACTIVE"}:
        return "REGISTERED", "注册完成"
    if raw == "" and not code:
        return "SOURCE_CELL_BLANK", NULL_STATE_DISPLAY_ZH["SOURCE_CELL_BLANK"]
    if raw.upper() == "UNKNOWN" or code == "UNKNOWN":
        return "UNKNOWN", NULL_STATE_DISPLAY_ZH["UNKNOWN"]
    if code in {"WAIVED", "TRANSFERRED", "DELETED"}:
        return code, "取消注册" if code == "DELETED" else raw or "未记录"
    return code or "REGISTERED", raw or "注册完成"


def validate_iso_date_or_none(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _ISO_DATE_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def null_state_display(
    state_code: str,
    *,
    season: Optional[str] = None,
    field_name: Optional[str] = None,
) -> str:
    if state_code == "PARSE_ERROR":
        raise ValueError("CANONICAL_PARSE_ERROR")
    if state_code == "SOURCE_COLUMN_ABSENT":
        if season and field_name:
            era_label = INSTITUTIONAL_ERA_ABSENT_LABELS.get((str(season).strip(), str(field_name).strip()))
            if era_label:
                return era_label
            return "来源未提供此列"
        if season and str(season).strip() in PRE_SALARY_CAP_SEASONS:
            return "当季制度未设"
        return "来源未提供此列"
    return NULL_STATE_DISPLAY_ZH.get(state_code, NULL_STATE_DISPLAY_ZH["UNKNOWN"])


def null_state_display_for_field(
    state_code: str,
    *,
    season: Optional[str] = None,
    field_name: Optional[str] = None,
) -> str:
    return null_state_display(state_code, season=season, field_name=field_name)


_CLUB_BLEED_SUFFIXES: Tuple[str, ...] = tuple(
    sorted(
        {
            name
            for names in ORG_ID_TO_HISTORICAL_NAMES.values()
            for name in names
            if len(name) >= 3
        }
        | {
            "广东宏远",
            "广东东阳光",
            "深圳新世纪",
            "深圳马可波罗",
            "浙江广厦",
            "浙江稠州",
            "辽宁本钢",
            "新疆广汇",
            "北京首钢",
            "北京北汽",
            "北京控股",
            "上海久事",
            "山东高速",
            "山西汾酒",
            "青岛国信",
            "广州龙狮",
            "南京同曦",
            "江苏肯帝亚",
            "吉林东北虎",
            "福建浔兴",
            "天津荣钢",
            "四川金强",
            "四川锦城",
            "宁波富邦",
            "八一富邦",
        },
        key=len,
        reverse=True,
    )
)


_VALID_CONTRACT_TERM_RE = re.compile(
    r"^(?:"
    r"\d+(?:\.\d+)?年(?:\d+(?:\.\d+)?个月)?(?:\+\d+(?:\.\d+)?年)?(?:（(?:俱乐部选项|球员选项)）)?"
    r"|\d+(?:\.\d+)?个月(?:\+\d+(?:\.\d+)?年)?(?:（(?:俱乐部选项|球员选项)）)?"
    r"|\d+\+\d+年(?:（(?:俱乐部选项|球员选项)）)?"
    r"|\d{4}年\d{1,2}月\d{1,2}日(?:（[^）]+）)?"
    r"|\d{4}-\d{2}-\d{2}(?:（[^）]+）)?"
    r"|老合同"
    r")$"
)
_CONTRACT_CAT_TOKEN_RE = re.compile(r"^(?:[ABCDE]类|A[12]|老合同|[ABCDE])$")


def _normalize_ocr_term_punctuation(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    replacements = (
        ("【俱乐都选项】", "（俱乐部选项）"),
        ("【俱乐部选项】", "（俱乐部选项）"),
        ("（俱乐都选项）", "（俱乐部选项）"),
        ("【球员选项】", "（球员选项）"),
        ("[俱乐部选项]", "（俱乐部选项）"),
        ("[球员选项]", "（球员选项）"),
        ("(俱乐部选项)", "（俱乐部选项）"),
        ("(球员选项)", "（球员选项）"),
        ("(", "（"),
        (")", "）"),
    )
    for old, new in replacements:
        s = s.replace(old, new)
    return s


def normalize_csv_contract_fields(
    contract_category: Optional[str],
    contract_term_official: Optional[str],
    former_club: Optional[str],
    *,
    registration_method: Optional[str] = None,
    registry: Optional[ClubRegistry] = None,
) -> Dict[str, Any]:
    """Losslessly normalize window-period contract terms and 3-class OCR column shifts.

    Classes handled:
    1. `<valid_term_prefix><ClubRegistry club>` glued into `contract_term_official` when `former_club` is empty.
    2. Whole-cell club name shifted into `contract_term_official` when `former_club` is empty.
    3. Single-row 1-column left shift (e.g. `cat=""`, `term="A2"`, `former_club="2年"`).
    """
    from .club_registry import get_default_club_registry

    reg = registry or get_default_club_registry()
    cat = str(contract_category or "").strip()
    term_raw = _normalize_ocr_term_punctuation(str(contract_term_official or "").strip())
    former = str(former_club or "").strip()
    method = str(registration_method or "").strip()

    # Class 3: single-row 1-column left shift
    if not cat and term_raw and _CONTRACT_CAT_TOKEN_RE.fullmatch(term_raw):
        former_norm = _normalize_ocr_term_punctuation(former)
        if former_norm and _VALID_CONTRACT_TERM_RE.fullmatch(former_norm):
            return {
                "contract_category": term_raw,
                "contract_term": former_norm,
                "former_club": "",
                "format_anomaly": "FORMAT_ANOMALY_PENDING_CHECK",
                "format_anomaly_detail": {
                    "anomaly_code": "FORMAT_ANOMALY_PENDING_CHECK",
                    "display_label": NULL_STATE_DISPLAY_ZH["FORMAT_ANOMALY_PENDING_CHECK"],
                    "shift_class": "COLUMN_LEFT_SHIFT_1",
                    "raw_value": term_raw,
                },
                "audit_note": f"原表格式异常待核项已自动拆列归位：合同类别「{term_raw}」｜合同期限「{former_norm}」",
                "unrecoverable_bleed": False,
            }

    # Check if method itself has category glued (e.g. method="D类 续约", cat="5年", former="2021年8月26日17:00")
    if method and not _CONTRACT_CAT_TOKEN_RE.fullmatch(cat):
        m_cat = re.match(r"^([ABCDE]类|A[12]|老合同)\s+(.+)$", method)
        if m_cat and _VALID_CONTRACT_TERM_RE.fullmatch(_normalize_ocr_term_punctuation(cat)):
            return {
                "contract_category": m_cat.group(1),
                "contract_term": _normalize_ocr_term_punctuation(cat),
                "former_club": former if reg.resolve_strict(former).is_resolved else "",
                "format_anomaly": "FORMAT_ANOMALY_PENDING_CHECK",
                "format_anomaly_detail": {
                    "anomaly_code": "FORMAT_ANOMALY_PENDING_CHECK",
                    "display_label": NULL_STATE_DISPLAY_ZH["FORMAT_ANOMALY_PENDING_CHECK"],
                    "shift_class": "METHOD_CAT_RIGHT_SHIFT",
                    "raw_value": method,
                },
                "audit_note": f"原表格式异常待核项已自动拆列归位：合同类别「{m_cat.group(1)}」｜合同期限「{cat}」",
                "unrecoverable_bleed": False,
            }

    # Class 2: whole-cell club name shifted into contract_term_official when former_club is empty
    if term_raw and not former:
        res_whole = reg.resolve_strict(term_raw)
        if res_whole.is_resolved and not _VALID_CONTRACT_TERM_RE.fullmatch(term_raw):
            return {
                "contract_category": cat,
                "contract_term": "未公示",
                "former_club": term_raw,
                "format_anomaly": "FORMAT_ANOMALY_PENDING_CHECK",
                "format_anomaly_detail": {
                    "anomaly_code": "FORMAT_ANOMALY_PENDING_CHECK",
                    "display_label": NULL_STATE_DISPLAY_ZH["FORMAT_ANOMALY_PENDING_CHECK"],
                    "shift_class": "WHOLE_CELL_CLUB_SHIFT",
                    "matched_club": term_raw,
                    "raw_value": term_raw,
                },
                "audit_note": f"原表格式异常待核项已自动拆列归位：合同期限「未公示」｜原俱乐部「{term_raw}」",
                "unrecoverable_bleed": False,
            }

    # Class 1: <valid_term_prefix><ClubRegistry club> glued into contract_term_official
    bleed = detect_csv_contract_term_bleed(term_raw, former, registry=reg)
    if bleed is not None:
        club_tok = str(bleed["matched_club_suffix"])
        prefix = term_raw[: -len(club_tok)].strip()
        if prefix and _VALID_CONTRACT_TERM_RE.fullmatch(prefix) and not former:
            return {
                "contract_category": cat,
                "contract_term": prefix,
                "former_club": club_tok,
                "format_anomaly": "FORMAT_ANOMALY_PENDING_CHECK",
                "format_anomaly_detail": {
                    **bleed,
                    "shift_class": "TERM_CLUB_SUFFIX_BLEED",
                },
                "audit_note": f"原表格式异常待核项已自动拆列归位：合同期限「{prefix}」｜原俱乐部「{club_tok}」",
                "unrecoverable_bleed": False,
            }
        return {
            "contract_category": cat,
            "contract_term": NULL_STATE_DISPLAY_ZH["FORMAT_ANOMALY_PENDING_CHECK"],
            "former_club": former,
            "format_anomaly": "FORMAT_ANOMALY_PENDING_CHECK",
            "format_anomaly_detail": bleed,
            "audit_note": f"原表格式异常待核：{term_raw}",
            "unrecoverable_bleed": True,
        }

    return {
        "contract_category": cat,
        "contract_term": term_raw,
        "former_club": former,
        "format_anomaly": None,
        "format_anomaly_detail": None,
        "audit_note": None,
        "unrecoverable_bleed": False,
    }


def detect_csv_contract_term_bleed(
    contract_term_raw: Optional[str],
    former_club_raw: Optional[str] = None,
    *,
    registry: Optional[ClubRegistry] = None,
) -> Optional[Dict[str, Any]]:
    """Detect CSV column bleed such as a club name glued onto the end of `contract_term_official`."""
    term = str(contract_term_raw or "").strip()
    if not term or _VALID_CONTRACT_TERM_RE.fullmatch(term):
        return None
    former = str(former_club_raw or "").strip()
    reg = registry or get_default_club_registry()

    # Generic split: <valid_contract_term_prefix><ClubRegistry strict club suffix>
    # Scan from shortest prefix (longest suffix) so full sponsor names stay intact.
    for split_idx in range(1, len(term) - 1):
        prefix = term[:split_idx].strip()
        suffix = term[split_idx:].strip()
        if not prefix or len(suffix) < 2:
            continue
        if _VALID_CONTRACT_TERM_RE.fullmatch(prefix) and reg.resolve_strict(suffix).is_resolved:
            return {
                "anomaly_code": "FORMAT_ANOMALY_PENDING_CHECK",
                "display_label": NULL_STATE_DISPLAY_ZH["FORMAT_ANOMALY_PENDING_CHECK"],
                "field": "contract_term_official",
                "matched_club_suffix": suffix,
                "former_club_empty": not bool(former),
                "raw_value": term,
            }

    # Fallback for unrecoverable bleeds (garbled prefix + known club suffix)
    candidate_suffixes: List[str] = list(dict.fromkeys([*reg.iter_linkable_names(), *_CLUB_BLEED_SUFFIXES]))
    candidate_suffixes.sort(key=len, reverse=True)
    for club_tok in candidate_suffixes:
        if term.endswith(club_tok) and len(term) > len(club_tok):
            return {
                "anomaly_code": "FORMAT_ANOMALY_PENDING_CHECK",
                "display_label": NULL_STATE_DISPLAY_ZH["FORMAT_ANOMALY_PENDING_CHECK"],
                "field": "contract_term_official",
                "matched_club_suffix": club_tok,
                "former_club_empty": not bool(former),
                "raw_value": term,
            }
    return None


def validate_display_slot_value(value: Any, *, slot_name: str) -> None:
    """Fail closed if a Chinese display slot contains internal IDs or raw engineering enums."""
    if not isinstance(value, str) or not value.strip():
        return
    for label, pattern in _DISPLAY_SLOT_FORBIDDEN_PATTERNS:
        match = pattern.search(value)
        if match is not None:
            raise ValueError(f"DISPLAY_SLOT_GUARD_VIOLATION:{slot_name}:{label}:{match.group(0)}")


def validate_display_slots(mapping: Mapping[str, Any], slot_names: Iterable[str]) -> None:
    for slot in slot_names:
        if slot in mapping:
            validate_display_slot_value(mapping.get(slot), slot_name=slot)


def validate_public_html_visible_text(html_text: str, *, label: str) -> None:
    """Fail closed if ANY visible text in rendered PUBLIC_SAFE HTML contains internal IDs or raw enums.

    Strips `<script>`, `<style>`, and HTML tag markup (e.g. href attributes), decodes HTML entities
    (blocking entity-encoded bypasses like `org&#45;cba&#45;secret`), and scans ALL visible text
    including expandable `<details>` / `<summary>` blocks with zero exemptions.
    """
    stripped = _SCRIPT_STYLE_RE.sub(" ", html_text)
    visible_text = html.unescape(_HTML_TAG_RE.sub(" ", stripped))
    for pat_label, pattern in _DISPLAY_SLOT_FORBIDDEN_PATTERNS:
        match = pattern.search(visible_text)
        if match is not None:
            raise ValueError(f"DISPLAY_SLOT_VISIBLE_HTML_LEAK:{label}:{pat_label}:{match.group(0)}")


def _parse_observed_date(value: Any) -> Optional[date]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:$|[T\s])", text)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _parse_birth_date(value: Any) -> Optional[date]:
    """Strictly parse birth_date as exact YYYY-MM-DD (rejecting malformed suffixes like 1990-01-01INVALID)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _ISO_DATE_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def classify_person_age_status(
    person: Mapping[str, Any],
    *,
    observed_until: Optional[str] = None,
    reference_year: int = 2026,
) -> str:
    """Classify age at exact `observed_until` date: 'ADULT' | 'MINOR' | 'UNKNOWN_AGE' (fail-closed)."""
    ref_date = _parse_observed_date(observed_until) or date(int(reference_year), 11, 28)
    birth_raw = person.get("birth_date") or person.get("dob")
    birth_dt = _parse_birth_date(birth_raw)
    if birth_dt is None:
        return "UNKNOWN_AGE"
    if birth_dt > ref_date:
        return "UNKNOWN_AGE"
    age = ref_date.year - birth_dt.year - ((ref_date.month, ref_date.day) < (birth_dt.month, birth_dt.day))
    return "MINOR" if age < 18 else "ADULT"


def is_minor_person(
    person: Mapping[str, Any],
    *,
    reference_year: int = 2026,
    observed_until: Optional[str] = None,
    fail_closed_unknown: bool = True,
) -> bool:
    """Return True if person is < 18 at `observed_until` (or unknown/invalid birth_date when fail-closed)."""
    status = classify_person_age_status(person, observed_until=observed_until, reference_year=reference_year)
    if status == "MINOR":
        return True
    if status == "UNKNOWN_AGE":
        return bool(fail_closed_unknown)
    return False


def deterministic_official_pers_uid(cba_player_id: str) -> str:
    digest = hashlib.sha256(f"CBA_OFFICIAL_{cba_player_id}".encode("utf-8")).hexdigest()[:12]
    return f"PERS-off{digest}"


# ---------------------------------------------------------------------------
# 3. Typed Frozen Dataclasses (Canonical Fact Layer + Published Projection)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AtomicContractGroup:
    contract_category: Optional[str] = None
    contract_expires_on: Optional[str] = None
    contract_term_raw: Optional[str] = None
    registration_stage: Optional[str] = None
    registration_method: Optional[str] = None
    former_club_raw: Optional[str] = None
    notice_deadline_raw: Optional[str] = None
    remarks: Optional[str] = None
    source_url: Optional[str] = None
    source_priority: int = 100
    evidence_sha256: Optional[str] = None
    record_id: Optional[str] = None

    def has_contract_fields(self) -> bool:
        """True iff at least one substantive contract field (category/expiry/term) is populated."""
        return any(
            isinstance(f, str) and f.strip()
            for f in (self.contract_category, self.contract_expires_on, self.contract_term_raw)
        )

    def completeness_score(self) -> int:
        fields = (
            self.contract_category,
            self.contract_expires_on,
            self.contract_term_raw,
            self.registration_stage,
            self.registration_method,
            self.former_club_raw,
            self.notice_deadline_raw,
        )
        return sum(1 for f in fields if isinstance(f, str) and f.strip())

    def atomic_field_map(self) -> Dict[str, str]:
        return {
            "contract_category": str(self.contract_category or "").strip().upper(),
            "contract_expires_on": str(self.contract_expires_on or "").strip(),
            "contract_term_raw": str(self.contract_term_raw or "").strip(),
            "registration_stage": str(self.registration_stage or "").strip(),
            "registration_method": str(self.registration_method or "").strip(),
            "former_club_raw": str(self.former_club_raw or "").strip(),
        }

    def conflicts_with(self, other: "AtomicContractGroup") -> bool:
        """True iff ANY field in the atomic contract group is non-empty on both sides and disagrees."""
        left = self.atomic_field_map()
        right = other.atomic_field_map()
        for field_name, lval in left.items():
            rval = right[field_name]
            if lval and rval and lval != rval:
                return True
        return False


@dataclass(frozen=True)
class FieldConflictRecord:
    conflict_id: str
    entity_key: str
    person_uid: str
    organization_id: str
    season: str
    field_group: str
    resolution_rule: str
    winning_source: Dict[str, Any]
    conflicting_sources: Tuple[Dict[str, Any], ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "conflict_id": self.conflict_id,
            "entity_key": self.entity_key,
            "person_uid": self.person_uid,
            "organization_id": self.organization_id,
            "season": self.season,
            "field_group": self.field_group,
            "resolution_rule": self.resolution_rule,
            "winning_source": dict(self.winning_source),
            "conflicting_sources": [dict(x) for x in self.conflicting_sources],
        }


@dataclass(frozen=True)
class CanonicalRegistrationFact:
    fact_id: str
    person_uid: str
    canonical_name: str
    organization_id: str
    season: str
    role: str
    registration_type: str
    status_code: str
    display_status: str
    published_at: Optional[str]
    effective_at: Optional[str]
    known_time: Optional[str]
    contract: AtomicContractGroup
    valid_to: Optional[str] = None
    visibility: str = "public_safe"
    public_export_allowed: bool = True
    null_states: Dict[str, str] = field(default_factory=dict)
    evidence_refs: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "person_uid": self.person_uid,
            "canonical_name": self.canonical_name,
            "organization_id": self.organization_id,
            "season": self.season,
            "role": self.role,
            "registration_type": self.registration_type,
            "status_code": self.status_code,
            "display_status": self.display_status,
            "published_at": self.published_at,
            "effective_at": self.effective_at,
            "valid_to": self.valid_to,
            "known_time": self.known_time,
            "visibility": self.visibility,
            "public_export_allowed": self.public_export_allowed,
            "contract": asdict(self.contract),
            "null_states": dict(self.null_states),
            "evidence_refs": list(self.evidence_refs),
        }


@dataclass(frozen=True)
class PublishedProjectionView:
    schema: str
    generation_id: str
    as_of: str
    visibility: str
    clubs: Tuple[Dict[str, Any], ...]
    persons: Tuple[Dict[str, Any], ...]
    temporal_facts: Tuple[Dict[str, Any], ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "generation_id": self.generation_id,
            "as_of": self.as_of,
            "visibility": self.visibility,
            "club_count": len(self.clubs),
            "active_club_count": sum(1 for c in self.clubs if c.get("status", "ACTIVE") != "HISTORICAL_DISSOLVED"),
            "person_count": len(self.persons),
            "clubs": list(self.clubs),
            "persons": list(self.persons),
            "temporal_facts": list(self.temporal_facts),
        }


@dataclass(frozen=True)
class LineageAccountingLedger:
    schema: str
    summary: Dict[str, Any]
    input_entries: Tuple[Dict[str, Any], ...]
    output_entries: Tuple[Dict[str, Any], ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "summary": dict(self.summary),
            "input_entries": list(self.input_entries),
            "output_entries": list(self.output_entries),
        }


# ---------------------------------------------------------------------------
# 4. Atomic Contract Group Resolution (Dedup + Conflict Isolation)
# ---------------------------------------------------------------------------


def extract_atomic_contract_group(row: Mapping[str, Any]) -> AtomicContractGroup:
    raw_cat = str(row.get("contract_category") or "").strip() or None
    raw_exp = row.get("contract_expires_on")
    iso_exp = validate_iso_date_or_none(raw_exp)
    raw_term = str(row.get("contract_term_raw") or row.get("contract_term_official") or "").strip() or None
    if iso_exp is None and raw_term:
        iso_exp = validate_iso_date_or_none(raw_term)
    raw_prio = row.get("source_priority")
    try:
        prio = int(raw_prio) if raw_prio is not None else 100
    except (TypeError, ValueError):
        prio = 100
    return AtomicContractGroup(
        contract_category=raw_cat,
        contract_expires_on=iso_exp,
        contract_term_raw=raw_term,
        registration_stage=str(row.get("registration_stage") or "").strip() or None,
        registration_method=str(row.get("registration_method") or "").strip() or None,
        former_club_raw=str(row.get("former_club_raw") or row.get("former_club") or "").strip() or None,
        notice_deadline_raw=str(row.get("notice_deadline_raw") or row.get("notice_deadline") or "").strip() or None,
        remarks=str(row.get("remarks") or "").strip() or None,
        source_url=str(row.get("source_url") or "").strip() or None,
        source_priority=prio,
        evidence_sha256=str(row.get("evidence_sha256") or row.get("raw_sha256") or "").strip() or None,
        record_id=str(row.get("record_id") or row.get("record_key") or "").strip() or None,
    )


def resolve_atomic_contract_rows(
    rows: Sequence[Mapping[str, Any]],
) -> Tuple[Dict[str, Any], List[FieldConflictRecord], List[Tuple[str, str]]]:
    """Select one winning atomic contract row without ever splicing fields across sources.

    Returns:
      - winning_row (copy enriched with merged `evidence_refs` and atomic contract fields)
      - conflicts (list of FieldConflictRecord if conflicting authoritative contract values exist)
      - non_winner_dispositions: list of `(record_id, disposition)` where disposition is
        `ABSORBED_SAME_EVENT` or `ISOLATED_CONFLICT`.
    """
    assert rows, "resolve_atomic_contract_rows requires at least 1 row"
    scored: List[Tuple[Tuple[int, int, int, str], int, Mapping[str, Any], AtomicContractGroup]] = []
    for idx, row in enumerate(rows):
        grp = extract_atomic_contract_group(row)
        # Prefer sources with substantive contract fields over coarse missing-column rows, then declared priority
        has_content_rank = 0 if grp.has_contract_fields() else 1
        sort_key = (has_content_rank, grp.source_priority, -grp.completeness_score(), str(grp.record_id or idx))
        scored.append((sort_key, idx, row, grp))

    scored.sort(key=lambda item: item[0])
    _, _, winner_row, winner_grp = scored[0]
    evidence_refs = sorted(
        {
            ref
            for _, _, _, g in scored
            for ref in (g.evidence_sha256, g.source_url)
            if ref
        }
    )

    # Pairwise conflict detection across ALL sources (a coarse row can never mask conflicts between complete sources)
    all_groups = [g for _, _, _, g in scored]
    pairwise_conflicting_indices: set[int] = set()
    for i in range(len(all_groups)):
        for j in range(i + 1, len(all_groups)):
            if all_groups[i].conflicts_with(all_groups[j]):
                pairwise_conflicting_indices.add(i)
                pairwise_conflicting_indices.add(j)

    conflicts: List[FieldConflictRecord] = []
    dispositions: List[Tuple[str, str]] = []
    has_conflict = bool(pairwise_conflicting_indices)

    if has_conflict:
        person_uid = str(winner_row.get("person_uid") or "")
        org_id = str(winner_row.get("organization_id") or "")
        season = str(winner_row.get("season") or "")
        entity_key = f"{org_id}|{season}|{person_uid}"
        cid = "CONF-" + hashlib.sha256(
            f"{entity_key}|{winner_grp.record_id}|{len(scored)}".encode("utf-8")
        ).hexdigest()[:12]
        conflicting_non_winners = tuple(
            asdict(all_groups[i]) for i in sorted(pairwise_conflicting_indices) if i != 0
        )
        conflicts.append(
            FieldConflictRecord(
                conflict_id=cid,
                entity_key=entity_key,
                person_uid=person_uid,
                organization_id=org_id,
                season=season,
                field_group="contract_atomic_group",
                resolution_rule="declared_source_priority_atomic_group",
                winning_source=asdict(winner_grp),
                conflicting_sources=conflicting_non_winners,
            )
        )

    for pos, (_, idx, _row, grp) in enumerate(scored[1:], start=1):
        rid = grp.record_id or f"row-{idx}"
        if pos in pairwise_conflicting_indices:
            dispositions.append((rid, "ISOLATED_CONFLICT"))
        else:
            dispositions.append((rid, "ABSORBED_SAME_EVENT"))

    merged = dict(winner_row)
    merged["contract_category"] = winner_grp.contract_category
    merged["contract_expires_on"] = winner_grp.contract_expires_on
    merged["contract_term_raw"] = winner_grp.contract_term_raw
    merged["registration_stage"] = winner_grp.registration_stage
    merged["registration_method"] = winner_grp.registration_method
    merged["former_club_raw"] = winner_grp.former_club_raw
    merged["notice_deadline_raw"] = winner_grp.notice_deadline_raw
    merged["remarks"] = winner_grp.remarks
    merged["evidence_refs"] = evidence_refs
    return merged, conflicts, dispositions


# ---------------------------------------------------------------------------
# 5. Whitelist History Seed Assembler (Ignores *_freeze Archive Directories)
# ---------------------------------------------------------------------------

WHITELIST_SEED_FILES: Tuple[str, ...] = (
    "CBA_国内球员注册权威总表_2017-2027_CURRENT.csv",
    "CBA_外籍球员注册官方快照_CURRENT.csv",
    "overseas_tenures.jsonl",
    "person_overseas_tenures.jsonl",
    "youth_competition_records.jsonl",
    "youth_national_tenures.jsonl",
    "season_stats.jsonl",
    "story_records.jsonl",
    "story_candidates.jsonl",
    "team_staff_snapshots.jsonl",
    "social_accounts.jsonl",
    "social_posts.jsonl",
    "negative_receipts.jsonl",
    "organization_profiles.json",
    "person_registry.json",
    "person_bio_profiles.json",
    "source_rights_registry.json",
    "club_season_roster_ledger.jsonl",
    "registration_time_slices.jsonl",
    "player_identity/identity_registry.json",
)


def _count_records(path: Path) -> int:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            return sum(1 for _ in csv.DictReader(fh))
    if suffix == ".jsonl":
        return sum(1 for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip())
    if suffix == ".json":
        obj = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(obj, list):
            return len(obj)
        if isinstance(obj, dict):
            for key in ("players", "persons", "organizations", "profiles", "sources", "records"):
                if isinstance(obj.get(key), list):
                    return len(obj[key])
            return len(obj)
    return 0


def assemble_history_seed(source_root: Path | str, target_dir: Path | str) -> Dict[str, Any]:
    """Deterministically assemble whitelisted 10-year corpus files, strictly ignoring *_freeze dirs."""
    src = Path(source_root)
    dst = Path(target_dir)
    if not src.is_dir():
        raise ValueError(f"HISTORY_SEED_SOURCE_NOT_FOUND:{src}")
    dst.mkdir(parents=True, exist_ok=True)

    entries: List[Dict[str, Any]] = []
    for rel in WHITELIST_SEED_FILES:
        if "freeze" in rel.lower():
            continue
        candidate = src / rel
        if not candidate.is_file():
            continue
        out_path = dst / rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(candidate, out_path)
        raw = out_path.read_bytes()
        entries.append(
            {
                "path": rel,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
                "record_count": _count_records(out_path),
            }
        )

    # Whitelisted game_logs/*.jsonl (strictly flat under game_logs/, ignoring any *_freeze)
    gl_src = src / "game_logs"
    if gl_src.is_dir():
        for gl_file in sorted(gl_src.iterdir()):
            if not gl_file.is_file() or gl_file.suffix.lower() != ".jsonl":
                continue
            if "freeze" in gl_file.name.lower():
                continue
            rel = f"game_logs/{gl_file.name}"
            out_path = dst / rel
            out_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(gl_file, out_path)
            raw = out_path.read_bytes()
            entries.append(
                {
                    "path": rel,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "bytes": len(raw),
                    "record_count": _count_records(out_path),
                }
            )

    manifest = {
        "schema": "cba-kb.history-seed-manifest.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "file_count": len(entries),
        "files": entries,
    }
    (dst / "seed_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


# ---------------------------------------------------------------------------
# 6. 10-Year Dual-Track Domestic Corpus Ingestion (O(1) Pre-Indexed)
# ---------------------------------------------------------------------------


def ingest_ten_year_domestic_corpus(
    domestic_csv_rows: Sequence[Mapping[str, Any]],
    identity_registry: Optional[Mapping[str, Any]],
    persons: List[Dict[str, Any]],
    organizations: List[Dict[str, Any]],
    *,
    source_sha256: str = "",
    unmerge_rows: Sequence[Mapping[str, Any]] = (),
    revocations: Sequence[Mapping[str, Any]] = (),
) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]]]:
    """Ingest 10-year domestic CSV with dual-track verified PERS-* / UNDECIDED separation.

    Strict B4 rules:
      - Only `link_status in {"same", "verified", "confirmed"}` pointing to a registered
        `CBA_OFFICIAL_<id>` player with a valid `cba_player_id` may bridge to `PERS-*`.
      - Unmerged/revoked links or `undecided` links stay strictly in `UNDECIDED` plain-text track.
      - O(1) pre-indexed tenure deduplication (zero linear scans over `tenures`).
    """
    # O(1) pre-indexes
    orgs_by_id: Dict[str, Dict[str, Any]] = {
        str(o["organization_id"]): o for o in organizations if isinstance(o, dict) and o.get("organization_id")
    }
    people_by_uid: Dict[str, Dict[str, Any]] = {
        str(p["person_uid"]): p for p in persons if isinstance(p, dict) and p.get("person_uid")
    }
    tenure_keys_by_uid: Dict[str, set[Tuple[str, str, str]]] = {}
    uid_by_cba_player_id: Dict[str, str] = {}
    for p in persons:
        if not isinstance(p, dict) or not p.get("person_uid"):
            continue
        uid = str(p["person_uid"])
        tenure_keys_by_uid[uid] = {
            (
                str(t.get("organization_id") or ""),
                str(t.get("season_start") or t.get("season") or ""),
                str(t.get("role") or ""),
            )
            for t in (p.get("role_tenures") or ())
            if isinstance(t, Mapping)
        }
        for link in p.get("record_links") or ():
            if isinstance(link, Mapping) and str(link.get("link_status") or "").lower() in {"same", "verified", "confirmed"}:
                rk = str(link.get("record_key") or "")
                if rk.startswith("cba_player_id:"):
                    uid_by_cba_player_id[rk.partition(":")[2].strip()] = uid

    # Collect unmerged / revoked record_keys and official player IDs (fail-closed supremacy)
    blocked_record_keys: set[str] = set()
    blocked_official_ids: set[str] = set()
    for row in (*unmerge_rows, *revocations):
        if not isinstance(row, Mapping):
            continue
        for k in ("record_key", "record_id", "link_id"):
            val = str(row.get(k) or "").strip()
            if val:
                blocked_record_keys.add(val)
        for k in ("player_uid", "cba_player_id", "external_id", "target_id"):
            val = str(row.get(k) or "").strip()
            if val:
                blocked_official_ids.add(val)

    # Index identity_registry.json: ONLY verified official CBA_OFFICIAL_<digits> players & links
    record_key_to_official: Dict[str, Tuple[str, str, str]] = {}
    official_players_by_uid: Dict[str, Tuple[str, Mapping[str, Any]]] = {}
    if isinstance(identity_registry, Mapping):
        for pl in identity_registry.get("players") or ():
            if not isinstance(pl, Mapping):
                continue
            puid = str(pl.get("player_uid") or "").strip()
            m_off = _CBA_OFFICIAL_ID_RE.fullmatch(puid)
            if not m_off:
                continue
            cid = str(pl.get("cba_player_id") or "").strip() or m_off.group(1)
            if cid and puid not in blocked_official_ids and cid not in blocked_official_ids:
                official_players_by_uid[puid] = (cid, pl)
        for link in identity_registry.get("record_links") or ():
            if not isinstance(link, Mapping):
                continue
            lstatus = str(link.get("link_status") or "").strip().lower()
            if lstatus not in {"same", "verified", "confirmed"}:
                continue
            rk = str(link.get("record_key") or "").strip()
            puid = str(link.get("player_uid") or "").strip()
            if not rk or rk in blocked_record_keys or puid not in official_players_by_uid:
                continue
            cid, pl = official_players_by_uid[puid]
            if not cid or cid in blocked_official_ids:
                continue
            cname = str(pl.get("canonical_name") or "").strip()
            record_key_to_official[rk] = (cid, puid, cname)

    verified_rows: List[Dict[str, Any]] = []
    undecided_by_org: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    lineage_inputs: List[Dict[str, Any]] = []

    for idx, raw in enumerate(domestic_csv_rows):
        if not isinstance(raw, Mapping):
            continue
        club_id = str(raw.get("club_id") or "").strip().lower()
        org_id = LEGACY_CLUB_ID_TO_ORG_ID.get(club_id)
        if not org_id:
            raw_org = str(raw.get("organization_id") or "").strip()
            if raw_org.startswith("ORG-CBA-"):
                org_id = raw_org
        if not org_id:
            from .club_registry import get_default_club_registry
            _c_off = str(raw.get("club_official") or "").strip()
            if _c_off:
                _res_c = get_default_club_registry().resolve_strict(_c_off)
                if _res_c.is_resolved and _res_c.organization_id:
                    org_id = _res_c.organization_id
        if not org_id:
            # Never silently drop unmapped clubs; record as UNMAPPED_CLUB so lineage gate fails closed
            unmapped_key = str(
                raw.get("record_key")
                or f"{raw.get('season', '')}|{club_id}|{idx}|{raw.get('player', '')}"
            ).strip()
            row_src_sha = str(raw.get("_source_sha256") or source_sha256 or hashlib.sha256(unmapped_key.encode("utf-8")).hexdigest())
            lineage_inputs.append(
                {
                    "input_id": unmapped_key,
                    "domain": "domestic_registration_csv",
                    "disposition": "UNMAPPED_CLUB",
                    "output_ids": [],
                    "source_sha256": row_src_sha,
                }
            )
            continue

        # Provision ORG-CBA-BAYI historical dissolved pavilion if referenced
        if org_id == "ORG-CBA-BAYI" and org_id not in orgs_by_id:
            bayi = dict(BAYI_HISTORICAL_ORG_PROFILE)
            bayi["aliases"] = list(bayi["aliases"])
            bayi["seasons"] = list(bayi["seasons"])
            organizations.append(bayi)
            orgs_by_id[org_id] = bayi

        # Record historical official club name as alias on organization
        club_official = str(raw.get("club_official") or "").strip()
        org_rec = orgs_by_id.get(org_id)
        if org_rec is not None and club_official:
            aliases = org_rec.setdefault("aliases", [])
            if isinstance(aliases, list) and club_official not in aliases and club_official != org_rec.get("canonical_name"):
                aliases.append(club_official)

        season = str(raw.get("season") or "").strip()
        player_name = str(raw.get("player") or "").strip()
        record_key = str(raw.get("record_key") or f"{season}|{club_id}|{idx}|{player_name}").strip()

        # 4-class null/unknown state evaluation (distinguish absent column vs blank cell)
        cat_col_present = "contract_category" in raw
        raw_cat = str(raw.get("contract_category") or "").strip()
        raw_former = str(raw.get("former_club") or "").strip()
        raw_term_official = str(raw.get("contract_term_official") or "").strip()
        raw_method = str(raw.get("registration_method") or "").strip()

        norm_fields = normalize_csv_contract_fields(
            raw_cat,
            raw_term_official,
            raw_former,
            registration_method=raw_method,
        )
        eff_cat = str(norm_fields["contract_category"] or "").strip()
        eff_former = str(norm_fields["former_club"] or "").strip()
        eff_term = str(norm_fields["contract_term"] or "").strip()

        if eff_cat:
            contract_cat_display = eff_cat
            cat_state = "VERIFIED_VALUE"
        elif (not cat_col_present) or (season in PRE_SALARY_CAP_SEASONS):
            contract_cat_display = null_state_display(
                "SOURCE_COLUMN_ABSENT", season=season, field_name="contract_category"
            )
            cat_state = "SOURCE_COLUMN_ABSENT"
        else:
            contract_cat_display = NULL_STATE_DISPLAY_ZH["SOURCE_CELL_BLANK"]
            cat_state = "SOURCE_CELL_BLANK"

        former_display = eff_former if eff_former else NULL_STATE_DISPLAY_ZH["SOURCE_CELL_BLANK"]

        bleed_anomaly = norm_fields["format_anomaly_detail"]
        if norm_fields["unrecoverable_bleed"]:
            resolved_expires_on = None
            resolved_term_raw: Optional[str] = NULL_STATE_DISPLAY_ZH["FORMAT_ANOMALY_PENDING_CHECK"]
        else:
            resolved_expires_on = validate_iso_date_or_none(eff_term)
            resolved_term_raw = eff_term or None

        raw_status = str(raw.get("registration_status") or "").strip()
        status_code, status_display = normalize_registration_status_zh(None, raw_status)

        raw_cov = str(raw.get("coverage_status") or "").strip().upper()
        coverage_display = NULL_STATE_DISPLAY_ZH["UNKNOWN"] if raw_cov == "UNKNOWN" else (raw_cov or NULL_STATE_DISPLAY_ZH["SOURCE_CELL_BLANK"])

        row_base = {
            "record_key": record_key,
            "season": season,
            "club_id": club_id,
            "organization_id": org_id,
            "club_official": club_official or (org_rec.get("canonical_name") if org_rec else ""),
            "organization_name": club_official or (org_rec.get("canonical_name") if org_rec else ""),
            "player": player_name,
            "player_name": player_name,
            "registration_stage": str(raw.get("registration_stage") or "").strip(),
            "registration_method": str(raw.get("registration_method") or "").strip(),
            "contract_category": eff_cat or None,
            "display_contract_category": contract_cat_display,
            "contract_category_null_state": cat_state,
            "contract_expires_on": resolved_expires_on,
            "contract_term_raw": resolved_term_raw,
            "former_club_raw": eff_former or None,
            "display_former_club": former_display,
            "notice_deadline_raw": str(raw.get("notice_deadline") or "").strip() or None,
            "registration_status": status_code,
            "registration_status_raw": raw_status,
            "display_status": status_display,
            "display_coverage_status": coverage_display,
            "remarks": str(raw.get("remarks") or "").strip(),
            "source_url": str(raw.get("source_url") or "").strip() or None,
            "raw_sha256": str(raw.get("_source_sha256") or source_sha256 or hashlib.sha256(record_key.encode("utf-8")).hexdigest()),
            "role": "PLAYER",
            "registration_type": "DOMESTIC",
        }
        if bleed_anomaly is not None:
            row_base["format_anomaly"] = "FORMAT_ANOMALY_PENDING_CHECK"
            row_base["format_anomaly_detail"] = bleed_anomaly
            row_base["format_anomaly_audit_note"] = norm_fields["audit_note"]
            row_base["contract_term_original_raw"] = raw_term_official

        official_match = record_key_to_official.get(record_key)
        if official_match is not None:
            cba_pid, _official_uid, official_name = official_match
            pers_uid = uid_by_cba_player_id.get(cba_pid)
            if not pers_uid:
                pers_uid = deterministic_official_pers_uid(cba_pid)
                uid_by_cba_player_id[cba_pid] = pers_uid
            person = people_by_uid.get(pers_uid)
            if person is None:
                person = {
                    "person_uid": pers_uid,
                    "canonical_name": official_name or player_name,
                    "aliases": [],
                    "status": "ACTIVE",
                    "primary_role": "PLAYER",
                    "roles": ["PLAYER"],
                    "record_links": [{"record_key": f"cba_player_id:{cba_pid}", "link_status": "same"}],
                    "role_tenures": [],
                }
                persons.append(person)
                people_by_uid[pers_uid] = person
            tenures = person.setdefault("role_tenures", [])
            t_key = (org_id, season, "PLAYER")
            seen_t = tenure_keys_by_uid.setdefault(pers_uid, set())
            if t_key not in seen_t:
                seen_t.add(t_key)
                tenures.append(
                    {
                        "organization_id": org_id,
                        "organization_name": club_official or (org_rec.get("canonical_name") if org_rec else ""),
                        "club": club_official or (org_rec.get("canonical_name") if org_rec else ""),
                        "season_start": season,
                        "season_end": season,
                        "role": "PLAYER",
                        "display_status": status_display,
                        "contract_category": raw_cat or None,
                        "display_contract_category": contract_cat_display,
                    }
                )
            verified_row = dict(row_base, person_uid=pers_uid, player_uid=pers_uid, identity_track="VERIFIED_PERS")
            verified_rows.append(verified_row)
            lineage_inputs.append(
                {
                    "input_id": record_key,
                    "domain": "domestic_registration_csv",
                    "disposition": "PROJECTED_ACTIVE",
                    "output_ids": [f"person:{pers_uid}", f"club:{org_id}"],
                    "source_sha256": row_base["raw_sha256"],
                }
            )
        else:
            # UNDECIDED track: plain-text in club historical roster, 0 guessed person cards
            undecided_row = dict(row_base, identity_track="UNDECIDED")
            undecided_by_org[org_id].append(undecided_row)
            lineage_inputs.append(
                {
                    "input_id": record_key,
                    "domain": "domestic_registration_csv",
                    "disposition": "PROJECTED_ACTIVE",
                    "output_ids": [f"club_historical_roster:{org_id}:{record_key}"],
                    "source_sha256": row_base["raw_sha256"],
                }
            )

    return verified_rows, dict(undecided_by_org), lineage_inputs


# ---------------------------------------------------------------------------
# 7. Bidirectional 100% Lineage Accounting Ledger Builder
# ---------------------------------------------------------------------------

VALID_DISPOSITIONS = (
    "PROJECTED_ACTIVE",
    "TEMPORAL_SUPERSEDED",
    "ABSORBED_SAME_EVENT",
    "ISOLATED_CONFLICT",
    "CANDIDATE_HELD",
    "EXPIRED_TTL",
    "RESTRICTED",
)


def build_lineage_accounting_ledger(
    input_entries: Sequence[Mapping[str, Any]],
    output_entries: Sequence[Mapping[str, Any]],
) -> LineageAccountingLedger:
    """Build strictly verified 100% bidirectional lineage ledger (both input->output and output->input)."""
    disp_counts: Counter[str] = Counter({d: 0 for d in VALID_DISPOSITIONS})
    output_id_set: set[str] = set()
    for out in output_entries:
        oid = str(out.get("output_id") or "").strip()
        if oid:
            output_id_set.add(oid)

    norm_inputs: List[Dict[str, Any]] = []
    input_sha_by_id: Dict[str, str] = {}
    seen_input_ids: set[str] = set()
    accounted = 0
    for item in input_entries:
        in_id = str(item.get("input_id") or "").strip()
        disp = str(item.get("disposition") or "").strip()
        src_sha = str(item.get("source_sha256") or "").strip().lower()
        out_ids = [str(x).strip() for x in (item.get("output_ids") or ()) if str(x).strip()]
        is_unique = bool(in_id) and in_id not in seen_input_ids
        if in_id:
            seen_input_ids.add(in_id)
        forward_ok = True
        if disp == "PROJECTED_ACTIVE":
            forward_ok = bool(out_ids) and all(oid in output_id_set for oid in out_ids)
        valid_input = bool(
            is_unique
            and disp in VALID_DISPOSITIONS
            and _SHA256_RE.fullmatch(src_sha)
            and forward_ok
        )
        if valid_input:
            disp_counts[disp] += 1
            accounted += 1
            input_sha_by_id[in_id] = src_sha
        norm_inputs.append(
            {
                "input_id": in_id,
                "domain": str(item.get("domain") or ""),
                "disposition": disp,
                "output_ids": out_ids,
                "source_sha256": src_sha,
                "accounted": valid_input,
            }
        )

    norm_outputs: List[Dict[str, Any]] = []
    seen_output_ids: set[str] = set()
    traced = 0
    for out in output_entries:
        out_id = str(out.get("output_id") or "").strip()
        is_unique_out = bool(out_id) and out_id not in seen_output_ids
        if out_id:
            seen_output_ids.add(out_id)
        src_ids = [str(x).strip() for x in (out.get("source_input_ids") or ()) if str(x).strip()]
        src_shas = [str(x).strip().lower() for x in (out.get("source_sha256s") or ()) if str(x).strip()]
        sha_set = set(src_shas)
        is_traced = bool(
            is_unique_out
            and src_ids
            and src_shas
            and all(
                sid in input_sha_by_id
                and _SHA256_RE.fullmatch(input_sha_by_id[sid])
                and input_sha_by_id[sid] in sha_set
                for sid in src_ids
            )
        )
        if is_traced:
            traced += 1
        norm_outputs.append(
            {
                "output_id": out_id,
                "domain": str(out.get("domain") or ""),
                "source_input_ids": src_ids,
                "source_sha256s": src_shas,
                "traced": is_traced,
            }
        )

    summary = {
        "total_inputs": len(norm_inputs),
        "accounted_inputs": accounted,
        "unaccounted_inputs": len(norm_inputs) - accounted,
        "total_outputs": len(norm_outputs),
        "traced_outputs": traced,
        "orphan_outputs": len(norm_outputs) - traced,
        "disposition_counts": dict(disp_counts),
    }
    return LineageAccountingLedger(
        schema="cba-kb.lineage-accounting-ledger.v1",
        summary=summary,
        input_entries=tuple(norm_inputs),
        output_entries=tuple(norm_outputs),
    )


_CN_DATE_RE = re.compile(r"^\s*(\d{4})\s*[年/\-]\s*(\d{1,2})\s*[月/\-]\s*(\d{1,2})\s*日?\s*$")
_PLACEHOLDER_MARKERS = frozenset({"", "/", "-", "—", "–", "none", "null", "n/a", "未记录", "source_cell_blank", "source_column_absent", "unknown"})


def normalize_cn_date_to_iso(value: Any) -> Optional[str]:
    """Normalize ISO / slash / Chinese dates (`2028年7月31日`) to `YYYY-MM-DD`, else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    iso = validate_iso_date_or_none(text)
    if iso is not None:
        return iso
    m = _CN_DATE_RE.match(text)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def _clean_display_field(value: Any) -> str:
    text = str(value or "").strip()
    if text.casefold() in _PLACEHOLDER_MARKERS:
        return ""
    return text


_CLUB_NAME_TO_ORG_ID: Dict[str, str] = {}
for _oid_k, _names_k in ORG_ID_TO_HISTORICAL_NAMES.items():
    for _nm_k in _names_k:
        _CLUB_NAME_TO_ORG_ID[_nm_k.strip().casefold()] = _oid_k


def _normalize_org_key_for_dedup(row: Mapping[str, Any]) -> str:
    """Resolve organization_id strictly via unified ClubRegistry (zero bidirectional substring matching)."""
    from .club_registry import get_default_club_registry

    oid = str(row.get("organization_id") or "").strip().upper()
    if oid.startswith("ORG-CBA-"):
        return oid
    cid = str(row.get("club_id") or "").strip().lower()
    if cid in LEGACY_CLUB_ID_TO_ORG_ID:
        return LEGACY_CLUB_ID_TO_ORG_ID[cid]
    reg = get_default_club_registry()
    season = str(row.get("season") or "").strip() or None
    for k in ("club_official", "organization_name", "club"):
        raw = str(row.get(k) or "").strip()
        if not raw:
            continue
        res = reg.resolve_strict(raw, season=season)
        if res.is_resolved and res.organization_id:
            return res.organization_id
    return (oid or cid or str(row.get("club_official") or row.get("club") or "").strip().casefold())


_FLEX_DATE_RE = re.compile(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})")


def _parse_published_date(value: Any) -> Optional[date]:
    """Parse standard ISO YYYY-MM-DD or legacy YYYY-M-D date strings into a real `date`."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    iso = _parse_observed_date(text)
    if iso is not None:
        return iso
    m = _FLEX_DATE_RE.search(text)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _row_field_state(row: Mapping[str, Any], field_name: str) -> str:
    states = row.get("field_states")
    if isinstance(states, Mapping):
        st = str(states.get(field_name) or "").strip().upper()
        if st:
            return st
    if field_name == "contract_category":
        st = str(row.get("contract_category_null_state") or "").strip().upper()
        if st:
            return st
    return ""


def collect_person_registration_history(
    person_uid: str,
    master_rows: Sequence[Mapping[str, Any]],
    foreign_rows: Sequence[Mapping[str, Any]],
    roster_ledger: Sequence[Mapping[str, Any]],
    *,
    registry: Optional[ClubRegistry] = None,
) -> List[Dict[str, Any]]:
    """Collect deduplicated, reverse-chronological registration history for `person_uid`."""
    uid = str(person_uid or "").strip()
    if not uid:
        return []
    from .club_registry import get_default_club_registry

    reg = registry or get_default_club_registry()
    merged: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    base_keys_present: Dict[Tuple[str, str], List[Tuple[str, str, str]]] = {}

    def _ingest(rows: Sequence[Mapping[str, Any]], source_kind: str) -> None:
        for r in rows or ():
            if not isinstance(r, Mapping):
                continue
            r_uid = str(r.get("person_uid") or r.get("player_uid") or "").strip()
            if r_uid != uid:
                continue
            season = str(r.get("season") or "").strip()
            if not season or not re.match(r"^\d{4}[-–]\d{4}$", season):
                continue
            season = season.replace("–", "-")
            raw_club = str(
                r.get("organization_id")
                or r.get("club_official")
                or r.get("club")
                or r.get("organization_name")
                or ""
            ).strip()
            res = reg.resolve_strict(raw_club, season=season) if raw_club else None
            oid = (res.organization_id if (res and res.is_resolved and res.organization_id) else raw_club) or ""
            club_disp = str(
                r.get("club_official")
                or r.get("organization_name")
                or r.get("club")
                or (reg.get_candidate(oid).canonical_name if reg.get_candidate(oid) else "")
                or ""
            ).strip()
            if club_disp.startswith("ORG-CBA-"):
                cand = reg.get_candidate(club_disp)
                club_disp = cand.canonical_name if cand else "未记录"
            if not oid and not club_disp:
                continue
            base_key = (season, oid or club_disp)
            method = str(r.get("registration_method") or r.get("registration_stage") or "").strip()
            cat = str(r.get("contract_category") or r.get("display_contract_category") or "").strip()
            term = str(r.get("contract_expires_on") or r.get("contract_term_raw") or r.get("contract_term_official") or "").strip()
            former = str(r.get("former_club_raw") or r.get("former_club") or "").strip()
            status = str(r.get("display_status") or r.get("registration_status") or r.get("status") or "注册完成").strip()
            if status in ("ACTIVE", "RETAINED", "JOINED", "REGISTERED"):
                status = "注册完成"
            event_date = str(r.get("effective_at") or r.get("published_at") or "").strip()[:10]
            rec_id = str(r.get("record_id") or r.get("registration_id") or "").strip()
            if source_kind == "ledger" and base_key in base_keys_present:
                existing_key = base_keys_present[base_key][0]
                existing = merged[existing_key]
                if club_disp and (not existing["club"] or existing["club"] == existing["organization_id"]):
                    existing["club"] = club_disp
                if method and existing["registration_method"] in ("", "常规注册"):
                    existing["registration_method"] = method
                if cat and existing["contract_category"] in ("", "未公示"):
                    existing["contract_category"] = cat
                if term and existing["contract_term"] in ("", "未公示"):
                    existing["contract_term"] = term
                if former and existing["former_club"] in ("", "—"):
                    existing["former_club"] = former
                if status and existing["status"] in ("", "待核实"):
                    existing["status"] = status
                continue

            ev_sig = "|".join([
                cat or ("FOREIGN" if source_kind == "foreign" else ""),
                term,
                method or "常规注册",
                former,
                status,
                event_date,
                rec_id,
            ])
            key = (season, oid or club_disp, ev_sig)
            existing = merged.get(key)
            if existing is None:
                merged[key] = {
                    "season": season,
                    "organization_id": oid,
                    "club": club_disp or "未记录",
                    "registration_method": method or "常规注册",
                    "contract_category": cat or ("外籍球员" if source_kind == "foreign" or r.get("registration_type") == "FOREIGN" else "未公示"),
                    "contract_term": term or "未公示",
                    "former_club": former or "—",
                    "status": status,
                }
                base_keys_present.setdefault(base_key, []).append(key)
            else:
                if club_disp and (not existing["club"] or existing["club"] == existing["organization_id"]):
                    existing["club"] = club_disp
                if method and existing["registration_method"] in ("", "常规注册"):
                    existing["registration_method"] = method
                if cat and existing["contract_category"] in ("", "未公示"):
                    existing["contract_category"] = cat
                if term and existing["contract_term"] in ("", "未公示"):
                    existing["contract_term"] = term
                if former and existing["former_club"] in ("", "—"):
                    existing["former_club"] = former
                if status and existing["status"] in ("", "待核实"):
                    existing["status"] = status

    _ingest(master_rows, "domestic")
    _ingest(foreign_rows, "foreign")
    _ingest(roster_ledger, "ledger")

    out = list(merged.values())
    out.sort(key=lambda item: (item["season"], item["organization_id"]), reverse=True)
    return out


def deduplicate_cross_source_domestic_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    fallback_sha256: str = "",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deduplicate cross-source same-event domestic rows while preserving temporal timelines.

    Returns `(deduped_rows, absorbed_ledger_inputs, conflicts)`.
    - Normalizes Chinese dates (`2028年7月31日` -> `2028-07-31`) and `/` placeholders.
    - Never merges two distinct `PERS-*` UIDs.
    - Preserves distinct same-season temporal registration events (e.g. Aug REGISTERED ->
      Sep CANCELLED -> Oct REGISTERED) instead of collapsing by status alone.
    - Ranks candidates by explicit ISO date + source authority (never `len(published_at)`).
    - NEVER splices contract fields across disagreeing or OBSERVED_EMPTY sources; only
      backfills when winner field state is explicitly `SOURCE_COLUMN_ABSENT` on the same event.
    - Records disagreements in both `conflicts` and `winner["field_conflicts"]`.
    """
    buckets: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = {}
    bucket_order: List[Tuple[str, str, str, str]] = []
    passthrough: List[Dict[str, Any]] = []

    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        row = dict(raw)
        iso_exp = normalize_cn_date_to_iso(row.get("contract_expires_on")) or normalize_cn_date_to_iso(
            row.get("contract_term_raw")
        )
        if iso_exp:
            row["contract_expires_on"] = iso_exp
        for fk in ("former_club_raw", "former_club", "display_former_club"):
            if fk in row and str(row.get(fk) or "").strip() == "/":
                row[fk] = "未记录"

        org_k = _normalize_org_key_for_dedup(row)
        season = str(row.get("season") or "").strip()
        pname = str(row.get("player") or row.get("player_name") or row.get("player_zh") or row.get("canonical_name") or "").strip().casefold()
        if not (org_k and season and pname):
            passthrough.append(row)
            continue
        st_code, _st_zh = normalize_registration_status_zh(
            row.get("status_code") or row.get("registration_status"),
            row.get("display_status") or row.get("registration_status_raw") or row.get("registration_status"),
        )
        bkey = (org_k, season, pname, st_code)
        if bkey not in buckets:
            buckets[bkey] = []
            bucket_order.append(bkey)
        buckets[bkey].append(row)

    deduped: List[Dict[str, Any]] = list(passthrough)
    absorbed_inputs: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []

    def _completeness_score(r: Mapping[str, Any]) -> Tuple[int, int, int, int, int, int, int]:
        uid = str(r.get("person_uid") or r.get("player_uid") or "").strip()
        has_pers = 1 if uid.startswith("PERS-") else 0
        parsed_dt = _parse_published_date(r.get("published_at") or r.get("effective_at"))
        has_date = 1 if parsed_dt is not None else 0
        date_ord = parsed_dt.toordinal() if parsed_dt is not None else 0
        raw_prio = r.get("source_priority")
        try:
            neg_prio = -int(raw_prio) if raw_prio is not None else -100
        except (TypeError, ValueError):
            neg_prio = -100
        is_coll = 1 if r.get("collector_registration") else 0
        has_cat = 1 if _clean_display_field(r.get("contract_category") or r.get("display_contract_category")) else 0
        has_iso = 1 if normalize_cn_date_to_iso(r.get("contract_expires_on")) else 0
        has_term = 1 if _clean_display_field(r.get("contract_term_raw")) else 0
        has_extra = sum(
            1
            for k in ("registration_method", "former_club_raw", "former_club", "source_url")
            if _clean_display_field(r.get(k))
        )
        return (has_pers, has_date, date_ord, neg_prio, is_coll, has_cat + has_iso, has_term + has_extra)

    def _partition_temporal_events(part: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
        """Split a same-status bucket into distinct temporal registration events.

        Each group tracks all known parsed dates (`group_dates`). Two rows with distinct
        valid `published_at`/`effective_at` dates are NEVER merged into one event, even
        when a dateless row appears first in the input stream.
        """
        event_groups: List[List[Dict[str, Any]]] = []
        group_dates_list: List[set[date]] = []
        for r in part:
            r_dt = _parse_published_date(r.get("published_at") or r.get("effective_at"))
            placed = False
            for grp, g_dates in zip(event_groups, group_dates_list):
                if r_dt is None:
                    # A dateless row may attach to the first existing group without bridging distinct dates
                    grp.append(r)
                    placed = True
                    break
                if not g_dates or g_dates == {r_dt}:
                    grp.append(r)
                    g_dates.add(r_dt)
                    placed = True
                    break
            if not placed:
                event_groups.append([r])
                group_dates_list.append({r_dt} if r_dt is not None else set())
        return event_groups

    for bkey in bucket_order:
        group = buckets[bkey]
        if len(group) == 1:
            deduped.append(group[0])
            continue

        pers_uids = {
            str(r.get("person_uid") or r.get("player_uid") or "").strip()
            for r in group
            if str(r.get("person_uid") or r.get("player_uid") or "").strip().startswith("PERS-")
        }
        if len(pers_uids) > 1:
            subgroups: Dict[str, List[Dict[str, Any]]] = {}
            for r in group:
                u = str(r.get("person_uid") or r.get("player_uid") or "").strip()
                subgroups.setdefault(u, []).append(r)
            uid_parts = list(subgroups.values())
        else:
            uid_parts = [group]

        for uid_part in uid_parts:
            event_parts = _partition_temporal_events(uid_part)
            is_multi_event = len(event_parts) > 1
            event_parts.sort(
                key=lambda grp: max((_completeness_score(r)[2] for r in grp), default=0),
                reverse=True,
            )
            for ev_idx, part in enumerate(event_parts):
                if len(part) == 1:
                    single = dict(part[0])
                    if is_multi_event:
                        single["temporal_retention"] = "TEMPORAL_TIMELINE_RETAINED"
                        single["is_current_active"] = (ev_idx == 0)
                    deduped.append(single)
                    continue
                ranked = sorted(part, key=_completeness_score, reverse=True)
                winner = dict(ranked[0])
                win_cat = _clean_display_field(winner.get("contract_category") or winner.get("display_contract_category"))
                win_exp = normalize_cn_date_to_iso(winner.get("contract_expires_on")) or ""
                win_cat_state = _row_field_state(winner, "contract_category")
                win_exp_state = _row_field_state(winner, "contract_expires_on")
                win_refs: List[str] = []
                winner_conflicts: List[Dict[str, Any]] = list(winner.get("field_conflicts") or [])
                for r in ranked:
                    su = _clean_display_field(r.get("source_url"))
                    if su and su not in win_refs:
                        win_refs.append(su)

                for idx_other, other in enumerate(ranked[1:], 1):
                    oth_cat = _clean_display_field(other.get("contract_category") or other.get("display_contract_category"))
                    oth_exp = normalize_cn_date_to_iso(other.get("contract_expires_on")) or ""
                    exp_conflicts = bool(win_exp and oth_exp and win_exp != oth_exp)
                    cat_conflicts = bool(win_cat and oth_cat and win_cat != oth_cat)
                    cat_obs_empty_vs_val = bool(
                        not win_cat and oth_cat and win_cat_state in {"OBSERVED_EMPTY", "SOURCE_CELL_BLANK"}
                    )
                    exp_obs_empty_vs_val = bool(
                        not win_exp and oth_exp and win_exp_state in {"OBSERVED_EMPTY", "SOURCE_CELL_BLANK"}
                    )

                    if exp_conflicts or cat_conflicts or cat_obs_empty_vs_val or exp_obs_empty_vs_val:
                        conflict_rec = {
                            "conflict_id": f"CROSS_SOURCE_CONFLICT:{bkey[0]}:{bkey[1]}:{bkey[2]}:{idx_other}",
                            "organization_id": bkey[0],
                            "season": bkey[1],
                            "player": winner.get("player") or winner.get("player_name"),
                            "person_uid": winner.get("person_uid") or winner.get("player_uid"),
                            "winner_contract_category": win_cat or None,
                            "winner_contract_expires_on": win_exp or None,
                            "challenger_contract_category": oth_cat or None,
                            "challenger_contract_expires_on": oth_exp or None,
                            "reason": "CROSS_SOURCE_SAME_SEASON_CONTRACT_DIFF",
                        }
                        conflicts.append(conflict_rec)
                        winner_conflicts.append(conflict_rec)

                    for ek in (
                        "person_uid",
                        "player_uid",
                        "registration_method",
                        "registration_stage",
                        "former_club_raw",
                        "former_club",
                        "source_url",
                        "published_at",
                        "effective_at",
                    ):
                        if not _clean_display_field(winner.get(ek)) and _clean_display_field(other.get(ek)):
                            winner[ek] = other[ek]

                    if not win_cat and oth_cat and not exp_conflicts and win_cat_state == "SOURCE_COLUMN_ABSENT":
                        winner["contract_category"] = oth_cat
                        win_cat = oth_cat
                    if not win_exp and oth_exp and not cat_conflicts and win_exp_state == "SOURCE_COLUMN_ABSENT":
                        winner["contract_expires_on"] = oth_exp
                        win_exp = oth_exp

                    if str(winner.get("person_uid") or "").startswith("PERS-"):
                        winner["identity_track"] = "VERIFIED"

                    sha = str(other.get("_source_sha256") or fallback_sha256 or "").strip()
                    rk = str(other.get("record_key") or other.get("record_id") or f"cross_source:{bkey[0]}:{bkey[1]}:{bkey[2]}:{idx_other}").strip()
                    absorbed_inputs.append(
                        {
                            "input_id": f"absorbed_domestic:{rk}:{idx_other}",
                            "domain": "cross_source_domestic_dedup",
                            "disposition": "ABSORBED_SAME_EVENT",
                            "output_ids": [],
                            "source_sha256": sha,
                        }
                    )
                if win_refs:
                    winner["merged_source_urls"] = win_refs
                if winner_conflicts:
                    winner["field_conflicts"] = winner_conflicts
                if is_multi_event:
                    winner["temporal_retention"] = "TEMPORAL_TIMELINE_RETAINED"
                    winner["is_current_active"] = (ev_idx == 0)
                deduped.append(winner)

    return deduped, absorbed_inputs, conflicts


_HAN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def clean_foreign_english_name(value: Any, *, zh_name: Any = None) -> Optional[str]:
    """Enforce alphabet domain guard on foreign player English name: reject Han chars or Chinese copies."""
    cleaned = _clean_display_field(value)
    if not cleaned:
        return None
    if _HAN_CHAR_RE.search(cleaned):
        return None
    zh_clean = _clean_display_field(zh_name)
    if zh_clean and cleaned.casefold() == zh_clean.casefold():
        return None
    return cleaned


def deduplicate_cross_source_foreign_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    fallback_sha256: str = "",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deduplicate cross-source same-season foreign player rows, enriching EN name / position / jersey.

    Eliminates empty `- / - / -` duplicate shells while preserving all non-empty attributes
    and accounting absorbed rows as `ABSORBED_SAME_EVENT`.
    """
    buckets: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    bucket_order: List[Tuple[str, str, str]] = []
    passthrough: List[Dict[str, Any]] = []

    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        row = dict(raw)
        org_k = _normalize_org_key_for_dedup(row)
        if org_k.startswith("ORG-CBA-") and not str(row.get("organization_id") or "").strip():
            row["organization_id"] = org_k
        pzh_raw = str(row.get("player_zh") or row.get("canonical_name") or row.get("player_name") or "").strip()
        for en_key in ("player_en", "player_name_en"):
            if en_key in row:
                row[en_key] = clean_foreign_english_name(row.get(en_key), zh_name=pzh_raw)
        if row.get("player") and clean_foreign_english_name(row.get("player"), zh_name=pzh_raw) is None:
            if not pzh_raw:
                pzh_raw = str(row["player"]).strip()
                row["player_zh"] = pzh_raw
        season = str(row.get("season") or "").strip()
        pzh = pzh_raw.casefold()
        pen = str(clean_foreign_english_name(row.get("player_en") or row.get("player_name_en") or row.get("player"), zh_name=pzh_raw) or "").casefold()
        name_k = pzh or pen
        if not (org_k and season and name_k):
            passthrough.append(row)
            continue
        bkey = (org_k, season, name_k)
        if bkey not in buckets:
            buckets[bkey] = []
            bucket_order.append(bkey)
        buckets[bkey].append(row)

    deduped: List[Dict[str, Any]] = list(passthrough)
    absorbed_inputs: List[Dict[str, Any]] = []

    def _foreign_score(r: Mapping[str, Any]) -> Tuple[int, int, int]:
        filled = sum(
            1
            for k in ("player_en", "player_name_en", "position", "jersey_number", "nationality")
            if _clean_display_field(r.get(k))
            and (k not in ("player_en", "player_name_en") or clean_foreign_english_name(r.get(k)) is not None)
        )
        has_pers = 1 if str(r.get("person_uid") or r.get("player_uid") or "").startswith("PERS-") else 0
        is_coll = 1 if r.get("collector_registration") else 0
        return (filled, has_pers, is_coll)

    for bkey in bucket_order:
        group = buckets[bkey]
        if len(group) == 1:
            deduped.append(group[0])
            continue
        ranked = sorted(group, key=_foreign_score, reverse=True)
        winner = dict(ranked[0])
        for idx_other, other in enumerate(ranked[1:], 1):
            for ek in (
                "organization_id",
                "person_uid",
                "player_uid",
                "player_zh",
                "canonical_name",
                "player_en",
                "player_name_en",
                "position",
                "jersey_number",
                "nationality",
                "published_at",
                "effective_at",
                "source_url",
            ):
                if ek in ("player_en", "player_name_en"):
                    win_en = clean_foreign_english_name(winner.get(ek), zh_name=winner.get("player_zh"))
                    oth_en = clean_foreign_english_name(other.get(ek), zh_name=winner.get("player_zh") or other.get("player_zh"))
                    if win_en is None and oth_en is not None:
                        winner[ek] = oth_en
                elif not _clean_display_field(winner.get(ek)) and _clean_display_field(other.get(ek)):
                    winner[ek] = other[ek]
            sha = str(other.get("_source_sha256") or fallback_sha256 or "").strip()
            absorbed_inputs.append(
                {
                    "input_id": f"absorbed_foreign:{bkey[0]}:{bkey[1]}:{bkey[2]}:{idx_other}",
                    "domain": "cross_source_foreign_dedup",
                    "disposition": "ABSORBED_SAME_EVENT",
                    "output_ids": [],
                    "source_sha256": sha,
                }
            )
        deduped.append(winner)

    return deduped, absorbed_inputs
