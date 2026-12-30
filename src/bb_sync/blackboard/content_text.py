"""从 Blackboard 条目文本识别附件分类、名称、截止栏及用于核对页面完整性的线索。"""

from __future__ import annotations

import re
from datetime import date
from functools import lru_cache

from bb_sync.core.deadline_text import DATE_CHANGE_RE, find_dated_parts, find_dates
from bb_sync.core.deadline_time import extract_times
from bb_sync.core.submission import ACTION, PROJECT_REPORT, PROJECT_VIDEO


@lru_cache(maxsize=512)
def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    """编译单个关键词的匹配规则。

    英文关键词按「词」匹配（允许复数 ``-s`` / ``-es``，紧跟数字如 ``hw1``，以及
    CamelCase 拼接如 ``PropLogicHomeWork2026``），避免 ``lab`` 命中 ``Syllabus``、
    ``collaborate`` 这类单词内部子串；中文关键词仍按包含匹配。
    """
    escaped = re.escape(keyword)
    if re.search(r"[A-Za-z]", keyword):
        # 词边界之外也认 CamelCase 拼接（PropLogicHomeWork2026 里的 HomeWork），
        # 但前一个字符是小写、当前字符是小写时不算边界（Syllabus 里的 lab）。
        body = rf"(?i:{escaped}(?:e?s)?)"
        return re.compile(rf"(?:(?<![A-Za-z])|(?<=[a-z])(?=[A-Z])){body}(?![A-Za-z])")
    return re.compile(escaped, re.IGNORECASE)


def match_category(text: str, keywords: dict) -> str | None:
    """命中关键词返回分类，未命中返回 None（由调用方决定默认值）。"""
    t = text or ""
    for cat in ("assignments", "tutorials"):  # 优先级高的先匹配
        for kw in keywords.get(cat, []):
            if kw and _keyword_pattern(kw.casefold()).search(t):
                return cat
    for kw in keywords.get("lectures", []):
        if kw and _keyword_pattern(kw.casefold()).search(t):
            return "lectures"
    return None


def categorize(text: str, keywords: dict) -> str:
    """分类兜底：未命中任何关键词归 lectures。"""
    return match_category(text, keywords) or "lectures"


#: Blackboard 内容区 URL 里的 content_id，形如 ``_691169_1``
_CONTENT_ID_RE = re.compile(r"content_id=(_\d+_1)")


def content_id(href: str) -> str | None:
    """从 ``listContent.jsp`` 链接提取 Blackboard content_id；提取不到返回 None。"""
    match = _CONTENT_ID_RE.search(href or "")
    return match.group(1) if match else None


def sanitize_filename(name: str) -> str:
    """把标题转成合法文件名（去非法字符、截断到 150 字符）。"""
    import unicodedata

    name = unicodedata.normalize("NFKC", name).strip()
    name = re.sub(r'[\x00\\/:*?"<>|]+', "_", name)
    return name[:150] or "untitled"


def parse_due_date(text: str) -> date | None:
    """系统截止栏只接受一个明确日期。缺年或出现不同日期时留给用户核对。"""
    dates = find_dated_parts(text or "", date.today())
    days = {day for _, day, _ in dates}
    if len(days) != 1 or any(inferred for _, _, inferred in dates):
        return None
    return dates[0][1]


# 重绘时只跟踪交付线索的类型，不记录具体日期、时刻或句子。允许正常补全、改写与改期。
_DELIVERY_SIGNALS = {
    "printed": re.compile(r"\b(?:hard|printed|paper) cop(?:y|ies)\b|纸质版|纸本", re.I),
    "digital": re.compile(r"\b(?:soft|digital|electronic) cop(?:y|ies)\b|电子版", re.I),
    "format": re.compile(r"\b(?:pdf|docx?|latex|zip)\b|\d+\s*(?:字|页|words?|pages?)", re.I),
    "report": PROJECT_REPORT,
    "video": PROJECT_VIDEO,
    "code": re.compile(r"\bsource code\b|源代码|源码", re.I),
}


def body_evidence(text: str) -> tuple[str, ...]:
    """保留同一条目正文中曾出现的交付、日期和钟点，避免非空残页通过检查。"""
    signals: list[str] = []
    if ACTION.search(text) or DATE_CHANGE_RE.search(text):
        signals.append("action")
        signals.extend(key for key, pattern in _DELIVERY_SIGNALS.items() if pattern.search(text))
    if any(char.isdigit() for char in text):
        signals.extend("date" for _ in {day for _, day in find_dates(text, date.today())})
    signals.extend("clock" for _ in extract_times(text))
    return tuple(signals)
