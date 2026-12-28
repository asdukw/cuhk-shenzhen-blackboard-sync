"""按公告中的独立安排匹配测验、考试日期，并对明确的变更保留原文。"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import date
from itertools import pairwise

from bb_sync.blackboard.models import EventChange

#: 公告里的课堂测验关键词；\b 防止把 coding_quiz-1.zip 这类内部下划线文件名当测验。
_QUIZ_RE = re.compile(r"\bquiz\w*|小测验?|随堂测验?|测验", re.IGNORECASE)

#: 考试关键词：exam 系词（含 examination）与中文说法，外加 midterm / final 与
#: test 的组合（Final Test、Midterm Make-up Test）。单独出现的 midterm / final /
#: test 不算——「final report」「test your code」这类日常措辞太容易误报。
#: exam 后必须直接收尾，否则 \bexam\w* 会把「for example」也算成考试。
_EXAM_RE = re.compile(
    r"\bexam(?:s|ination|inations)?\b|考试|考卷|(?:期中|期末)考试?"
    r"|\b(?:mid[\s-]?term|final)\b[^.\n]{0,20}?\btest\w*",
    re.IGNORECASE,
)

#: 待办类型 → 公告关键词；顺序即归类优先级：一个日期同时提到考试和测验时按考试算
#: （「Final Exam 覆盖 Quiz 1-3 内容」应归为考试）。
_ANNOUNCEMENT_KIND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("exam", _EXAM_RE),
    ("quiz", _QUIZ_RE),
)

# 标题常只有「Quiz Reminder」。若正文明确写出了编号，去重和勾选都需保留这个区别。
_NUMBERED_EVENT = {
    kind: re.compile(
        rf"(?:{word}|{chinese})[ \t#-]*(?:No\.?[ \t]*)?\d{{1,2}}(?![a-z\d月/]|[:：]\d)"
        rf"|第[一二三四五六七八九十\d]{{1,3}}次(?:{chinese})",
        re.I,
    )
    for kind, word, chinese in (
        ("quiz", r"\bquiz", "小测验?|随堂测验?|测验"),
        ("exam", r"\bexam(?:ination)?", "考试"),
    )
}

#: 关键词之后最多检查这么多字符，避免把远处的日期牵强算成考试/测验日期。
_KEYWORD_DATE_WINDOW = 240

#: 关键词出现在这些语境里只是背景说明（考场调整、CET 考试准备等），不是这场考试本身。
#: 例如：「Due to the university's preparations for the CET-4 and CET-6 exams, our
#: DDA5002 class on Friday, December 11, will be moved…」不该生成一条考试待办。
_KIND_META_CONTEXT_RE = re.compile(
    r"(?:preparations?|prep)\s+for\b|CET-[46]\b|conflict\s+with\b|because\s+of\b",
    re.IGNORECASE,
)

#: 只看关键词前这么多个字符，足够覆盖「preparations for the CET-4 and CET-6」这类定语。
_KIND_CONTEXT_WINDOW = 80


# 并列编号才共享一个日期。“Review Quiz 1 before Quiz 2” 只指向后者。
EVENT_JOIN = re.compile(r"[\s,，、]*(?:and|&|和|与|及)?[\s,，、]*", re.I)
_EVENT_BACKGROUND_RE = re.compile(
    r"\b(?:review(?:ing)?(?: of)?|covers?|covered|recap(?: of)?|(?:solutions?|answers?) (?:to|for))\s+(?:the )?$"
    r"|\b(?:lecture|tutorial|seminar|workshop) (?:on|about|for) (?:the )?$"
    r"|(?:复习|回顾|覆盖|讲解)\s*(?:第[一二三四五六七八九十\d]+次)?$",
    re.I,
)
_EVENT_ALIAS_RE = re.compile(r"\b(quiz|exam(?:ination)?)[ \t#-]*(?:No\.?[ \t]*)?(\d{1,2})\b", re.I)


def event_key(label: str) -> str:
    """只归一化编号和分隔符，仍保留课程章节、分班等差异。"""
    return _EVENT_ALIAS_RE.sub(r"\1 \2", label.casefold())


def _event_matches(pattern: re.Pattern[str], text: str) -> Iterator[re.Match[str]]:
    """排除背景提及。只看本句，前一句回顾旧题不影响后面的新安排。"""
    for match in pattern.finditer(text):
        context = text[max(0, match.start() - _KIND_CONTEXT_WINDOW) : match.start()]
        context = re.split(r"[。；;\n]|(?<=\.)\s+", context)[-1]
        # 并列的旧题也属于回顾语境。
        context = re.sub(r"(?:quiz|exam)\s*#?\d+\s*(?:and|&|,)\s*$", "", context, flags=re.I)
        if _KIND_META_CONTEXT_RE.search(context) or _EVENT_BACKGROUND_RE.search(context):
            continue
        yield match


def _coordinated_labels(text: str, kind: str) -> list[str]:
    """从最后一个编号向前取紧邻的并列编号，保留原顺序和原写法。"""
    matches = list(_NUMBERED_EVENT[kind].finditer(text))
    first = 0
    for i, (a, b) in enumerate(pairwise(matches), 1):
        if not EVENT_JOIN.fullmatch(text[a.end() : b.start()]):
            first = i
    return [match[0] for match in matches[first:]]


def _event_labels(title: str, subject: str, kind: str) -> list[str]:
    """有多个编号时分开命名。单项仍采用原公告标题以便识别、去重和保留勾选。"""
    heading = _NUMBERED_EVENT[kind].findall(title)
    labels = _coordinated_labels(subject, kind)
    # 仅省略不带分班信息的更新前后缀，不合并 Section A 和 Section B。
    if len(heading) == 1 and re.fullmatch(
        rf"(?:update(?:d)?\s*[:：-]\s*{re.escape(heading[0])}|{re.escape(heading[0])}\s+update)",
        title,
        re.I,
    ):
        title = heading[0]
    if len(heading) > 1:
        return labels or _coordinated_labels(title, kind)
    if heading:
        if not labels or (len(labels) == 1 and event_key(heading[0]) == event_key(labels[0])):
            return [title]
        return labels
    # 测验公告也可能另行通知期末考。避免把“Quiz 1”写成考试的标题。
    own, other = (_EXAM_RE, _QUIZ_RE) if kind == "exam" else (_QUIZ_RE, _EXAM_RE)
    if other.search(title) and not own.search(title):
        if labels:
            return labels
        if event := re.search(
            r"(?:final|mid[ -]?term)\s+(?:exam(?:ination)?|test)\b|期[中末]考试", subject, re.I
        ):
            return [event[0]]
        return ["考试" if kind == "exam" else "测验"]
    return [
        label
        if not title or (title.casefold() == kind and label.casefold().startswith(kind))
        else f"{title} · {label}"
        for label in labels
    ] or [title or subject.strip()[:120]]


# 只在解析期间遮住完整日期，避免月份缩写、年份前的逗号和日号被当成断句或场次编号。
_DATE = "\ufffc"
_WEEKDAY = re.compile(
    r"(?:\b(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?)\.?|(?:星期|周|礼拜)[一二三四五六日天])"
    r"[ \t]*[,，]?[ \t]*$",
    re.I,
)
_DateReader = Callable[[str], Iterator[tuple[int, int, date]]]
_SPLIT = re.compile(
    r"[。；;\n!?！？]+|(?<!\bNo)\.\s+|"
    r"[,，]\s*(?=(?:and\s+)?(?:the date is|quiz|exam|registration|scores?|marks?|assignment|please|"
    r"报名|第.{1,3}次|成绩|请假|作业))|"
    r"\s+(?:and|but|while)\s+(?=(?:the\s+)?(?:first|second|quiz|exam|assignment|scores?|registration|please|submit|upload))",
    re.I,
)
# tutorial 可以是交作业的场合，只有报名、预约等事务本身才需要排除。
ADMIN_DEADLINE = re.compile(
    r"\b(?:bookings?|to book|workstations?|equipment|reserve|reservations?|tentative|"
    r"tutorial (?:attendance|slots?|requests?)|"
    r"registration|register|team formation|sign[- ]?up|CTE|teaching evaluation)\b"
    r"|预约|报名|暂定|评教|设备申请|申请设备",
    re.I,
)
_NON_EVENT = re.compile(
    r"\b(?:solutions?|answers?|results?|marks?|scores?|grades?|grading|feedback|"
    r"absence|leave request|mock|practice|"
    r"deadline|submission|submit(?:ted|ting)?|upload(?:ed|ing)?|due(?! to\b))\b"
    r"|讲解|答案|成绩|分数|请假|模拟|截止|提交|上交|上传",
    re.I,
)
_OTHER_SUBJECT = re.compile(
    r"\b(?:lecture|class|meeting|tutorial|seminar|workshop|office hours?|assignment|homework|lab)\b"
    r"|讲座|讨论课|答疑|作业|研讨会",
    re.I,
)
_REVIEW = re.compile(r"\b(?:review(?:ing)?|recap|revision session)\b|回顾|复习", re.I)
_CANCEL = re.compile(
    r"\b(?:cancell?ed|cancellation|called off|will not (?:be held|take place))\b|取消|停考", re.I
)
_MOVE = re.compile(
    r"\b(?:rescheduled|moved|postponed|changed|deferred|shifted|now (?:(?:be )?held|take place))\b"
    r"|(?:改期|更改|调整|推迟|延期|改)(?:至|到|为)|现定于|改期|延期|推迟",
    re.I,
)
_CONDITIONAL_CHANGE = re.compile(
    r"\b(?:if|unless|whether|may|might|could|possibly|potential|in case of)\b"
    r"|如果|假如|如遇|可能|若|是否",
    re.I,
)
# 变更谓语与场次之间只接受日期、助词及明确的日程用语。出现其他主语或否定词时，
# 不可仅凭同句出现的 cancelled 等词撤下旧行。
_CHANGE_LINK = re.compile(
    r"\b(?:the|this|it|they|both|all|originally|scheduled|for|on|at|am|pm|"
    r"will|has|have|had|was|were|is|are|be|been|being|now|officially|hereby|"
    r"date|previously|original)\b\.?|"
    r"(?:原定|定于|举行|安排|日期|现已|已经|将于|正式|现|于|由|从|的|已|将|被|均|全部)",
    re.I,
)
_CHANGE_OBJECT = re.compile(
    r"^\s*(?:of\s+)?(?:the\s+)?(?:final\s+|midterm\s+)?(?:quiz|exam(?:ination)?|test)\b"
    r"|^\s*(?:了|原定|于|在|举行|的|这场|本次|第[一二三四五六七八九十\d]+次|"
    + _DATE
    + r")*(?:测验|考试|期[末中]考|小测)",
    re.I,
)
_TIME_OR_PLACE = re.compile(
    r"\b(?:room|classroom|location|venue|online|zoom|time|format|duration)\b|"
    r"[a-z]{1,4}[- ]?\d{1,4}\b|\b\d{1,2}(?::\d{2}|\s*(?:am|pm)\b)|教室|地点|考场|线上|在线|时间|时长|点|形式",
    re.I,
)
_ORIGINAL = re.compile(r"(?<!as )\boriginally\b|(?<!按)原定", re.I)
_MAKEUP = re.compile(r"\bmake[ -]?up\b|补考|补测", re.I)
_FALLBACK = re.compile(
    r"^(?:[-*•\s]*" + _DATE + r"|(?:[-*•\s]*)(?:date|time|日期|时间|考试时间|测验时间)\s*[:：]|"
    r"(?:it|they|this|the test|the first|the second)\b|(?:现|已|将)?(?:定于|改|取消|延期))"
    r"|\b(?:held|scheduled|takes? place|will be on|date is)\b",
    re.I,
)


def _clauses(text: str, read: _DateReader) -> Iterator[tuple[str, list[date], str]]:
    """按句切开。并列编号和 respectively 共用一个分句，分别附日期的安排拆开。"""
    text = text.replace(_DATE, " ")
    pieces = []
    values = []
    end = 0
    for start, stop, day in read(text):
        if start < end:
            continue
        # 星期是日期的一部分，例如单独一行的 “Saturday, December 19”。
        # 与日期一起遮住，后续提取改期证据时仍可还原完整原文。
        if weekday := _WEEKDAY.search(text, end, start):
            start = weekday.start()
        pieces.extend((text[end:start], _DATE))
        values.append((day, text[start:stop]))
        end = stop
    pieces.append(text[end:])

    cursor = 0

    def unpack(part: str) -> tuple[str, list[date], str]:
        nonlocal cursor
        n = part.count(_DATE)
        group = values[cursor : cursor + n]
        cursor += n
        raw = iter(d for _, d in group)
        return part, [day for day, _ in group], re.sub(_DATE, lambda _: next(raw), part)

    start = 0
    masked = "".join(pieces)
    for sep in _SPLIT.finditer(masked):
        prefix = masked[start : sep.start()].strip()
        # 标签和值分行时仍属于同一分句，报名和成绩字段也必须保留其语境。
        if (
            prefix.endswith((":", "："))
            and sep[0].isspace()
            and masked.startswith(_DATE, sep.end())
        ):
            continue
        # “December 27, Quiz 1” 的逗号连接日期与场次。
        if sep[0][0] in ",，" and re.fullmatch(r"(?:on\s+|于)?" + _DATE, prefix, re.I):
            continue
        # 同一组编号不能仅因 and 或逗号分开。
        if not (
            _DATE in prefix or _CANCEL.search(prefix) or re.search(r"[。；;\n.!?！？]", sep[0])
        ):
            continue
        if prefix:
            yield unpack(prefix)
        start = sep.end()
    if tail := masked[start:].strip():
        yield unpack(tail)


def _kind(text: str) -> str:
    for kind, pattern in _ANNOUNCEMENT_KIND_PATTERNS:
        if any(_event_matches(pattern, text)):
            return kind
    return ""


def _direct_change(text: str, verb: re.Match[str]) -> bool:
    """允许“测验已取消”“它将改期”等直接叙述，排除同句的讲座、车辆等变更。"""
    before, after = text[: verb.start()], text[verb.end() :]
    if _CONDITIONAL_CHANGE.search(text):
        return False
    names = [
        m.end()
        for _, pattern in _ANNOUNCEMENT_KIND_PATTERNS
        for m in _event_matches(pattern, before)
    ]
    link = before[max(names, default=0) :]
    if not names and _CHANGE_OBJECT.match(after):
        link = re.sub(r"^(?:we|I)\b|^(?:我们|老师)", "", link, flags=re.I)
    remaining = _CHANGE_LINK.sub("", link).strip(" \t,，：:()（）-–—#" + _DATE + "0123456789")
    if remaining:
        return False
    if _OTHER_SUBJECT.match(after.lstrip()):
        return False
    # “will not be held in Room 201” 只否定原地点。
    if verb[0].lower().startswith("will not") and _TIME_OR_PLACE.search(after):
        return False
    if not names and _kind(after):
        return bool(_CHANGE_OBJECT.search(after))
    if verb[0].lower() == "cancellation" and after.strip(" ."):
        return False
    return not (verb[0] == "取消" and not names and after.strip(" 了"))


def _subject(text: str, previous: str, title: str, change: bool) -> tuple[str, str]:
    """标题只补足独立日期栏或明确的承接句，不把上文报名、请假、复习等日期当成考试。"""
    prefix, _, suffix = text.partition(_DATE)
    subject = prefix[-_KEYWORD_DATE_WINDOW:]
    if kind := _kind(subject):
        return kind, subject
    if (
        not prefix.strip(" -–—:：*•()（）") or re.fullmatch(r"(?:on|于|原定于)\s*", prefix, re.I)
    ) and (kind := _kind(suffix[:_KEYWORD_DATE_WINDOW])):
        return kind, suffix
    if _OTHER_SUBJECT.search(text) or not (change or _FALLBACK.search(text)):
        return "", ""
    for option in (previous, title):
        if (
            option
            and not _NON_EVENT.search(option)
            and not ADMIN_DEADLINE.search(option)
            and not _REVIEW.search(option)
            and (kind := _kind(option))
        ):
            return kind, option
    return "", ""


@dataclass(frozen=True)
class _Event:
    kind: str
    title: str
    day: date
    posted: date | None
    position: int
    notice: int


class Schedule:
    """仅在同一门课内核对明确变更。按公告发布日期判断先后，不依赖 BB 返回顺序。"""

    def __init__(self) -> None:
        self._events: list[_Event] = []
        self._changes: list[tuple[EventChange, date | None, int]] = []
        self._notice = 0

    def read(
        self, title: str, body: str, posted: date | None, read_dates: _DateReader, position: int
    ) -> None:
        if not (_QUIZ_RE.search(title + "\n" + body) or _EXAM_RE.search(title + "\n" + body)):
            return
        self._notice += 1
        previous = ""
        original: tuple[list[str], date, str] | None = None
        for source in (title, body):
            for text, days, raw in _clauses(source, read_dates):
                context, previous = previous, ""
                prior, original = original, None
                if (
                    _NON_EVENT.search(text)
                    or ADMIN_DEADLINE.search(text)
                    or _KIND_META_CONTEXT_RE.search(text)
                ):
                    continue
                if _REVIEW.search(text) and not re.search(
                    r"\bbefore (?:the )?(?:quiz|exam)\b", text, re.I
                ):
                    continue
                cancelled = any(_direct_change(text, m) for m in _CANCEL.finditer(text))
                moved = _MOVE.search(text)
                time_only = False
                if moved:
                    tail = text[moved.end() :]
                    time_only = _DATE not in tail and bool(_TIME_OR_PLACE.search(tail))
                    if not _direct_change(text, moved):
                        # 条件或否定改期后的备选日期不能反过来成为举行日。
                        days = days[: text.count(_DATE, 0, moved.start())]
                        moved = None
                    elif time_only:
                        moved = None
                changed = cancelled or bool(moved)
                kind, subject = _subject(text, context, title, changed)
                if not kind:
                    continue
                if not days and not changed:
                    previous = subject
                    continue
                labels = _event_labels(title, subject, kind)
                # 补考不能覆盖原场次，也不应继承标题中的普通测验编号。
                if _MAKEUP.search(text) and not _MAKEUP.search(title):
                    labels = [f"{label} · 补考" for label in labels]
                if len(labels) > 1 and (
                    ordinal := re.search(r"\b(?:the )?(first|second)\b", text, re.I)
                ):
                    labels = [labels[int(ordinal[1].lower() == "second")]]
                if (
                    changed
                    and len(labels) > 1
                    and not (
                        _NUMBERED_EVENT[kind].search(text)
                        or re.search(r"\b(?:both|all)\b|均|全部", text, re.I)
                    )
                ):
                    # 标题里有多个编号，仅凭正文的单数指代不能撤掉所有场次。
                    continue
                if (
                    _ORIGINAL.search(text.partition(_DATE)[0])
                    and not changed
                    and not time_only
                    and "照常" not in text
                ):
                    original = (labels, days[0], raw)
                    previous = subject
                    continue
                if changed:
                    # “原定于…，现改至…”或“… moved from … to …”只取变更后的日期。
                    new = None
                    if moved and not cancelled and _DATE in text[moved.end() :]:
                        tail = text[moved.end() :]
                        if not (
                            re.search(r"\bfrom\b", tail, re.I)
                            and not re.search(r"\b(?:to|until)\b", tail, re.I)
                        ):
                            new = days[-1]
                    old = days[0] if days and (not new or len(days) > 1) else None
                    if prior and prior[0] == labels:
                        old = old or prior[1]
                        raw = prior[2] + " " + raw
                    for label in labels:
                        self._changes.append(
                            (
                                EventChange(kind, label, old, new, raw[:320], cancelled),
                                posted,
                                self._notice,
                            )
                        )
                    if not new:
                        continue
                    days = [new]
                if not days:
                    continue
                # 同一句并列编号与同样数量的日期依次匹配。单个日期才由所有编号共享。
                if len(labels) == len(days):
                    pairs = zip(labels, days, strict=True)
                else:
                    pairs = ((label, days[0]) for label in labels)
                for label, when in pairs:
                    if not posted or when >= posted:
                        self._events.append(
                            _Event(kind, label, when, posted, position, self._notice)
                        )

    def resolve(self, oldest: date, changes: list[EventChange] | None) -> list[tuple[int, _Event]]:
        """先应用可唯一定位的改期和取消，再按举行日分别过滤每场和去重。"""
        active = list(self._events)
        for change, posted, notice in self._changes:
            earlier = [
                e
                for e in active
                if e.kind == change.kind
                and event_key(e.title) == event_key(change.title)
                and (e.notice == notice or (posted and e.posted and posted > e.posted))
                and e.day != change.new_date
                and (not change.old_date or change.old_date == e.day)
            ]
            if len({e.day for e in earlier}) == 1:
                # 旧公告可用于判断先后，但不能代替取消通知提供旧日期的凭据。
                if not change.old_date and any(e.notice == notice for e in earlier):
                    change = replace(change, old_date=earlier[0].day)
                active = [e for e in active if e not in earlier]
            # 超过回看期的历史变更不反复提醒。未知新日期的延期仍需告知用户。
            last = change.old_date if change.cancelled else change.new_date
            if last and last < oldest:
                continue
            if changes is not None and change not in changes:
                changes.append(change)
        distinct = {}
        for event in active:
            if event.day >= oldest:
                distinct.setdefault(
                    (event.kind, event_key(event.title), event.day), (event.position, event)
                )
        return list(distinct.values())
