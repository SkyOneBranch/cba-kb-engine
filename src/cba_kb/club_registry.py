"""REQ-261 (v2.6.1) Unified ClubRegistry — single authoritative CBA club name resolver.

Eliminates bidirectional substring (`a in b or b in a`) matching across the codebase.
Supports all 6 club name classes across 21 clubs (20 active + historical Bayi) with strict
layering between ingestion (`resolve_strict`) and user search (`resolve_search`).

Pure Python standard library; zero third-party dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

_SEASON_RE = re.compile(r"^(\d{4})-(\d{4})$")
_WS_PUNCT_RE = re.compile(r"[\s·•\-_/()（）【】\[\].,，。]+")


def _norm(text: Any) -> str:
    raw = str(text or "").strip().casefold()
    if not raw:
        return ""
    return _WS_PUNCT_RE.sub("", raw)


def _season_start_year(season: Optional[str]) -> Optional[int]:
    if not season:
        return None
    m = _SEASON_RE.match(str(season).strip())
    if not m:
        return None
    return int(m.group(1))


def _levenshtein_1_or_more(a: str, b: str) -> int:
    """Fast edit distance capped at 2 (returns 0, 1, or 2+)."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return 2
    if la == lb:
        diffs = sum(1 for ca, cb in zip(a, b) if ca != cb)
        return diffs if diffs <= 1 else 2
    # Insertion / deletion of 1 char
    shorter, longer = (a, b) if la < lb else (b, a)
    i = j = diffs = 0
    while i < len(shorter) and j < len(longer):
        if shorter[i] == longer[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return 2
            j += 1
    return 1


@dataclass(frozen=True)
class ClubCandidate:
    organization_id: str
    canonical_name: str
    short_name: str
    status: str = "ACTIVE"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "organization_id": self.organization_id,
            "canonical_name": self.canonical_name,
            "short_name": self.short_name,
            "status": self.status,
        }


