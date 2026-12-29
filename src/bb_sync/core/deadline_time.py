"""解析截止时间中的 12 / 24 小时制，不从纯日期推算时刻。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import replace
from datetime import date

from bb_sync.blackboard.models import DeadlineEvidence, DueItem

SOURCE_NAMES = {
    "todo": "To Do",
    "detail": "作业详情",
    "columns": "评分列",
    "grades": "My Grades",
    "content": "Content",
    "announcement": "公告",
}
_COLUMN_ONLY = "仅评分列提供截止日期，请核对原生作业详情"
MISSING_DATE = "Content 正文未找到明确截止日期"

_AMPM = r"[ap]\.?[ \t]*m\.?(?![a-z\d])"
_PERIOD = r"凌晨|早上|上午|中午|正午|下午|傍晚|晚上|晚间|(?<![最稍])晚"
_CHINESE_NUMBER = r"[零〇一二两三四五六七八九十]{1,3}"
_FRACTIONS = {"一刻": ":15", "半": ":30", "三刻": ":45"}
# 数字时刻优先匹配。“中午12点半”不能再取出一个 12:00，“中午十二点三十分”也不能只截整点。
_NAMED_HOUR = (
    r"(?:(?<![a-z\d_/-])|(?<=\d/))(?:12)?(?:(?P<noon>noon|midday)|midnight)(?![a-z\d_-]|\.[a-z])"
    r"|(?P<cn_noon>正午|中午)[ \t]*(?:(?:十二|12)[点时](?P<part>半|一刻|三刻|整|钟)?[ \t]*)?"
    r"(?=$|[\n，,。；;.（）()]|前|截止|提交)"
)
# 先取完整候选再校验，不能从 25:01:59 中截出 01:59，或将 8点65分读成整点。
_CLOCK = re.compile(
    rf"(?:(?P<period>{_PERIOD})[ \t]*|(?<!\d)(?<!\d[:：]))"
    r"(?P<h>\d{1,2})"
    rf"(?:(?P<colon>(?:[:：]\d+)+)(?:[ \t]*(?P<ampm>{_AMPM}))?"
    rf"|[ \t]*(?P<short>{_AMPM})"
    rf"|[ \t]*[点时](?:[ \t]*(?P<cn>半|整|钟|{_CHINESE_NUMBER}[分刻]|"
    r"\d+(?:[ \t]*分(?:[ \t]*\d+[ \t]*秒)?)?))?)"
    rf"|{_NAMED_HOUR}"
    rf"|(?:{_PERIOD})[ \t]*{_CHINESE_NUMBER}[点时]|午夜",
    re.I,
)
_OFFSET = re.compile(r"(?:UTC|GMT)\s*[+＋−-]\s*$|[+＋]\s*$|T\d\d:\d\d(?::\d\d(?:\.\d+)?)?-$", re.I)
_DATE_PREFIX = re.compile(
    r"(?<![\d:：])\d{1,4}[./月]$|\d{4}-\d{1,2}-$"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*$",
    re.I,
)


def _normalize_clock(match: re.Match[str]) -> str:
    hour = int(match["h"])
    period = match["period"]
    suffix = ":00"
    if colon := match["colon"]:
        if not re.fullmatch(r"[:：][0-5]\d(?:[:：][0-5]\d)?", colon):
            return ""
        suffix = colon.replace("：", ":")
    elif not match["short"]:
        # 没有时段的「8点」不能区分早晚。「20点」则明确使用了 24 小时制。
        if not period and 1 <= hour <= 12:
            return ""
        cn = match["cn"]
        if cn in _FRACTIONS:
            suffix = _FRACTIONS[cn]
        elif cn and cn not in ("整", "钟"):
            parts = re.findall(r"\d+", cn)
            if not parts or any(len(n) > 2 or int(n) > 59 for n in parts):
                return ""
            suffix = "".join(f":{int(n):02d}" for n in parts)
    morning = period in ("凌晨", "早上", "上午")
    evening = period in ("傍晚", "晚上", "晚间", "晚")
    if period == "正午" and hour != 12:
        return ""
    if (morning and hour > 12) or (evening and hour == 12):
        # 「晚上12点」涉及跨日，不能径行写成当天中午或当天零点。
        return ""
    if marker := match["ampm"] or match["short"]:
        pm = marker[0].lower() == "p"
        if (
            not 1 <= hour <= 12
            or (morning and pm)
            or ((evening or period in ("下午", "中午", "正午")) and not pm)
        ):
            return ""
        hour = hour % 12 + (12 if pm else 0)
    elif morning and hour == 12:
        hour = 0
    elif (period == "中午" and 1 <= hour < 6) or ((period == "下午" or evening) and 1 <= hour < 12):
        hour += 12
    return f"{hour:02d}{suffix}" if hour <= 23 else ""


def _clocks(text: str) -> Iterator[str]:
    """每个疑似时刻都参与核对，空串表示格式或上下午不确定。"""
    for match in _CLOCK.finditer(text):
        prefix = text[max(0, match.start() - 32) : match.start()]
        if _OFFSET.search(prefix):
            continue
        if match["cn_noon"]:
            yield "12" + _FRACTIONS.get(match["part"], ":00")
        elif match["noon"]:
            # 12:00:00 noon 已有更精确的数字时刻，不能因重复表达退回到分钟。
            if not re.search(r"(?<!\d)12[:：]00[:：]00[ \t]*$", prefix):
                yield "12:00"
        elif not match["h"]:
            # “午夜”可能指当日开始或结束，交由用户核实。
            yield ""
        elif match["short"] and _DATE_PREFIX.search(prefix):
            # Dec 8 PM、2026-12-08 PM 中的 8 可能是日期，不能自动认作晚八点。
            yield ""
        else:
            yield _normalize_clock(match)


def extract_times(text: str) -> tuple[str, ...]:
    """按原文顺序列出不重复的当地时刻，时区偏移量不算另一个时刻。"""
    return tuple(dict.fromkeys(t for t in _clocks(text) if t))


def extract_time(text: str) -> str:
    """多种候选时刻并存时留空，避免将课堂时间当作截止时间。"""
    times = extract_times(text)
    return times[0] if len(times) == 1 else ""


_ACADEMIC_YEAR = re.compile(r"(?<![A-Za-z0-9])(20\d{2})\s*[-/–]\s*((?:20)?\d{2})(?!\d)")
_COURSE_YEAR = re.compile(r"(?:^|[_ (（])(20\d{2})(?=$|[_ )）]|年)")


def content_year(title: str, reference: date, month: int) -> int:
    """缺年时先看课程学年或单一年份，再按扫描日期推断跨年的学期。"""
    if term := _ACADEMIC_YEAR.search(title):
        first = int(term[1])
        if int(term[2]) in (first + 1, (first + 1) % 100):
            return first if month >= 9 else first + 1
    elif course := _COURSE_YEAR.search(title):
        return int(course[1])
    if reference.month <= 2 and month >= 9:
        return reference.year - 1
    if reference.month >= 9 and month <= 2:
        return reference.year + 1
    return reference.year


def content_day(title: str, reference: date, day: date) -> date:
    """缺年单日和区间使用同一规则。年初回看上学期时，不把秋季作业推到年底。"""
    try:
        return day.replace(year=content_year(title, reference, day.month))
    except ValueError:
        return day


def align_years(evidence: tuple[DeadlineEvidence, ...]) -> tuple[DeadlineEvidence, ...]:
    """同一月日只有一个已知年份时才校准缺年的候选，不能消除两个明示年份的分歧。"""
    anchors: dict[tuple[int, int], set[date]] = {}
    for e in evidence:
        if e.day and not e.year_inferred:
            anchors.setdefault((e.day.month, e.day.day), set()).add(e.day)
    aligned = []
    for e in evidence:
        if e.day and e.year_inferred:
            days = anchors.get((e.day.month, e.day.day))
            if days and len(days) == 1:
                e = replace(e, day=next(iter(days)))
        aligned.append(e)
    return tuple(dict.fromkeys(aligned))


def dates_for(item: DueItem) -> tuple[DeadlineEvidence, ...]:
    """在合并之前保留单一来源的时间。区间只保存在 due_window 中。"""
    if item.deadline_evidence:
        return item.deadline_evidence
    if not item.due_date or len(item.sources) != 1 or item.kind in ("quiz", "exam"):
        return ()
    source = item.sources[0]
    text = item.content_due_text or item.due_text or item.due_date.isoformat()
    return (
        DeadlineEvidence(
            source, item.due_date, text, item.due_time or extract_time(text), item.source_url
        ),
    )


def evidence_label(e: DeadlineEvidence) -> str:
    value = f"{e.day} {e.time}".strip() if e.day else e.text
    return f"{SOURCE_NAMES.get(e.source, e.source)} {value}"


def clock_coverage(clocks: Iterable[str]) -> tuple[int, int]:
    """返回独立时刻数和其中的秒级时刻数。同一分钟的粗略写法不重复计数。"""
    values = {t for t in clocks if t}
    seconds = {t for t in values if len(t) > 5}
    minutes = {t[:5] for t in values} - {t[:5] for t in seconds}
    return len(minutes) + len(seconds), len(seconds)


def _times_differ(times: set[str]) -> bool:
    """精度不同的两条时间只能比较共同字段。"""
    return len({t[:5] for t in times}) > 1 or len({t for t in times if len(t) > 5}) > 1


# 系统截止栏不包含上下文说明。正文和公告必须沿用分句解析结果，不能再从摘录取时刻。
_SYSTEM_SOURCES = {"todo", "grades", "detail"}


def has_unparsed_clock(text: str) -> bool:
    """已读到的合法时刻不能掩盖另一处格式错误。"""
    return "" in _clocks(text)


def _system_clocks(records: tuple[DeadlineEvidence, ...]) -> tuple[DeadlineEvidence, ...]:
    """同一截止栏有多个时刻时逐个比对，避免把歧义当作只提供日期。"""
    result = []
    for e in records:
        if e.source in _SYSTEM_SOURCES and not e.time:
            times = extract_times(e.text)
            if times:
                result.extend(replace(e, time=t) for t in times)
                continue
        result.append(e)
    return tuple(result)


def resolve_deadline(item: DueItem, *extra: DeadlineEvidence) -> DueItem:
    """按字段优先级选择展示日期，同时保存每一方原文与矛盾。"""
    if item.kind in ("quiz", "exam"):
        # 举行时间与作业截止是两种事件。同名的评分行由合并层另列。
        return item
    evidence = align_years(_system_clocks((*dates_for(item), *extra)))
    if not evidence:
        return item
    dated = [e for e in evidence if e.day]
    priority = list(SOURCE_NAMES)
    primary = min(dated, key=lambda e: priority.index(e.source)) if dated else None
    day = primary.day if primary else item.due_date
    # 同一正文或公告中多份交付物有不同日期，不把第一份的日期当作整项的截止日。
    if len({e.day for e in dated}) > 1 and {e.source for e in dated} in (
        {"content"},
        {"announcement"},
    ):
        day = None
    times = {e.time for e in dated if e.day == day and e.time}
    window = item.due_window
    clock_conflict = _times_differ(times)
    conflict = len({e.day for e in dated}) > 1 or clock_conflict
    if window and any(e.day and not window[0] <= e.day <= window[1] for e in dated):
        conflict = True
    reasons = [
        r
        for r in item.review_reasons
        if r != _COLUMN_ONLY
        and not (day and r == MISSING_DATE)
        and not r.startswith("截止时间冲突，")
    ]
    if conflict:
        labels = list(dict.fromkeys(evidence_label(e) for e in dated))
        if window:
            labels.append(f"Content {window[0]} 至 {window[1]}")
        if clock_conflict:
            labels.insert(0, "同日时刻不一致")
        reasons.insert(0, "截止时间冲突，" + "，".join(labels))
    if dated and all(e.source == "columns" for e in dated):
        reasons.append(_COLUMN_ONLY)
    uncertain_clock = False
    for e in evidence:
        # 空的 To Do 截止栏也要留痕，避免下次把其他来源补出的日期误当作原始日期。
        if e.day is None and (e.text or (e.source == "todo" and dated)):
            reasons.append(f"{SOURCE_NAMES[e.source]} 的日期待确认")
        if e.clock_unparsed or (e.source in _SYSTEM_SOURCES and has_unparsed_clock(e.text)):
            uncertain_clock = True
            reasons.append(f"{SOURCE_NAMES[e.source]} 的时刻格式未识别，请核对原文")
    return replace(
        item,
        due_date=day,
        due_time=("" if conflict or uncertain_clock else max(times, key=len, default="")),
        due_text=primary.text if primary else item.due_text,
        deadline_evidence=evidence,
        date_conflict=conflict,
        sources=tuple(dict.fromkeys((*item.sources, *(e.source for e in evidence)))),
        review_reasons=tuple(dict.fromkeys(reasons)),
    )
