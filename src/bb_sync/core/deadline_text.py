"""从公告和课程正文提取日期、分句及截止依据。

只依据调用方提供的参考日推断年份。跨来源对齐和冲突判断交给 deadline_time。
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date, datetime
from itertools import pairwise

from bb_sync.blackboard.models import DeadlineEvidence
from bb_sync.core.deadline_time import extract_times, has_unparsed_clock
from bb_sync.core.submission import (
    ACTION,
    ADMIN_DEADLINE,
    ASSIGNMENT_NUMBERED_RE,
    CLAUSE_BREAK,
    EXAMPLE,
    EXTENSION,
    NEGATED,
    NON_DELIVERY,
    OWN_SOLUTION,
    PAPER_RE,
    PROJECT_VIDEO,
    REFERENCE_NOTICE,
    RESULT_RELEASE,
    SHARED_TASK,
    WORK_OBJECT_RE,
    is_student_request,
    without_channel,
)

_DUE_DATE_RE = re.compile(r"(?<!\d)(\d{1,2}/\d{1,2}/(?:\d{4}|\d{2}))(?!\d)")
#: 月份前三字母 → 月号；容忍 Octorber 这类拼写错误与 Sept 这类缩写。
_MONTH_BY_PREFIX = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

# 星期可能夹在月日和年份之间，如 December 18 (Friday), 2026。
_EN_YEAR = (
    r"(?:\s*(?:[,，]?\s*[(（]\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\.?\s*[)）])?"
    r"\s*[,，]?\s*(?P<year>\d{4})(?!\d))?"
)
#: 英文日期两种语序；分隔允许空格或点（Oct.13 / Oct 13 / 13 November 2026）。
_MONTH_DAY_RE = re.compile(
    r"\b(?P<month>[A-Za-z]{3,12})\.?[ \t]*(?P<day>\d{1,2})(?:st|nd|rd|th)?(?!\d)" + _EN_YEAR,
    re.IGNORECASE,
)
_DAY_MONTH_RE = re.compile(
    # 12:15 December 27 的 15 是分钟，不能再作为日期。
    r"(?<![\d][:：])\b(?P<day>\d{1,2})(?:st|nd|rd|th)?(?!\d)\s+(?P<month>[A-Za-z]{3,12})\.?"
    + _EN_YEAR,
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
_CN_DATE_RE = re.compile(
    r"(?:(?P<year>\d{4})\s*年\s*)?(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*日"
)


def _slash_date(raw: str) -> date | None:
    for fmt in ("%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def month_number(word: str) -> int | None:
    """按前三字母识别月份，返回月号；不是月份返回 None。"""
    return _MONTH_BY_PREFIX.get(word[:3].lower())


def _make_date(year: int | None, month: int, day: int, reference: date) -> date | None:
    """组装并校验日期，无效返回 None。

    缺年份时用 reference 的年份；若推断结果早于 reference，且处于「12 月公告提到
    次年 1/2 月」这类学期跨年场景，则顺延一年。显式写了年份的日期不做推断。
    """
    if year is None:
        try:
            value = date(reference.year, month, day)
        except ValueError:
            return None
        if value < reference and reference.month >= 9 and value.month <= 2:
            try:
                value = date(reference.year + 1, month, day)
            except ValueError:
                return None
        return value
    try:
        return date(year, month, day)
    except ValueError:
        return None


def find_dated_parts(text: str, reference: date) -> list[tuple[int, date, bool]]:
    """返回位置、日期及年份是否由参考日推断，供正文和公告共用。"""
    found: dict[int, tuple[date, bool]] = {}

    def add(pos: int, value: date | None, inferred: bool = False) -> None:
        if value is not None and pos not in found:
            found[pos] = value, inferred

    for iso in _ISO_DATE_RE.finditer(text):
        add(iso.start(), _make_date(int(iso[1]), int(iso[2]), int(iso[3]), reference))
    for match in _DUE_DATE_RE.finditer(text):
        add(match.start(), _slash_date(match[1]))
    for match in _CN_DATE_RE.finditer(text):
        raw_year = match.group("year")
        add(
            match.start(),
            _make_date(
                int(raw_year) if raw_year else None,
                int(match.group("month")),
                int(match.group("day")),
                reference,
            ),
            not raw_year,
        )
    for pattern in (_MONTH_DAY_RE, _DAY_MONTH_RE):
        for match in pattern.finditer(text):
            month = month_number(match.group("month"))
            if month is None:
                continue
            raw_year = match.group("year")
            add(
                match.start(),
                _make_date(
                    int(raw_year) if raw_year else None,
                    month,
                    int(match.group("day")),
                    reference,
                ),
                not raw_year,
            )
    return [(pos, day, inferred) for pos, (day, inferred) in sorted(found.items())]


def find_dates(text: str, reference: date) -> list[tuple[int, date]]:
    """按出现位置返回有效日期。"""
    return [(pos, day) for pos, day, _ in find_dated_parts(text, reference)]


def event_dates(text: str, reference: date) -> Iterator[tuple[int, int, date]]:
    """给事件分句提供完整日期边界，避免在 Dec. 27 或年份前的逗号处断句。"""
    dates = find_dates(text, reference)
    for i, (pos, day) in enumerate(dates):
        if (
            i + 1 < len(dates)
            and (overlap := _DAY_MONTH_RE.match(text, pos))
            and overlap.start("month") == dates[i + 1][0]
        ):
            # Quiz 1 December 27 中的 1 是编号。
            continue
        for pattern in (_ISO_DATE_RE, _DUE_DATE_RE, _CN_DATE_RE, _MONTH_DAY_RE, _DAY_MONTH_RE):
            if match := pattern.match(text, pos):
                yield pos, match.end(), day
                break


# 拒绝或尚在考虑中的改期不能覆盖原期限，也不能单凭 deadline 另生成一项。
_CHANGE_VERB = r"(?:extended|postponed|moved|changed|revised)"
_CHANGE_CN = r"(?:延期|延长|推迟|更改|调整|改)[至为到]"
_OTHER_TIMING = re.compile(
    # “will not be extended” 与 “will not extend the deadline”。
    rf"(?:\b(?:not|never|may|might|could)|n['’]t)\s+(?:(?:be|been|further)\s+){{0,2}}"
    rf"(?:{_CHANGE_VERB}|extend|postpone|move|change|revise)\b"
    rf"|(?:不|未|没有|可能)(?:会|再|予|被|将|进一步){{0,2}}(?:作业截止(?:时间|日期)?)?{_CHANGE_CN}"
    # 同句中改期的是教学活动，和作业无关。
    r"|\b(?:lecture|class|tutorial|session|office hours)\s+"
    rf"(?:(?:is|was|being|has|have|been|now|will|be)\s+){{0,4}}{_CHANGE_VERB}\b"
    rf"|(?:讲座|课堂|上课|答疑)(?:时间)?(?:现已|已|将)?{_CHANGE_CN}"
    # “Feedback on your submission” 的主语是反馈。要求学生提交互评仍是交付动作。
    r"|\b(?:feedback|grades?|scores?|marks?|results?)\s+(?:on|for|of)\s+"
    r"(?:(?:your|the|this)\s+)?submissions?\s+(?:will be|are|is|was|were|have been|has been)\s+"
    r"(?:available|published|posted|released|given|returned)\b"
    r"|\b(?:release|publish|post|return)\s+(?:the )?feedback (?:on|for) (?:your |the )?submission\b"
    r"|提交(?:的)?(?:反馈|成绩|评分结果)(?:将|已|于|会)",
    re.I,
)
DATE_CHANGE_RE = re.compile(
    EXTENSION
    + "|"
    + rf"\b{_CHANGE_VERB}\b[^;；。\n]{{0,80}}?\b(?:to|until)\b"
    + r"|\bnow\s+due\b|"
    + _CHANGE_CN,
    re.I,
)
CLOSING_RE = re.compile(
    EXTENSION
    + "|"
    + r"\b(?:closes?|closing|ends?|deadline(?!\s+extensions?\b)|due(?!\s+to\b))\b|截止|关闭",
    re.I,
)
OPENING_RE = re.compile(r"\b(?:opens?|opening|starts?|begins?)\b|开放|开始", re.I)
# 只有省略主语、指回前句或明确指截止日期时，后句才能改写前一句的日期。
CHANGE_PREFIX_RE = re.compile(
    r"(?:(?:the\s+)?(?:due date|(?:submission )?deadline)|it|this)?\s*"
    r"(?:(?:is|was|has (?:now )?been|will be)\s*)?(?:now\s*)?"
    r"|(?:作业)?(?:提交)?(?:截止(?:时间|日期)?)?(?:现已|现|已|将)?",
    re.I,
)
# “Lecture on Assignment 1” 的主语是讲座，不能因宾语中出现作业名就更改交付日期。
_CLASS_SUBJECT_RE = re.compile(
    r"^(?:the )?(?:lecture|tutorial|class|office hours|session)\b|^(?:讲座|课堂|课程|答疑|上课)(?:时间)?",
    re.I,
)
_DELIVERY_SUBJECT_RE = re.compile(
    ASSIGNMENT_NUMBERED_RE.pattern
    + r"|\b(?:report|paper|slides?|code|(?:soft|hard) copy)\b|报告|论文|幻灯片|代码|电子版|纸质版",
    re.I,
)
_UNSCHEDULED_RE = re.compile(
    r"\s*(?:TBD\b|TBA\b|to be (?:determined|announced)\b|待定|另行通知)", re.I
)
_DATE_LIST_RE = re.compile(r"\b(?:or|and)\b|或", re.I)
_CLOSE_FOLLOW_RE = re.compile(
    r"(?:(?:the )?submission(?: (?:window|portal|link))? |it )?(?:will )?(?:closes?|ends?)\b"
    r"|(?:提交)?(?:截止|关闭)|(?:将?于)?[\d年月日号时分秒上下午早中晚凌晨间傍点整半钟一三刻 :：-]{1,42}(?:截止|关闭)",
    re.I,
)
_DEADLINE_HEADING_RE = re.compile(
    r"(?:\bdeadline(?: extension)?|\bdue(?: date)?|截止(?:日期|时间)?)\s*[:：]?$", re.I
)
_CLAUSE_BOUNDARY_RE = re.compile(
    r"(?:[;；。]|(?<=\.)\s+(?!\d)|[,，](?!\s*\d{4}\b))\s*(?:(?:and|but|while)\s+)?"
    r"|\s+(?:and|but|while|even though|although|because)\s+|$",
    re.I,
)
_TIME_BOUNDARY_RE = re.compile(
    r"[;；。]|(?<=\.)\s+(?!\d)|\b(?:opens?|starts?|begins?|released|available)\b|开放|开始"
    r"|[,，]\s*(?:and\s+)?(?:lecture|office hours|class|tutorial|上课|答疑|讲座)"
    + "|"
    + RESULT_RELEASE.pattern,
    re.I,
)


def _isolate_clauses(line: str, marker: re.Pattern[str], boundary: str) -> Iterator[str]:
    """只在命中标记的分句两侧切开，保留相邻的作业片段及其原始标点。"""
    if not marker.search(line):
        yield line
        return
    # before 和 after 指向上一个分隔符的两端，start 指向尚未输出的原文开头。
    start = before = after = 0
    for sep in re.finditer(boundary + r"|$", line, re.I):
        fragment = line[after : sep.start()]
        if marker.search(fragment):
            if clause := line[start:before].strip():
                yield clause
            yield fragment.strip()
            start = sep.end()
        before, after = sep.span()
    if clause := line[start:].strip():
        yield clause


def excluded_notice(text: str) -> bool:
    """排除免交、说明示例和教学资料发布。学生提交自己的答案仍是有效动作。"""
    if NEGATED.search(text) or EXAMPLE.search(text) or NON_DELIVERY.search(without_channel(text)):
        return True
    # “submit your solutions to ...” 中答案是交付物。反过来的“答案：请提交”可能是原题引用。
    reference = REFERENCE_NOTICE.search(text)
    if not reference:
        return False
    own = OWN_SOLUTION.search(text)
    return not (own and own.start() < reference.start() < own.end())


def deadline_clauses(line: str, reference: date) -> Iterator[str]:
    """先隔离无关日期，避免它们承接前句的交付对象或单独生成截止日。"""
    if not _OTHER_TIMING.search(line):
        yield from _delivery_clauses(line)
        return
    # 逗号后另起一个完整日期时，后半句可能是独立交付。英文日期中的年份和时刻仍留在原句。
    boundary = (
        r"[;；。]|(?<=\.)\s+(?!\d)|[,，](?!\s*(?:\d|at\b|on\b))"
        rf"|[,，](?=\s*(?:{_CN_DATE_RE.pattern}|{_ISO_DATE_RE.pattern}|{_DUE_DATE_RE.pattern}))"
        r"|\s+(?:and|but|while|even though|although|because|despite|since)\s+"
    )
    for part in _isolate_clauses(line, _OTHER_TIMING, boundary):
        if other := _OTHER_TIMING.search(part):
            # 原日期有时和拒绝延期或讲座改期的说明连写，不能一起丢掉。
            part = part[: other.start()].strip()
            if not is_student_request(part) and not find_dated_parts(part, reference):
                continue
        yield from _delivery_clauses(part)


def _delivery_clauses(line: str) -> Iterator[str]:
    """有多种要求时隔离各自的日期。其余通知保留原文，包括截止时间后的扣分说明。"""
    if not (ADMIN_DEADLINE.search(line) or REFERENCE_NOTICE.search(line) or excluded_notice(line)):
        yield line
        return
    # 保留 Dec. 27, 2026, at 23:59 等日期，单独处理夹在作业要求间的事务通知。
    boundary = r"，|,(?!\s*(?:\d|at\b|on\b))|\s+(?:and|but|while)\s+"
    for sentence in re.split(r"[;；。]|(?<=\.)(?<!e\.g\.)\s+(?!\d)", line):
        for clause in _isolate_clauses(sentence, ADMIN_DEADLINE, boundary):
            # 教师发资料与学生提交可能用 and 连接，示例中的操作不能单独变成任务。
            if EXAMPLE.search(clause):
                yield clause
                continue
            for part in _isolate_clauses(clause, NON_DELIVERY, boundary):
                pieces = [part]
                if REFERENCE_NOTICE.search(part):
                    # 只在新的明确作业主语前切分，避免把答案中的操作示例变成新作业。
                    pieces = re.split(
                        r"\s+(?:and|but|while)\s+(?=(?:assignment|hw|homework|lab|project)\s*#?\d)",
                        part,
                        flags=re.I,
                    )
                for piece in pieces:
                    yield from _isolate_clauses(piece, NEGATED, CLAUSE_BREAK)


def deadline_fragments(
    line: str, reference: date, *, split_tasks: bool = False
) -> Iterator[tuple[str, str]]:
    """只在另一份日期或改期说明前断开，避免拆散英文月日、年份和同日多个时刻。"""
    start = 0
    separator = " "
    for sep, following in pairwise(_CLAUSE_BOUNDARY_RE.finditer(line)):
        next_part = line[sep.end() : following.start()]
        shared = split_tasks and SHARED_TASK.match(line, sep.start())
        # “submit the report by … and the slides by …” 的后半句共用提交动作。
        if (
            not shared
            and re.search(r"\band\b", sep[0], re.I)
            and _DELIVERY_SUBJECT_RE.search(next_part)
            and re.search(r"\b(?:by|before)\b", next_part, re.I)
            and not ACTION.search(next_part)
        ):
            continue
        # 关闭语句可能仅有时刻，或把日期放在星期后的逗号之后。
        # 迟交扣分条款也会提及 deadline，单凭这个词不能截断原文。
        previous = line[start : sep.start()]
        if not (
            DATE_CHANGE_RE.search(next_part)
            or find_dated_parts(next_part, reference)
            or (
                CLOSING_RE.search(next_part)
                and (OPENING_RE.search(previous) or extract_times(next_part))
            )
        ):
            continue
        if not find_dated_parts(previous, reference):
            continue
        yield separator, previous.strip()
        # 保留连词作为可核对的原文，后句只承接动作，不承接日期、时刻或作业入口。
        separator = " " if shared else sep[0]
        start = sep.start() if shared else sep.end()
    yield separator, line[start:].strip()


# 只续接整行的时刻，防止把 “At 8 PM we meet ...” 或成绩发布时间归给上一行。
CLOCK_LINE = re.compile(
    r"(?:at\s+)?(?:[0-9:：. \t]+(?:[ap]\.?\s*m\.?|noon)?|noon|midday|midnight|"
    r"[零〇一二两三四五六七八九十\d上下午早晨晚间傍凌正中午夜点时刻钟整半分秒 :：]+)"
    r"(?:\s*[(（]?(?:UTC|GMT|HKT|CST|Hong Kong time|北京时间)(?:[+-]\d{1,2}(?::\d\d)?)?[)）]?)?[。.，,]?",
    re.I,
)


def _continues_deadline(previous: str, text: str, reference: date) -> bool:
    """带有明确主语的改期说明只能接在同一交付物之后，不能借用上一句的作业名。"""
    if (
        CLOCK_LINE.fullmatch(text)
        and (extract_times(text) or has_unparsed_clock(text))
        and not previous.endswith(("。", ".", ";", "；"))
        and (dates := find_dates(previous, reference))
        and not _TIME_BOUNDARY_RE.search(previous, dates[-1][0])
        and not extract_times(previous[dates[-1][0] :])
        and not has_unparsed_clock(previous[dates[-1][0] :])
    ):
        return True
    if OPENING_RE.search(previous) and _CLOSE_FOLLOW_RE.match(text):
        return True
    if change := DATE_CHANGE_RE.search(text):
        prefix = text[: change.start()].strip()
        if _CLASS_SUBJECT_RE.match(prefix):
            return False
        if CHANGE_PREFIX_RE.fullmatch(prefix):
            return True
        subjects = _DELIVERY_SUBJECT_RE.findall(prefix.casefold())
        return bool(subjects) and subjects == _DELIVERY_SUBJECT_RE.findall(previous.casefold())
    return bool(_DEADLINE_HEADING_RE.search(previous) and find_dated_parts(text, reference))


def deadline_groups(
    lines: list[str], reference: date, *, split_tasks: bool = False
) -> Iterator[str]:
    """公告和正文共用。只有明确承接的关闭或改期说明才和上一句一起解析。"""
    previous = ""
    for line in lines:
        for separator, text in deadline_fragments(line, reference, split_tasks=split_tasks):
            if not text:
                continue
            if (
                previous
                and ACTION.search(previous)
                and not ADMIN_DEADLINE.search(previous)
                and _continues_deadline(previous, text, reference)
            ):
                previous += separator + text
                continue
            if previous:
                yield previous
            previous = text
    if previous:
        yield previous


# 项目截止清单的表头提供交付语境。只接受“交付物 — [星期] 日期”的紧邻结构，
# 不从资料发布日或后一句关于入口的通知推测截止日期。
DEADLINE_LIST_HEADING = re.compile(r"\b(?:submission )?deadlines?\b|提交截止", re.I)
DEADLINE_LIST_ITEM = re.compile(
    rf"^(?:[-*•]\s*)?(?:{PAPER_RE.pattern}|{PROJECT_VIDEO.pattern})\s*[-–—:：]\s*"
    r"(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?",
    re.I,
)


def deadline_stamps(
    text: str,
    reference: date,
    *,
    source: str = "announcement",
    source_url: str = "",
    deadline_list: bool = False,
    shared: bool = False,
) -> Iterator[DeadlineEvidence]:
    """改期取新日期，开放与关闭并列时取关闭日期。时刻只从对应分句读取。"""
    original = text
    text = without_channel(text)
    request = ACTION.search(text)
    if shared and not request:
        request = SHARED_TASK.match(text)
    if deadline_list and not request and (listed := DEADLINE_LIST_ITEM.match(text)):
        parts = find_dated_parts(text, reference)
        if parts and parts[0][0] == listed.end():
            request = listed
    changes = list(DATE_CHANGE_RE.finditer(text))
    change = changes[-1] if changes else None
    if not request:
        if not change:
            return
        subject = text[: change.start()].strip()
        if _CLASS_SUBJECT_RE.match(subject) or not (
            CHANGE_PREFIX_RE.fullmatch(subject) or WORK_OBJECT_RE.search(subject)
        ):
            return
    opening = OPENING_RE.search(text)
    marker = CLOSING_RE.search(text, opening.end() if opening else 0)
    if not marker and opening:
        # 仅有开放日期不能生成截止日。
        marker = CLOSING_RE.search(text) or re.search(r"\b(?:by|before|until)\b", text, re.I)
        if not marker:
            return
    marker = change or marker or request
    assert marker
    dates = find_dated_parts(text, reference)
    # 原句中尚有旧日期和时刻时也必须明确作废。
    if change and (
        _UNSCHEDULED_RE.match(text[change.end() :])
        or (
            not any(pos >= change.end() for pos, _, _ in dates)
            and not extract_times(text[change.end() :])
        )
    ):
        yield DeadlineEvidence(
            source, None, original[max(0, change.start() - 120) :][:320], url=source_url
        )
        return
    if not dates:
        return
    # 英文通常先写截止词，中文也可能「于 12 月 27 日 23:59 前提交」。
    index = next((i for i, (pos, _, _) in enumerate(dates) if pos >= marker.end()), -1)
    if index == -1:
        index = len(dates) - 1
        if not (change or opening) and _DATE_LIST_RE.search(text, dates[0][0], dates[-1][0]):
            # “于 27 日或 28 日前提交”的动词在两个备选日期之后。
            index = 0
        if change or (not index and opening and opening.start() < marker.start()):
            # 共用同一天，开放时刻和改期前的时刻都不属于新的截止时间。
            start = marker.end()
            if not change and opening and marker[0] in ("截止", "关闭"):
                # “上午8点开放提交，晚上8点截止”里时刻在截止词前，限于最后一个分句。
                tail = text[opening.end() : marker.start()]
                if part := re.search(r"[,，。；;]\s*([^,，。；;]+)$", tail):
                    start = opening.end() + part.start(1)
        else:
            start = dates[index][0] if index else 0
    else:
        start = marker.end()
    for i in range(index, len(dates)):
        pos, due, inferred = dates[i]
        end = dates[i + 1][0] if i + 1 < len(dates) else len(text)
        if stop := _TIME_BOUNDARY_RE.search(text, max(start, pos), end):
            end = stop.start()
        # 摘录保留改期前后的完整上下文，不能再用整段摘录反推时刻。
        excerpt = original[max(0, pos - 220) :][:320]
        segment = text[start:end]
        uncertain = has_unparsed_clock(segment)
        for clock in extract_times(segment) or ("",):
            yield DeadlineEvidence(
                source,
                due,
                excerpt,
                clock,
                source_url,
                year_inferred=inferred,
                clock_unparsed=uncertain,
            )
        if stop or not _DATE_LIST_RE.search(text, pos, end):
            break
        start = end