@dataclass(frozen=True)
class ClubResolution:
    status: str  # "RESOLVED" | "AMBIGUOUS" | "UNRESOLVED"
    organization_id: Optional[str] = None
    canonical_name: Optional[str] = None
    short_name: Optional[str] = None
    match_kind: Optional[str] = None  # exact | alias | sponsor | predecessor | typo | pinyin | fuzzy
    correction_notice: Optional[str] = None
    candidates: Tuple[ClubCandidate, ...] = ()

    @property
    def is_resolved(self) -> bool:
        return self.status == "RESOLVED" and bool(self.organization_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "organization_id": self.organization_id,
            "canonical_name": self.canonical_name,
            "short_name": self.short_name,
            "match_kind": self.match_kind,
            "correction_notice": self.correction_notice,
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(frozen=True)
class _ClubSpec:
    organization_id: str
    legacy_id: str
    canonical_name: str
    short_name: str
    legal_names: Tuple[str, ...]
    short_names: Tuple[str, ...]
    mascots: Tuple[str, ...]
    sponsors: Tuple[Tuple[str, Optional[int], Optional[int]], ...]  # (name, start_year, end_year)
    predecessors: Tuple[str, ...]
    pinyins: Tuple[str, ...]
    status: str = "ACTIVE"
    name_history: Tuple[Tuple[str, str, str, str], ...] = ()  # (era, club_name, home_city, note)
    youth_affiliate: str = ""


# Authoritative 21-club registry (20 active + ORG-CBA-BAYI historical dissolved)
_CLUB_SPECS: Tuple[_ClubSpec, ...] = (
    _ClubSpec(
        organization_id="ORG-CBA-GUANGDONG",
        legacy_id="guangdong_hongyuan",
        canonical_name="广东东阳光",
        short_name="广东",
        legal_names=("广东宏远篮球俱乐部", "广东宏远华南虎俱乐部", "广东宏远华南虎篮球俱乐部"),
        short_names=("广东", "宏远", "广东宏远"),
        mascots=("华南虎", "广东华南虎"),
        sponsors=(
            ("东莞银行", 2008, 2020),
            ("广东东莞银行", 2008, 2020),
            ("大益茶", 2020, 2023),
            ("东莞大益", 2020, 2023),
            ("广东东莞大益", 2020, 2023),
            ("昊铂", 2023, 2025),
            ("广东昊铂", 2023, 2025),
            ("东阳光", 2024, 2030),
            ("广东东阳光", 2024, 2030),
        ),
        predecessors=("广东宏远",),
        pinyins=("guangdong", "gd", "gdhy", "guangdonghongyuan", "gddyg", "huananhu"),
        name_history=(
            ("1993–1995", "广东宏远队", "东莞", "俱乐部成立，CBA 元年创始球队之一"),
            ("1995–2020", "广东宏远华南虎俱乐部", "东莞", "十一次夺得 CBA 总冠军"),
            ("2020–至今", "广东宏远华南虎篮球俱乐部", "东莞", "现以“广东东阳光”冠名参赛"),
        ),
        youth_affiliate="广东宏远青年队",
    ),
    _ClubSpec(
        organization_id="ORG-CBA-SHENZHEN",
        legacy_id="shenzhen_xinshiji",
        canonical_name="深圳马可波罗",
        short_name="深圳",
        legal_names=("深圳新世纪烈豹篮球俱乐部", "深圳新世纪篮球俱乐部", "深圳新世纪领航者篮球俱乐部"),
        short_names=("深圳", "新世纪", "深圳新世纪"),
        mascots=("烈豹（2019–2021 曾用中性名：领航者）", "烈豹", "深圳烈豹", "领航者", "深圳领航者", "新世纪烈豹"),
        sponsors=(
            ("马可波罗", 2005, 2030),
            ("深圳马可波罗", 2015, 2030),
            ("深圳烈豹", 2015, 2030),
            ("东莞新世纪", 2003, 2014),
            ("东莞马可波罗", 2005, 2014),
            ("东莞烈豹", 2005, 2014),
            ("湖北马可波罗", 1995, 2002),
            ("湖北新世纪", 1995, 2002),
        ),
        predecessors=("东莞新世纪", "东莞马可波罗", "东莞烈豹", "湖北马可波罗", "湖北新世纪"),
        pinyins=("shenzhen", "sz", "szlb", "szxsj", "shenzhenliebao", "shenzhenxinshiji", "makeboluo"),
        name_history=(
            ("1995–2003", "湖北新世纪", "湖北", "俱乐部前身，早期征战乙级/NBL"),
            ("2003–2015", "东莞新世纪烈豹", "东莞", "2005 年升入 CBA，主场设于东莞大朗"),
            ("2015–2019", "深圳新世纪烈豹", "深圳", "主体迁至深圳龙岗大运中心"),
            ("2019–2021", "深圳新世纪领航者", "深圳", "一度启用“领航者”中性队标名"),
            ("2021–至今", "深圳新世纪烈豹篮球俱乐部", "深圳", "恢复“烈豹”队标，现冠名深圳马可波罗"),
        ),
        youth_affiliate="深圳新世纪青年队",
    ),
    _ClubSpec(
        organization_id="ORG-CBA-BEIJING",
        legacy_id="beijing_shougang",
        canonical_name="北京北汽",
        short_name="北京首钢",
        legal_names=("北京首钢篮球俱乐部", "北京首钢霹雳鸭篮球俱乐部"),
        short_names=("北京首钢", "首钢", "北京男篮"),
        mascots=("霹雳鸭", "北京鸭", "首钢鸭"),
        sponsors=(
            ("北京北汽", 2023, 2030),
            ("北汽", 2023, 2030),
            ("北京金隅", 2006, 2014),
            ("北京首钢", 2014, 2025),
        ),
        predecessors=("北京金隅", "北京万丰奥特"),
        pinyins=("beijingshougang", "bjsg", "shougang", "beijingbeiqi", "bjbq", "beiqi"),
        name_history=(
            ("1956–1995", "北京男篮", "北京", "CBA 元年创始球队"),
            ("1995–2014", "北京首钢（金隅）", "北京", "2011–2014 两次夺得 CBA 总冠军"),
            ("2014–2023", "北京首钢", "北京", "2014–2015 夺得队史第三冠"),
            ("2023–至今", "北京首钢篮球俱乐部", "北京", "现以“北京北汽”冠名参赛"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-BEIKONG",
        legacy_id="beijing_konggu",
        canonical_name="北京控股",
        short_name="北控",
        legal_names=("北京控股篮球俱乐部", "北京紫禁勇士篮球俱乐部"),
        short_names=("北控", "北京控股", "北京北控"),
        mascots=("紫禁勇士", "北控紫禁勇士", "翱龙"),
        sponsors=(
            ("北京控股", 2015, 2030),
            ("北京农商银行", 2015, 2019),
            ("北控水务", 2015, 2020),
            ("北京紫禁勇士", 2019, 2030),
        ),
        predecessors=("重庆翱龙", "重庆三海兰陵", "广州自由人"),
        pinyins=("beikong", "bk", "bjkonggu", "beijingkonggu", "zijinyongshi"),
        name_history=(
            ("2009–2012", "广州自由人", "广州", "俱乐部前身参加 NBL"),
            ("2012–2015", "重庆翱龙", "重庆", "2014 年升入 CBA 联赛"),
            ("2015–至今", "北京控股篮球俱乐部", "北京", "迁入北京并由北控集团控股"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-LIAONING",
        legacy_id="liaoning_shenyang_sansheng",
        canonical_name="辽宁本钢",
        short_name="辽宁",
        legal_names=("辽宁沈阳三生飞豹篮球俱乐部", "辽宁衡润飞豹篮球俱乐部", "辽宁沈阳三生"),
        short_names=("辽宁", "辽篮", "辽宁男篮"),
        mascots=("飞豹", "辽宁飞豹", "猎人"),
        sponsors=(
            ("本钢", 2016, 2030),
            ("辽宁本钢", 2016, 2030),
            ("辽宁药都本溪", 2014, 2016),
            ("辽宁衡业", 2011, 2014),
        ),
        predecessors=("辽宁盼盼", "辽宁衡业", "辽宁猎人"),
        pinyins=("liaoning", "ln", "lnbg", "liaolan", "liaoningbengang", "liaoningfeibao"),
        name_history=(
            ("1953–1996", "辽宁男篮 / 辽宁猎人", "沈阳", "CBA 元年创始球队"),
            ("1996–2011", "辽宁盼盼", "营口 / 沈阳", "盼盼集团长期冠名"),
            ("2011–2019", "辽宁衡业 / 辽宁衡润飞豹", "本溪 / 沈阳", "2017–2018 首夺 CBA 总冠军"),
            ("2019–至今", "辽宁沈阳三生飞豹篮球俱乐部", "沈阳", "2021–2024 完成 CBA 三连冠"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-GUANGSHA",
        legacy_id="zhejiang_guangsha",
        canonical_name="浙江广厦",
        short_name="广厦",
        legal_names=("浙江广厦篮球俱乐部", "浙江广厦雄狮篮球俱乐部"),
        short_names=("广厦", "浙江广厦"),
        mascots=("猛狮", "广厦猛狮", "雄狮"),
        sponsors=(
            ("浙江东阳光", 2022, 2024),
            ("浙江东阳光药", 2023, 2024),
            ("东阳光药", 2023, 2024),
            ("浙江方兴渡", 2024, 2030),
            ("方兴渡", 2024, 2030),
            ("浙江广厦控股", 2016, 2022),
        ),
        predecessors=("浙江广厦建设",),
        pinyins=("guangsha", "gs", "zjgs", "zhejiangguangsha", "fangxingdu"),
        name_history=(
            ("2005–2006", "浙江广厦建设", "杭州", "俱乐部成立并征战 NBL"),
            ("2006–至今", "浙江广厦雄狮篮球俱乐部", "杭州", "2006 年升入 CBA，现冠名浙江方兴渡/浙江广厦"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-ZHEJIANG",
        legacy_id="zhejiang_chouzhou",
        canonical_name="浙江稠州",
        short_name="浙江稠州",
        legal_names=("浙江稠州篮球俱乐部", "浙江稠州金牛篮球俱乐部"),
        short_names=("稠州", "浙江稠州", "浙江男篮", "浙江"),
        mascots=("金牛", "浙江金牛", "稠州金牛"),
        sponsors=(
            ("浙江稠州银行", 2009, 2020),
            ("浙江稠州金租", 2020, 2030),
            ("稠州金租", 2020, 2030),
        ),
        predecessors=("浙江万马", "浙江万马旋风"),
        pinyins=("zhejiangchouzhou", "zjcz", "chouzhou", "zhejiangjinniu"),
        name_history=(
            ("1995–2009", "浙江万马旋风", "杭州 / 义乌", "CBA 元年球队之一"),
            ("2009–至今", "浙江稠州金牛篮球俱乐部", "义乌 / 绍兴", "稠州商业银行入主，现冠名浙江稠州金租"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-SHANGHAI",
        legacy_id="shanghai_jiushi",
        canonical_name="上海久事",
        short_name="上海",
        legal_names=("上海久事大鲨鱼篮球俱乐部", "上海久事篮球俱乐部", "上海东方大鲨鱼篮球俱乐部"),
        short_names=("上海", "上海男篮", "上海久事"),
        mascots=("大鲨鱼", "上海大鲨鱼"),
        sponsors=(
            ("上海哔哩哔哩", 2016, 2019),
            ("上海玛吉斯", 2010, 2016),
            ("久事", 2019, 2030),
            ("上海久事", 2019, 2030),
        ),
        predecessors=("上海东方", "上海汇中"),
        pinyins=("shanghai", "sh", "shjs", "shanghaijiushi", "dashayu"),
        name_history=(
            ("1996–2009", "上海东方大鲨鱼", "上海", "2001–2002 夺得 CBA 总冠军"),
            ("2009–2019", "上海玛吉斯 / 上海哔哩哔哩", "上海", "姚明及哔哩哔哩持股时期"),
            ("2019–至今", "上海久事大鲨鱼篮球俱乐部", "上海", "久事集团接手运营"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-XINJIANG",
        legacy_id="xinjiang_guanghui",
        canonical_name="新疆广汇",
        short_name="新疆",
        legal_names=("新疆广汇飞虎篮球俱乐部", "新疆广汇篮球俱乐部"),
        short_names=("新疆", "广汇", "新疆广汇"),
        mascots=("飞虎", "新疆飞虎"),
        sponsors=(
            ("伊力特", 2019, 2030),
            ("新疆伊力特", 2019, 2030),
            ("新疆伊力王酒", 2021, 2023),
            ("新疆喀什古城", 2016, 2018),
        ),
        predecessors=("新疆广汇汽车",),
        pinyins=("xinjiang", "xj", "xjgh", "xinjiangguanghui", "xinjiangfeihu", "yilite"),
        name_history=(
            ("1999–2002", "新疆广汇", "乌鲁木齐", "俱乐部成立，2002 年升入 CBA"),
            ("2002–至今", "新疆广汇飞虎篮球俱乐部", "乌鲁木齐", "2016–2017 夺得 CBA 总冠军"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-SHANDONG",
        legacy_id="shandong_gaosu",
        canonical_name="山东高速",
        short_name="山东",
        legal_names=("山东高速麒麟篮球俱乐部", "山东高速篮球俱乐部", "山东山高篮球俱乐部"),
        short_names=("山东", "山东男篮", "山东高速", "山东山高"),
        mascots=("高速", "麒麟", "山东麒麟"),
        sponsors=(
            ("山东高速", 2014, 2030),
            ("山东山高", 2023, 2026),
            ("山东西王", 2018, 2021),
            ("山东黄金", 2006, 2014),
        ),
        predecessors=("山东黄金", "山东金斯顿", "山东火牛"),
        pinyins=("shandong", "sd", "sdgs", "shandonggaosu"),
        name_history=(
            ("1995–2014", "山东火牛 / 山东黄金", "济南", "CBA 元年球队之一"),
            ("2014–2021", "山东高速 / 山东西王", "济南", "高速集团与西王集团先后运营"),
            ("2021–至今", "山东高速麒麟篮球俱乐部", "济南", "高速集团回归控股"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-SHANXI",
        legacy_id="shanxi_fenjiu",
        canonical_name="山西汾酒",
        short_name="山西",
        legal_names=("山西国投职业篮球俱乐部", "山西汾酒职业篮球俱乐部"),
        short_names=("山西", "山西男篮", "山西汾酒"),
        mascots=("猛龙", "山西猛龙"),
        sponsors=(
            ("汾酒", 2013, 2030),
            ("山西汾酒", 2013, 2030),
            ("山西汾酒股份", 2018, 2030),
            ("山西国投", 2018, 2022),
        ),
        predecessors=("山西中宇", "河南仁和"),
        pinyins=("shanxi", "sx", "sxfj", "shanxifenjiu"),
        name_history=(
            ("2001–2006", "河南济钢 / 河南仁和", "郑州 / 洛阳", "俱乐部早期前身"),
            ("2006–2013", "山西中宇", "太原", "迁至太原并更名中宇猛龙"),
            ("2013–至今", "山西国投职业篮球俱乐部", "太原", "汾酒集团及山西国投运营"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-QINGDAO",
        legacy_id="qingdao_guoxin_haitian",
        canonical_name="青岛国信海天",
        short_name="青岛",
        legal_names=("青岛国信海天篮球俱乐部", "青岛国信双星篮球俱乐部"),
        short_names=("青岛", "青岛男篮", "青岛国信"),
        mascots=("雄鹰", "青岛雄鹰", "海天雄鹰"),
        sponsors=(
            ("青岛国信制药", 2024, 2030),
            ("青岛国信水产", 2022, 2024),
            ("青岛每日优鲜", 2020, 2022),
            ("青岛双星", 2008, 2018),
        ),
        predecessors=("青岛双星", "青岛济钢"),
        pinyins=("qingdao", "qd", "qdgx", "qingdaoguoxin"),
        name_history=(
            ("2003–2018", "青岛双星雄鹰", "青岛", "2008 年升入 CBA"),
            ("2018–至今", "青岛国信海天篮球俱乐部", "青岛", "国信集团接手运营"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-GUANGZHOU",
        legacy_id="guangzhou_longshi",
        canonical_name="广州龙狮",
        short_name="广州",
        legal_names=("龙狮篮球俱乐部", "广州龙狮篮球俱乐部"),
        short_names=("广州", "龙狮", "广州龙狮"),
        mascots=("龙狮",),
        sponsors=(
            ("广州朗肽海本", 2024, 2030),
            ("朗肽海本", 2024, 2030),
            ("时代中国广州", 2018, 2022),
            ("广州证券", 2016, 2018),
        ),
        predecessors=("佛山龙狮", "佛山友诚金融", "陕西锂源动力", "陕西盖天力"),
        pinyins=("guangzhou", "gz", "gzls", "guangzhoulongshi", "longshi"),
        name_history=(
            ("2000–2010", "陕西盖天力 / 陕西锂源动力", "西安", "2001 年升入 CBA"),
            ("2010–2016", "佛山龙狮", "佛山", "南迁佛山并更名龙狮"),
            ("2016–至今", "龙狮篮球俱乐部", "广州", "迁入广州，现冠名广州朗肽海本"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-JILIN",
        legacy_id="jilin_jiutai",
        canonical_name="吉林九台农商行",
        short_name="吉林",
        legal_names=("吉林九台农商银行东北虎篮球俱乐部", "吉林东北虎篮球俱乐部"),
        short_names=("吉林", "吉林东北虎", "吉林男篮"),
        mascots=("东北虎", "吉林东北虎"),
        sponsors=(
            ("九台农商银行", 2012, 2030),
            ("九台农商行", 2012, 2030),
            ("吉林九台农商银行", 2012, 2030),
            ("吉林长白山恩都里", 2024, 2030),
            ("长白山恩都里", 2024, 2030),
        ),
        predecessors=("吉林通钢", "吉林森工"),
        pinyins=("jilin", "jl", "jldbh", "jilindongbeihu", "jiutai"),
        name_history=(
            ("1956–2012", "吉林东北虎 / 吉林通钢", "长春", "1998 年升入 CBA"),
            ("2012–至今", "吉林九台农商银行东北虎篮球俱乐部", "长春", "九台农商银行长期冠名"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-FUJIAN",
        legacy_id="fujian_xunxing",
        canonical_name="福建浔兴",
        short_name="福建",
        legal_names=("福建浔兴篮球俱乐部", "福建浔兴中华鲟篮球俱乐部"),
        short_names=("福建", "浔兴", "福建浔兴"),
        mascots=("中华鲟", "福建中华鲟"),
        sponsors=(
            ("福建晋江文旅", 2023, 2030),
            ("晋江文旅", 2023, 2030),
            ("福建豹发力", 2019, 2021),
            ("福建浔兴股份", 2015, 2030),
        ),
        predecessors=("福建SBS",),
        pinyins=("fujian", "fj", "fjxx", "fujianxunxing"),
        name_history=(
            ("1999–2004", "福建浔兴SBS", "晋江", "2004 年升入 CBA"),
            ("2004–至今", "福建浔兴篮球俱乐部", "晋江", "现以“福建晋江文旅”冠名参赛"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-JIANGSU",
        legacy_id="jiangsu_kendiya",
        canonical_name="江苏肯帝亚",
        short_name="江苏",
        legal_names=("江苏肯帝亚篮球俱乐部", "江苏龙肯帝亚篮球俱乐部"),
        short_names=("江苏", "肯帝亚", "江苏肯帝亚"),
        mascots=("江苏龙", "苏州肯帝亚"),
        sponsors=(
            ("苏州肯帝亚", 2017, 2030),
            ("肯帝亚", 2015, 2030),
        ),
        predecessors=("江苏南钢", "江苏大华"),
        pinyins=("jiangsu", "js", "jskdy", "jiangsukendiya", "kendiya"),
        name_history=(
            ("1995–2015", "江苏南钢龙", "南京", "CBA 元年球队之一"),
            ("2015–至今", "江苏肯帝亚篮球俱乐部", "常州 / 苏州", "肯帝亚集团接手"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-NANJING",
        legacy_id="nanjing_tongxi",
        canonical_name="南京同曦",
        short_name="南京",
        legal_names=("南京同曦大圣篮球俱乐部", "南京同曦篮球俱乐部"),
        short_names=("南京", "同曦", "南京同曦"),
        mascots=("大圣", "同曦大圣", "南京大圣"),
        sponsors=(
            ("南京头排苏酒", 2023, 2030),
            ("头排苏酒", 2023, 2030),
            ("南京天之蓝", 2025, 2030),
            ("南京同曦宙光", 2020, 2022),
        ),
        predecessors=("江苏同曦",),
        pinyins=("nanjing", "nj", "njtx", "nanjingtongxi", "tongxi"),
        name_history=(
            ("2007–2014", "江苏同曦", "南京", "NBL 强队，2014 年升入 CBA"),
            ("2014–至今", "南京同曦大圣篮球俱乐部", "南京", "主场设于南京五台山/青奥体育馆"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-NINGBO",
        legacy_id="ningbo_fubang",
        canonical_name="宁波富邦",
        short_name="宁波",
        legal_names=("宁波富邦男子篮球俱乐部", "宁波富邦篮球俱乐部"),
        short_names=("宁波", "宁波富邦", "宁波男篮"),
        mascots=("町渥", "宁波町渥", "火箭"),
        sponsors=(
            ("宁波町渥", 2022, 2030),
            ("宁波富邦町渥", 2022, 2030),
        ),
        predecessors=(),
        pinyins=("ningbo", "nb", "nbfb", "ningbofubang", "ningbodingwo"),
        name_history=(
            ("2021–至今", "宁波富邦男子篮球俱乐部", "宁波", "继承八一男篮参赛资格，2021–2022 赛季加入 CBA"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-SICHUAN",
        legacy_id="sichuan_jincheng",
        canonical_name="四川锦城",
        short_name="四川",
        legal_names=("四川锦城蓝鲸篮球俱乐部", "四川金强蓝鲸篮球俱乐部", "四川金强篮球俱乐部"),
        short_names=("四川", "四川金强", "四川锦城"),
        mascots=("蓝鲸", "四川蓝鲸"),
        sponsors=(
            ("四川丰谷酒业", 2024, 2030),
            ("丰谷酒业", 2024, 2030),
            ("四川金荣实业", 2022, 2024),
            ("四川五粮金樽", 2019, 2021),
        ),
        predecessors=("四川金强", "四川爱家168"),
        pinyins=("sichuan", "sc", "scjq", "scjc", "sichuanjinqiang", "sichuanjincheng"),
        name_history=(
            ("2009–2013", "四川金强", "成都", "2013 年升入 CBA"),
            ("2013–2024", "四川金强蓝鲸", "成都", "2015–2016 夺得 CBA 总冠军"),
            ("2024–至今", "四川锦城蓝鲸篮球俱乐部", "成都", "更名四川锦城，现冠名四川丰谷酒业"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-TIANJIN",
        legacy_id="tianjin_ronggang",
        canonical_name="天津荣钢",
        short_name="天津",
        legal_names=("天津荣钢先行者篮球俱乐部", "天津荣钢篮球俱乐部"),
        short_names=("天津", "荣钢", "天津荣钢"),
        mascots=("先行者", "天津先行者", "金狮"),
        sponsors=(
            ("天津先行者", 2019, 2030),
            ("天津荣钢金狮", 2008, 2019),
        ),
        predecessors=("天津荣钢金狮",),
        pinyins=("tianjin", "tj", "tjrg", "tianjinronggang", "xianxingzhe"),
        name_history=(
            ("2007–2019", "天津荣钢金狮", "天津", "2008 年升入 CBA"),
            ("2019–至今", "天津荣钢先行者篮球俱乐部", "天津", "启用“先行者”作为球队名称"),
        ),
    ),
    _ClubSpec(
        organization_id="ORG-CBA-BAYI",
        legacy_id="bayi",
        canonical_name="八一富邦",
        short_name="八一",
        legal_names=("八一富邦火箭篮球俱乐部", "八一富邦篮球俱乐部", "八一男子篮球队"),
        short_names=("八一", "八一富邦", "八一男篮"),
        mascots=("八一火箭",),
        sponsors=(
            ("八一双鹿", 2006, 2018),
            ("八一双鹿电池", 2006, 2018),
            ("八一南昌", 2018, 2020),
            ("八一富邦", 2006, 2020),
        ),
        predecessors=("八一双鹿", "八一双鹿电池", "八一火箭", "八一南昌", "八一富邦"),
        pinyins=("bayi", "by", "byfb", "bayifubang", "bayishuanglu"),
        status="HISTORICAL_DISSOLVED",
        name_history=(
            ("1951–2006", "八一男子篮球队 / 八一火箭", "北京 / 宁波", "CBA 元年创始球队，夺得多次总冠军"),
            ("2006–2018", "八一双鹿电池", "宁波", "八一富邦合作运营，主场设于宁波雅戈尔体育馆"),
            ("2018–2020", "八一南昌", "南昌", "主场迁至南昌；2020 年 10 月正式退出 CBA 联赛"),
        ),
    ),
)

# Cross-club / same-city terms that MUST hard-return AMBIGUOUS (never silently guess)
_AMBIGUOUS_TERM_MAP: MappingProxyType[str, Tuple[str, ...]] = MappingProxyType(
    {
        _norm("北京"): ("ORG-CBA-BEIJING", "ORG-CBA-BEIKONG"),
        _norm("beijing"): ("ORG-CBA-BEIJING", "ORG-CBA-BEIKONG"),
        _norm("bj"): ("ORG-CBA-BEIJING", "ORG-CBA-BEIKONG"),
        _norm("富邦"): ("ORG-CBA-NINGBO", "ORG-CBA-BAYI"),
    }
)

# High-frequency user typos / homophones (ONLY enabled in Search Mode, NEVER in Strict Mode)
_SEARCH_TYPO_MAP: MappingProxyType[str, Tuple[str, str]] = MappingProxyType(
    {
        _norm("深圳猎豹"): ("ORG-CBA-SHENZHEN", "深圳新世纪烈豹"),
        _norm("猎豹"): ("ORG-CBA-SHENZHEN", "深圳新世纪烈豹"),
        _norm("东莞猎豹"): ("ORG-CBA-SHENZHEN", "深圳新世纪烈豹"),
        _norm("新世纪猎豹"): ("ORG-CBA-SHENZHEN", "深圳新世纪烈豹"),
        _norm("深圳马可波罗猎豹"): ("ORG-CBA-SHENZHEN", "深圳新世纪烈豹"),
        _norm("广东红远"): ("ORG-CBA-GUANGDONG", "广东东阳光（宏远）"),
        _norm("广东华南虎队"): ("ORG-CBA-GUANGDONG", "广东东阳光（华南虎）"),
        _norm("辽宁飞虎"): ("ORG-CBA-LIAONING", "辽宁本钢（飞豹）"),
        _norm("新疆飞豹"): ("ORG-CBA-XINJIANG", "新疆广汇（飞虎）"),
        _norm("上海鲨鱼"): ("ORG-CBA-SHANGHAI", "上海久事（大鲨鱼）"),
        _norm("南京同熙"): ("ORG-CBA-NANJING", "南京同曦"),
        _norm("同熙"): ("ORG-CBA-NANJING", "南京同曦"),
        _norm("浙江广夏"): ("ORG-CBA-GUANGSHA", "浙江广厦"),
        _norm("广夏"): ("ORG-CBA-GUANGSHA", "浙江广厦"),
        _norm("江苏肯迪亚"): ("ORG-CBA-JIANGSU", "江苏肯帝亚"),
        _norm("福建寻兴"): ("ORG-CBA-FUJIAN", "福建浔兴"),
        _norm("吉林东白虎"): ("ORG-CBA-JILIN", "吉林九台农商行（东北虎）"),
    }
)


class ClubRegistry:
    """Authoritative CBA club registry with strict ingestion and search-layer correction."""

    def __init__(
        self,
        organizations: Optional[Sequence[Mapping[str, Any]]] = None,
        *,
        pinyin_hints_path: Optional[Path | str] = None,
        pinyin_lookup: Optional[Mapping[str, Any]] = None,
        pinyin_lookup_path: Optional[Path | str] = None,
    ) -> None:
        self._candidates: Dict[str, ClubCandidate] = {}
        self._strict_exact: Dict[str, str] = {}
        self._strict_sponsors: Dict[str, List[Tuple[str, Optional[int], Optional[int]]]] = {}
        self._search_pinyin: Dict[str, str] = {}
        self._search_pinyin_ambiguous: Dict[str, Tuple[str, ...]] = {}
        self._search_typos: Dict[str, Tuple[str, str]] = dict(_SEARCH_TYPO_MAP)
        self._ambiguous: Dict[str, Tuple[str, ...]] = dict(_AMBIGUOUS_TERM_MAP)
        self._fuzzy_pool: Dict[str, str] = {}
        self._char_syllables: Dict[str, set[str]] = {}

        for spec in _CLUB_SPECS:
            cand = ClubCandidate(
                organization_id=spec.organization_id,
                canonical_name=spec.canonical_name,
                short_name=spec.short_name,
                status=spec.status,
            )
            self._candidates[spec.organization_id] = cand
            _era_bounded_norms = {_norm(sp_name) for sp_name, _, _ in spec.sponsors}
            for raw_key in (
                spec.organization_id,
                spec.legacy_id,
                spec.canonical_name,
                spec.short_name,
                *spec.legal_names,
                *spec.short_names,
                *spec.mascots,
                *spec.predecessors,
            ):
                nk = _norm(raw_key)
                if nk and nk not in self._ambiguous and nk not in _era_bounded_norms:
                    self._strict_exact[nk] = spec.organization_id
                    if len(nk) >= 3 and not nk.isascii():
                        self._fuzzy_pool[nk] = spec.organization_id
            for sp_name, start_y, end_y in spec.sponsors:
                nk = _norm(sp_name)
                if nk and nk not in self._ambiguous:
                    self._strict_sponsors.setdefault(nk, []).append((spec.organization_id, start_y, end_y))
                    if len(nk) >= 3 and not nk.isascii():
                        self._fuzzy_pool[nk] = spec.organization_id
            for py in spec.pinyins:
                nk = _norm(py)
                if nk and nk not in self._ambiguous:
                    self._search_pinyin[nk] = spec.organization_id

        # Index any extra/override organization profiles provided by dataset
        # NEVER allow external aliases to bypass typo isolation, ambiguity refusal, or sponsor season windows
        if organizations:
            for org in organizations:
                if not isinstance(org, Mapping):
                    continue
                oid = str(org.get("organization_id") or "").strip()
                if not oid:
                    continue
                cname = str(org.get("canonical_name") or org.get("short_name") or oid).strip()
                sname = str(org.get("short_name") or cname).strip()
                status = str(org.get("status") or "ACTIVE").strip()
                if oid not in self._candidates:
                    self._candidates[oid] = ClubCandidate(
                        organization_id=oid, canonical_name=cname, short_name=sname, status=status
                    )
                for raw_key in (oid, cname, sname, *(org.get("aliases") or ())):
                    nk = _norm(raw_key)
                    if (
                        nk
                        and nk not in self._ambiguous
                        and nk not in self._search_typos
                        and nk not in self._strict_sponsors
                        and nk not in self._strict_exact
                    ):
                        self._strict_exact[nk] = oid

        # Optional COL v0.7.9 static pinyin hints file (graceful fallback if absent)
        if pinyin_hints_path is not None:
            p = Path(pinyin_hints_path)
            if p.is_file():
                try:
                    payload = json.loads(p.read_text(encoding="utf-8"))
                    hints = payload.get("hints") if isinstance(payload, Mapping) else payload
                    if isinstance(hints, Mapping):
                        for k, v in hints.items():
                            nk = _norm(k)
                            oid = str(v or "").strip()
                            if nk and oid in self._candidates and nk not in self._ambiguous:
                                self._search_pinyin[nk] = oid
                except Exception:
                    pass

        # REQ-261-1: Direct intake of COL v0.7.9 `pinyin_lookup.json` (schema `cba-kb.pinyin-lookup.v1`)
        resolved_lookup: Optional[Mapping[str, Any]] = None
        if isinstance(pinyin_lookup, Mapping):
            resolved_lookup = pinyin_lookup
        elif pinyin_lookup_path is not None:
            pl_p = Path(pinyin_lookup_path)
            if pl_p.is_file():
                try:
                    parsed_pl = json.loads(pl_p.read_text(encoding="utf-8"))
                    if isinstance(parsed_pl, Mapping):
                        resolved_lookup = parsed_pl
                except Exception:
                    pass
        if resolved_lookup is not None:
            self._ingest_pinyin_lookup(resolved_lookup)

    def _ingest_pinyin_lookup(self, payload: Mapping[str, Any]) -> None:
        """Index v0.7.9 `pinyin_lookup.json` clubs & char-level syllables for search-layer only."""
        clubs_map = payload.get("clubs") if isinstance(payload.get("clubs"), Mapping) else {}
        persons_map = payload.get("persons") if isinstance(payload.get("persons"), Mapping) else {}

        # 1. Build zero-dependency char -> syllable set from both clubs and persons
        for source_map in (clubs_map, persons_map):
            for term, entry in source_map.items():
                if not isinstance(term, str) or not isinstance(entry, Mapping):
                    continue
                clean_term = _norm(term)
                sylls = entry.get("syllables")
                if isinstance(sylls, list) and len(clean_term) == len(sylls) and clean_term:
                    for ch, sy in zip(clean_term, sylls):
                        sy_clean = _norm(sy)
                        if sy_clean and not ch.isascii():
                            self._char_syllables.setdefault(ch, set()).add(sy_clean)

        # 2. Index club full_pinyin & initials with multi-org AMBIGUOUS collision detection
        multi_map: Dict[str, set[str]] = {}
        for club_term, entry in clubs_map.items():
            if not isinstance(club_term, str) or not isinstance(entry, Mapping):
                continue
            strict_res = self.resolve_strict(club_term)
            if not (strict_res.is_resolved and strict_res.organization_id):
                continue
            oid = strict_res.organization_id
            for key_field in ("full_pinyin", "initials"):
                pk = _norm(entry.get(key_field))
                if not pk or len(pk) < 2 or pk in self._ambiguous:
                    continue
                multi_map.setdefault(pk, set()).add(oid)

        for pk, oids in multi_map.items():
            if len(oids) > 1:
                self._search_pinyin.pop(pk, None)
                self._search_pinyin_ambiguous[pk] = tuple(sorted(oids))
            elif len(oids) == 1:
                oid = next(iter(oids))
                existing = self._search_pinyin.get(pk)
                if existing and existing != oid:
                    self._search_pinyin.pop(pk, None)
                    self._search_pinyin_ambiguous[pk] = tuple(sorted({existing, oid}))
                elif pk not in self._search_pinyin_ambiguous:
                    self._search_pinyin[pk] = oid

    def derive_pinyin_candidates(self, text: str, *, max_combos: int = 32) -> List[str]:
        """Derive possible full-pinyin strings for a Chinese query using loaded char->syllable map."""
        nk = _norm(text)
        if not nk or nk.isascii() or not self._char_syllables:
            return []
        per_char: List[List[str]] = []
        for ch in nk:
            syls = self._char_syllables.get(ch)
            if not syls:
                return []
            per_char.append(sorted(syls))
        combos: List[str] = [""]
        for syl_opts in per_char:
            next_combos: List[str] = []
            for prefix in combos:
                for sy in syl_opts:
                    next_combos.append(prefix + sy)
                    if len(next_combos) >= max_combos:
                        break
                if len(next_combos) >= max_combos:
                    break
            combos = next_combos
        return combos

    def get_candidate(self, organization_id: str) -> Optional[ClubCandidate]:
        return self._candidates.get(organization_id)

    def all_aliases_for(self, organization_id: str) -> set[str]:
        out: set[str] = set()
        for k, v in self._strict_exact.items():
            if v == organization_id:
                out.add(k)
        for k, entries in self._strict_sponsors.items():
            if any(oid == organization_id for oid, _, _ in entries):
                out.add(k)
        return out

    def _resolved(
        self,
        organization_id: str,
        *,
        match_kind: str,
        correction_notice: Optional[str] = None,
    ) -> ClubResolution:
        cand = self._candidates.get(organization_id)
        return ClubResolution(
            status="RESOLVED",
            organization_id=organization_id,
            canonical_name=cand.canonical_name if cand else organization_id,
            short_name=cand.short_name if cand else organization_id,
            match_kind=match_kind,
            correction_notice=correction_notice,
            candidates=(cand,) if cand else (),
        )

    def _ambiguous_res(self, org_ids: Iterable[str]) -> ClubResolution:
        cands = tuple(self._candidates[oid] for oid in org_ids if oid in self._candidates)
        return ClubResolution(
            status="AMBIGUOUS",
            organization_id=None,
            match_kind="ambiguous",
            candidates=cands,
        )

    def resolve_strict(self, name: Any, *, season: Optional[str] = None) -> ClubResolution:
        """Strict ingestion/dedup resolver.

        Only allows exact canonical/legal/short/mascot/predecessor names or season-valid
        sponsor aliases. Refuses cross-club ambiguous terms and NEVER performs typo or
        substring guessing.
        """
        nk = _norm(name)
        if not nk:
            return ClubResolution(status="UNRESOLVED")
        if nk in self._ambiguous:
            return self._ambiguous_res(self._ambiguous[nk])

        # 1. Season-scoped sponsor check FIRST when season is explicitly provided
        #    so bounded names (e.g. 广东东阳光 2024-2030, 八一南昌 2018-2020) respect their era window
        sponsor_hits = self._strict_sponsors.get(nk)
        year = _season_start_year(season)
        if sponsor_hits and year is not None:
            valid = [
                oid
                for oid, s_y, e_y in sponsor_hits
                if (s_y is None or year >= s_y) and (e_y is None or year <= e_y)
            ]
            unique_valid = list(dict.fromkeys(valid))
            if len(unique_valid) == 1:
                return self._resolved(unique_valid[0], match_kind="sponsor")
            if len(unique_valid) > 1:
                return self._ambiguous_res(unique_valid)
            return ClubResolution(status="UNRESOLVED")

        # 2. Exact authoritative match (timeless legal/city/mascot/predecessor names)
        if nk in self._strict_exact:
            return self._resolved(self._strict_exact[nk], match_kind="exact")

        # 3. Unscoped sponsor match (when season is omitted)
        if sponsor_hits:
            unique_all = list(dict.fromkeys(oid for oid, _, _ in sponsor_hits))
            if len(unique_all) == 1:
                return self._resolved(unique_all[0], match_kind="sponsor")
            if len(unique_all) > 1:
                return self._ambiguous_res(unique_all)

        return ClubResolution(status="UNRESOLVED")

    def resolve_search(self, query: Any, *, season: Optional[str] = None) -> ClubResolution:
        """User/MCP/site search resolver with explicit typo/pinyin correction notices.

        Hard-refuses ambiguous terms (e.g. bare '北京') without guessing.
        """
        raw_q = str(query or "").strip()
        nk = _norm(raw_q)
        if not nk:
            return ClubResolution(status="UNRESOLVED")
        if nk in self._ambiguous:
            return self._ambiguous_res(self._ambiguous[nk])

        # 1. Strict authoritative match first
        strict_res = self.resolve_strict(raw_q, season=season)
        if strict_res.status in {"RESOLVED", "AMBIGUOUS"}:
            return strict_res

        # 2. High-frequency typo / homophone map
        if nk in self._search_typos:
            oid, display_target = self._search_typos[nk]
            notice = f"已为您匹配「{display_target}」（输入词「{raw_q}」为常见同音异形词）"
            return self._resolved(oid, match_kind="typo", correction_notice=notice)

        # 3. Zero-dependency static / v0.7.9 pinyin & shuangpin match (with AMBIGUOUS collision guard)
        if nk in self._search_pinyin_ambiguous:
            return self._ambiguous_res(self._search_pinyin_ambiguous[nk])
        if nk in self._search_pinyin:
            oid = self._search_pinyin[nk]
            cand = self._candidates.get(oid)
            target_label = cand.canonical_name if cand else oid
            notice = f"已为您按拼音匹配「{target_label}」（输入词「{raw_q}」）"
            return self._resolved(oid, match_kind="pinyin", correction_notice=notice)

        # 3b. Syllable-derived Chinese homophone match (Search Mode only)
        if len(nk) >= 2 and not nk.isascii() and self._char_syllables:
            homo_oids: set[str] = set()
            for py_cand in self.derive_pinyin_candidates(raw_q):
                if py_cand in self._search_pinyin_ambiguous:
                    homo_oids.update(self._search_pinyin_ambiguous[py_cand])
                elif py_cand in self._search_pinyin:
                    homo_oids.add(self._search_pinyin[py_cand])
            if len(homo_oids) > 1:
                return self._ambiguous_res(sorted(homo_oids))
            if len(homo_oids) == 1:
                oid = next(iter(homo_oids))
                cand = self._candidates.get(oid)
                target_label = cand.canonical_name if cand else oid
                notice = f"已为您按同音词匹配「{target_label}」（输入词「{raw_q}」）"
                return self._resolved(oid, match_kind="homophone", correction_notice=notice)

        # 4. Guarded single-character edit distance on >=3 char Chinese club names (unique match only)
        if len(nk) >= 3 and not nk.isascii():
            near_oids: set[str] = set()
            for known_key, oid in self._fuzzy_pool.items():
                if _levenshtein_1_or_more(nk, known_key) == 1:
                    near_oids.add(oid)
            if len(near_oids) == 1:
                oid = next(iter(near_oids))
                cand = self._candidates.get(oid)
                target_label = cand.canonical_name if cand else oid
                notice = f"已为您纠错匹配「{target_label}」（输入词「{raw_q}」与规范队名相差 1 字）"
                return self._resolved(oid, match_kind="fuzzy", correction_notice=notice)

        return ClubResolution(status="UNRESOLVED")

    @classmethod
    def builtin(cls) -> "ClubRegistry":
        return _DEFAULT_REGISTRY

    def get_spec(self, organization_id: str) -> Optional[_ClubSpec]:
        """Return the built-in `_ClubSpec` for an organization_id, if present."""
        oid = str(organization_id or "").strip().upper()
        for spec in _CLUB_SPECS:
            if spec.organization_id == oid:
                return spec
        return None

    def get_name_history(self, organization_id: str) -> Tuple[Tuple[str, str, str, str], ...]:
        """Return `(era, club_name, home_city, note)` tuples for the given club."""
        spec = self.get_spec(organization_id)
        return spec.name_history if spec is not None else ()

    def get_sponsor_history(self, organization_id: str) -> Tuple[Tuple[str, Optional[int], Optional[int]], ...]:
        """Return `(sponsor_name, start_year, end_year)` tuples for the given club."""
        spec = self.get_spec(organization_id)
        return spec.sponsors if spec is not None else ()

    def resolve_era_name(
        self,
        organization_id: str,
        season_start: Optional[str],
        season_end: Optional[str] = None,
    ) -> str:
        """Return era-appropriate club name (with modern successor note for pre-relocation eras)."""
        oid = str(organization_id or "").strip().upper()
        cand = self._candidates.get(oid)
        modern = cand.short_name if (cand and cand.short_name and len(cand.short_name) >= 3) else (cand.canonical_name if cand else oid)
        end_y = _season_start_year(season_end) or _season_start_year(season_start)
        start_y = _season_start_year(season_start) or end_y
        if oid == "ORG-CBA-SHENZHEN" and end_y is not None and end_y < 2015:
            return "东莞马可波罗（今深圳新世纪）"
        if oid == "ORG-CBA-GUANGZHOU" and end_y is not None and end_y < 2016:
            return "佛山龙狮（今广州龙狮）"
        if oid == "ORG-CBA-BEIJING" and end_y is not None and end_y < 2014:
            return "北京金隅（今北京首钢）"
        if oid == "ORG-CBA-BAYI" and start_y is not None and end_y is not None and end_y < 2018:
            return "八一双鹿"
        return cand.canonical_name if cand else oid

    def iter_linkable_names(self) -> List[Tuple[str, str]]:
        """Return deduplicated (club_name, organization_id) pairs for official/short/sponsor/predecessor names."""
        pairs: List[Tuple[str, str]] = []
        seen: set[str] = set()
        for spec in _CLUB_SPECS:
            oid = spec.organization_id
            candidates: List[str] = [
                spec.canonical_name,
                spec.short_name,
                *spec.legal_names,
                *spec.short_names,
                *spec.mascots,
                *(s_name for s_name, _, _ in spec.sponsors),
                *spec.predecessors,
            ]
            for raw_name in candidates:
                clean = str(raw_name or "").strip()
                if len(clean) < 2 or clean in seen:
                    continue
                if _norm(clean) in self._ambiguous or _norm(clean) in self._search_typos:
                    continue
                seen.add(clean)
                pairs.append((clean, oid))
        pairs.sort(key=lambda item: len(item[0]), reverse=True)
        return pairs


_DEFAULT_REGISTRY = ClubRegistry()


def get_default_club_registry() -> ClubRegistry:
    return _DEFAULT_REGISTRY
