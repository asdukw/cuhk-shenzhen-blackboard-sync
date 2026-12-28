"""公告纯文本解析、课程分发与 Markdown 渲染。

本模块仅处理纯文本、日期推理、课程分发与文件写入，**不在顶层导入 Playwright**，
确保仅需解析公告的测试与脚本可快速导入，不引入浏览器运行时依赖。
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from bb_sync.blackboard.models import Course, DueItem

if TYPE_CHECKING:
    from bb_sync.core.output import Console

_DUE_DATE_RE = re.compile(r"(\d{1,2}/\d{1,2}/\d{2,4})")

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

#: 英文日期两种语序；分隔允许空格或点（Oct.13 / Oct 13 / 13 November 2026）。
_MONTH_DAY_RE = re.compile(
    r"\b(?P<month>[A-Za-z]{3,12})\.?[ \t]*(?P<day>\d{1,2})(?:st|nd|rd|th)?(?!\d)"
    r"(?:\s*,?\s*(?P<year>\d{4})(?!\d))?",
    re.IGNORECASE,
)
_DAY_MONTH_RE = re.compile(
    r"\b(?P<day>\d{1,2})(?:st|nd|rd|th)?(?!\d)\s+(?P<month>[A-Za-z]{3,12})\.?"
    r"(?:\s*,?\s*(?P<year>\d{4})(?!\d))?",
    re.IGNORECASE,
)
_CN_DATE_RE = re.compile(
    r"(?:(?P<year>\d{4})\s*年\s*)?(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*日"
)

#: 公告里的课堂测验关键词；\b 防止把 coding_quiz-1.zip 这类内部下划线文件名当测验。
_QUIZ_RE = re.compile(r"\bquiz\w*|小测|随堂测|测验", re.IGNORECASE)

#: 考试关键词：exam 系词（含 examination）与中文说法，外加 midterm / final 与
#: test 的组合（Final Test、Midterm Make-up Test）。单独出现的 midterm / final /
#: test 不算——「final report」「test your code」这类日常措辞太容易误报。
#: exam 后必须直接收尾，否则 \bexam\w* 会把「for example」也算成考试。
_EXAM_RE = re.compile(
    r"\bexam(?:s|ination|inations)?\b|考试|考卷|(?:期中|期末)考"
    r"|\b(?:mid[\s-]?term|final)\b[^.\n]{0,20}?\btest\w*",
    re.IGNORECASE,
)

#: 待办类型 → 公告关键词；顺序即归类优先级：一条公告同时提到考试和测验时按考试算
#: （「Final Exam 覆盖 Quiz 1-3 内容」应归为考试）。
_ANNOUNCEMENT_KIND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("exam", _EXAM_RE),
    ("quiz", _QUIZ_RE),
)

#: 公告里的作业 / 项目名（带编号）：HW4、Assignment 2、Problem Set 3。
_ASSIGNMENT_NUMBERED_RE = re.compile(
    r"\b(?:homework|hw|assignment|project|lab|problem\s+set|pset)"
    r"\s*(?:assignment\s*)?#?\s*\d{1,2}\b",
    re.IGNORECASE,
)

#: 不带编号的作业名（Homework on Probabilistic Reasoning、Lab on sorting）。
#: 编号不再是硬性要求：教务也会用主题式命名，强制编号会把这类截止整条漏掉。
#: 主题必须显式跟在 on / about 后面——只出现一个 ``project`` 的裸词（如
#: ``Final project report``）分不清是不是截止，宁可不收。
_ASSIGNMENT_TOPIC_RE = re.compile(
    r"\b(?:homework|hw|assignment|project|lab|problem\s+set|pset)\b"
    r"\s+(?:on|about)\s+[A-Za-z][A-Za-z0-9'\u2019\- \t]{2,60}",
    re.IGNORECASE,
)

#: 主题式名字后面常跟着谓语（「… is assigned.」「… is due」），截掉保持标签可读。
_ASSIGNMENT_TAIL_RE = re.compile(
    r"\s+(?:is|are|was|were|has|have|had|will|would|shall|should|can|could|may|might"
    r"|due|deadline|submission|submit)\b.*$",
    re.IGNORECASE,
)

#: 截止表达；与日期出现在同一行才算作业 deadline。
_DEADLINE_RE = re.compile(r"\b(?:due|deadline|submit|submission)\b|截止|提交", re.IGNORECASE)

#: 关键词之后最多检查这么多字符，避免把远处的日期牵强算成考试/测验日期。
_KEYWORD_DATE_WINDOW = 240

#: 公告里的一次性事件（测验 / 考试）过了日期后仍然收录这么多天，更早的视为历史。
#: 公告页会列出整学期的公告，没有这条限制的话考完的测验会一直堆在 due.md 里。
_PAST_EVENT_RETENTION_DAYS = 7

#: 关键词出现在这些语境里只是背景说明（考场调整、CET 考试准备等），不是这场考试本身。
#: 例如：「Due to the university's preparations for the CET-4 and CET-6 exams, our
#: DDA5002 class on Friday, December 11, will be moved…」不该生成一条考试待办。
_KIND_META_CONTEXT_RE = re.compile(
    r"(?:preparations?|prep)\s+for\b|CET-[46]\b|conflict\s+with\b|because\s+of\b",
    re.IGNORECASE,
)

#: 只看关键词前这么多个字符，足够覆盖「preparations for the CET-4 and CET-6」这类定语。
_KIND_CONTEXT_WINDOW = 80

#: 课程代码匹配（用于从 ``Posted to:`` 前缀分发公告）
_ANNOUNCEMENT_COURSE_CODE_RE = re.compile(r"[A-Z]{3,4}\d{4}[A-Z]?")


def parse_due_date(text: str) -> date | None:
    """解析 Blackboard Due 文本里的 ``MM/DD/YY`` 或 ``MM/DD/YYYY`` 日期。"""
    match = _DUE_DATE_RE.search(text or "")
    if not match:
        return None
    raw = match.group(1)
    for fmt in ("%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _month_number(word: str) -> int | None:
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


def _find_dates(text: str, reference: date) -> list[tuple[int, date]]:
    """提取文本里的日期，返回按出现位置排序的 ``(位置, 日期)``；无效日期忽略。"""
    found: dict[int, date] = {}

    def add(pos: int, value: date | None) -> None:
        if value is not None and pos not in found:
            found[pos] = value

    for match in _DUE_DATE_RE.finditer(text):
        add(match.start(), parse_due_date(match.group(1)))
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
        )
    for pattern in (_MONTH_DAY_RE, _DAY_MONTH_RE):
        for match in pattern.finditer(text):
            month = _month_number(match.group("month"))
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
            )
    return sorted(found.items())


def parse_announcement_date(text: str, *, reference: date | None = None) -> date | None:
    """解析公告文本里的第一个日期；缺年份时用 reference（默认今天）补全。"""
    if not text:
        return None
    dates = _find_dates(text, reference or date.today())
    return dates[0][1] if dates else None


def _pick_future_date(candidates: list[tuple[int, date]], posted: date | None) -> date | None:
    """取第一个不早于公告发布时间的日期；全部早于发布时间视为历史信息。"""
    if posted is None:
        return candidates[0][1] if candidates else None
    for _, value in candidates:
        if value >= posted:
            return value
    return None


def _announcement_kind(text: str) -> tuple[str, re.Pattern[str]] | None:
    """判断公告属于哪类待办，返回 ``(kind, 关键词正则)``；都不命中返回 None。"""
    for kind, pattern in _ANNOUNCEMENT_KIND_PATTERNS:
        if any(_event_matches(pattern, text)):
            return kind, pattern
    return None


def _event_matches(pattern: re.Pattern[str], text: str) -> Iterator[re.Match[str]]:
    """逐个返回像「事件本身」的关键词命中，跳过背景说明里的泛泛提及。"""
    for match in pattern.finditer(text):
        context = text[max(0, match.start() - _KIND_CONTEXT_WINDOW) : match.start()]
        if _KIND_META_CONTEXT_RE.search(context):
            continue
        yield match


def _extract_keyword_date(
    title: str, body: str, posted: date | None, pattern: re.Pattern[str]
) -> date | None:
    """从公告里定位关键词附近的日期。

    只取关键词**之后** ``_KEYWORD_DATE_WINDOW`` 个字符内的日期：日期必须写在
    测验 / 考试名称后面，避免把关键词之前的作业截止日期误当成考试日期。

    不按空行截断：常见写法是「标题一行 + 空行 + Date: …」（期中考试公告尤其如此），
    截断到第一段会把紧跟着的考试日期丢掉——DDA5002 / MDS5020 的期中就是这样漏报的。
    """
    reference = posted or date.today()
    if any(_event_matches(pattern, title)):
        chosen = _pick_future_date(_find_dates(title, reference), posted)
        if chosen:
            return chosen
    text = f"{title}\n{body}" if body else title
    for match in _event_matches(pattern, text):
        window = text[match.end() : match.end() + _KEYWORD_DATE_WINDOW]
        chosen = _pick_future_date(_find_dates(window, reference), posted)
        if chosen:
            return chosen
    return None


def _announcement_label_from_body(body: str, pattern: re.Pattern[str]) -> str:
    """标题为空时，用正文里带关键词的那一行兜底做条目标题。"""
    for line in body.splitlines():
        if any(_event_matches(pattern, line)):
            return line.strip()[:120]
    return ""


def parse_announcement_due_items(
    entries: list[dict[str, str]], course: Course, *, today: date | None = None
) -> list[DueItem]:
    """把公告里可预期的日期整理成待办条目。

    两类来源：

    - **测验 / 考试**：命中关键词后取关键词之后的日期（见 :func:`_extract_keyword_date`）；
    - **作业 deadline**：逐行找同时含日期与截止表达的行，并要求行内（或上一行、
      公告标题）能认出作业名：``HW4`` / ``Assignment 2`` 这类带编号写法，或
      ``Homework on Probabilistic Reasoning`` 这类主题式写法都可以。没有作业语境的
      日期太容易是别的事情，宁可不收。

    读不出日期、日期早于公告发布时间、或日期已过去超过 ``_PAST_EVENT_RETENTION_DAYS``
    天的条目一律跳过：避免把「复习资料里提到 quiz」误当成待办；已经考完的测验 / 考试
    只值得回看，不该继续占着待办位。
    """
    oldest = (today or date.today()) - timedelta(days=_PAST_EVENT_RETENTION_DAYS)
    items: list[DueItem] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        title = _clean_announcement_text(str(entry.get("title") or "")).replace("\n", " ").strip()
        body = _clean_announcement_text(str(entry.get("body_markdown") or entry.get("body") or ""))
        if not title and not body:
            continue
        posted = parse_announcement_date(str(entry.get("posted_on") or ""))

        matched = _announcement_kind(f"{title}\n{body}" if body else title)
        if matched is not None:
            kind, pattern = matched
            due_date = _extract_keyword_date(title, body, posted, pattern)
            if due_date is not None and due_date >= oldest:
                label = (
                    title
                    or _announcement_label_from_body(body, pattern)
                    or course.code
                    or course.title
                )
                _append_announcement_item(items, seen, course, label, due_date, kind)

        for due_date, label in _extract_assignment_deadlines(title, body, posted):
            if due_date >= oldest:
                _append_announcement_item(items, seen, course, label, due_date, "assignment")
    return items


def _append_announcement_item(
    items: list[DueItem],
    seen: set[tuple[str, str]],
    course: Course,
    label: str,
    due_date: date,
    kind: str,
) -> None:
    """按「日期 + 标题」去重后新增条目（同一公告里两处提到同一件事只留一条）。"""
    key = (due_date.isoformat(), label.casefold())
    if key in seen:
        return
    seen.add(key)
    items.append(
        DueItem(
            course_id=course.bb_id,
            course_code=course.code,
            course_title=course.title,
            title=label,
            due_date=due_date,
            kind=kind,
        )
    )


def _clean_assignment_label(text: str) -> str:
    """把抽到的作业名压成一行，并截掉后面的谓语与标点。"""
    label = re.sub(r"\s+", " ", text).strip(" -—:：*。.,;")
    label = _ASSIGNMENT_TAIL_RE.sub("", label)
    return label.strip(" -—:：*。.,;")


def _assignment_label(line: str, previous: str, title: str) -> str | None:
    """从截止行、上一行或公告标题里取出作业名；都认不出时返回 None。

    先找带编号的写法（``HW4``、``Assignment 2``），再接受不带编号的主题式写法
    （``Homework on Probabilistic Reasoning``）。上一行的兜底对应「小节标题 + 单独一行
    Deadline」的写法，例如 ``2. Coding Assignment 2 Release`` 下面才是
    ``- Deadline: 23:59, November 2, 2026``；主题式名字优先取公告标题，避免把
    ``Homework on X is assigned.`` 整句当成任务名。
    """
    for source in (line, previous, title):
        match = _ASSIGNMENT_NUMBERED_RE.search(source)
        if match:
            return _clean_assignment_label(match.group(0))

    for source in (title, line, previous):
        match = _ASSIGNMENT_TOPIC_RE.search(source)
        if match:
            label = _clean_assignment_label(match.group(0))
            if label:
                return label
    return None


def _extract_assignment_deadlines(
    title: str, body: str, posted: date | None
) -> list[tuple[date, str]]:
    """逐行找出「日期 + 截止表达 + 可识别作业名」的作业 deadline。"""
    reference = posted or date.today()
    found: list[tuple[date, str]] = []
    previous = ""
    for line in body.splitlines():
        text = line.strip()
        if not text:
            continue
        if _DEADLINE_RE.search(text):
            dates = _find_dates(text, reference)
            label = _assignment_label(text, previous, title)
            if dates and label:
                found.append((dates[0][1], label))
        previous = text
    return found


def _clean_announcement_text(value: str) -> str:
    """归一文本：压缩行尾空白，但保留段落和列表产生的换行。"""
    text = value.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def build_announcements_markdown(course_title: str, entries: list[dict[str, str]]) -> str:
    """把结构化公告条目渲染为 ``announcements.md`` 内容。"""
    lines = [f"# {course_title} — 公告", ""]
    for entry in entries:
        title = _clean_announcement_text(entry.get("title", "")).replace("\n", " ") or "(无标题)"
        posted_on = _clean_announcement_text(entry.get("posted_on", "")).replace("\n", " ")
        body = _clean_announcement_text(entry.get("body_markdown") or entry.get("body", ""))
        posted_by = _clean_announcement_text(entry.get("posted_by", ""))

        lines.extend([f"## {title}", ""])
        if posted_on:
            lines.extend([f"> {posted_on}", ""])
        if body:
            lines.extend([body, ""])
        if posted_by:
            lines.extend([f"> {posted_by.replace(chr(10), chr(10) + '> ')}", ""])
    return "\n".join(lines).rstrip() + "\n"


def _posted_to(entry: dict[str, str]) -> str:
    """取公告的投递目标：优先独立字段，旧形态则从 ``Posted to:`` 行兜底提取。"""
    value = str(entry.get("posted_to") or "").strip()
    if value:
        return value
    for line in str(entry.get("posted_by") or "").splitlines():
        text = line.strip()
        if text.casefold().startswith("posted to:"):
            return text.split(":", 1)[1].strip()
    return ""


def _announcement_target_key(text: str) -> str:
    """公告页与课程列表的标题比较键：折叠空白并忽略大小写。"""
    return re.sub(r"\s+", " ", text or "").strip().casefold()


def _posted_course_codes(posted_to: str) -> set[str]:
    """提取 ``Posted to:`` 冒号前缀里的课程代码（兼容交叉列出的多个代码）。"""
    prefix = posted_to.split(":", 1)[0]
    return {match.group(0).upper() for match in _ANNOUNCEMENT_COURSE_CODE_RE.finditer(prefix)}


def group_announcement_entries(
    entries: list[dict[str, str]], courses: list[Course]
) -> dict[str, list[dict[str, str]]]:
    """把全局公告按 ``Posted to:`` 分发到课程，返回 ``{course.bb_id: entries}``。

    优先按规范化后的课程标题精确匹配；交叉列出课程在「我的课程」与公告页的标题
    不同（如只显示 MDS5122，而公告写 ``AIR5011/MDS5122:...``），再按 ``Posted to:``
    前缀里的课程代码兜底。只有唯一命中才分发：机构公告、未选课程和歧义命中都忽略，
    避免把公告写错课程。
    """
    groups: dict[str, list[dict[str, str]]] = {course.bb_id: [] for course in courses}
    by_title: dict[str, list[Course]] = {}
    for course in courses:
        key = _announcement_target_key(course.title)
        if key:
            by_title.setdefault(key, []).append(course)

    for entry in entries:
        posted_to = _posted_to(entry)
        if not posted_to:
            continue
        matches = by_title.get(_announcement_target_key(posted_to), [])
        if not matches:
            codes = _posted_course_codes(posted_to)
            matches = [course for course in courses if course.code and course.code.upper() in codes]
        if len(matches) == 1:
            groups[matches[0].bb_id].append(entry)
    return groups


def write_announcements(
    course: Course,
    course_dir: Path,
    entries: list[dict[str, str]],
    dry_run: bool,
    console: Console,
) -> int:
    """把已分发到该课程的公告写入 ``announcements.md``；返回条数（失败不阻塞主流程）。"""
    count = len(entries)
    if not count or dry_run:
        return count
    try:
        course_dir.mkdir(parents=True, exist_ok=True)
        (course_dir / "announcements.md").write_text(
            build_announcements_markdown(course.title, entries), encoding="utf-8"
        )
        console.log(f"    公告 x{count} → announcements.md")
    except Exception as exc:
        console.warn(f"公告写入失败（{course.code or course.title}）: {exc}")
        return 0
    return count


__all__ = [
    "build_announcements_markdown",
    "group_announcement_entries",
    "parse_announcement_date",
    "parse_announcement_due_items",
    "parse_due_date",
    "write_announcements",
]
