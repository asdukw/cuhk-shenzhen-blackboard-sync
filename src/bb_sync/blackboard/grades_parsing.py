"""成绩页面的纯解析逻辑（零浏览器依赖）。

浏览器抓取在 :mod:`bb_sync.blackboard.grades`；本模块只处理已经取到的原始字段，
便于离线测试多种 My Grades 页面变体，并保持 ``commands`` / ``core`` 在 ``--help``
时不会拖入 Playwright。

解析目标与现状：

- 复用 ``status`` 已有的字段抽取：条目名、截止、最后活动、状态、得分、满分；
- 补上 ``status`` 丢弃的信息：``Total`` / ``Weighted Total`` 总评行、权重、类别、
  公布标记与教师反馈；
- 页面没有的字段一律保持空串，由渲染层显示清晰占位，不猜造数值。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date

from bb_sync.blackboard.models import (
    Course,
    CourseGrades,
    GradeItem,
    GradeSummary,
    TotalCheck,
)
from bb_sync.blackboard.status_parsing import normalize_status, status_label

#: 空分数 / 未评分页面文案；出现这些时不把它当成真实得分。
_BLANK_SCORES = frozenset(
    {
        "",
        "-",
        "--",
        "—",
        "–",
        "n/a",
        "na",
        "none",
        "no grade",
        "not graded",
        "not yet graded",
        "ungraded",
        "暂无",
        "未评分",
        "尚未评分",
        "未公布",
    }
)

#: 总评行标题的机器分类；先判加权，避免 ``weighted total`` 被当成普通 ``total``。
_WEIGHTED_SUMMARY_TITLES = frozenset(
    {
        "weightedtotal",
        "weightedgrade",
        "weightedscore",
        "weighted",
        "加权总评",
        "加权总分",
        "加权成绩",
    }
)
_TOTAL_SUMMARY_TITLES = frozenset(
    {
        "total",
        "totalgrade",
        "gradetotal",
        "totalrow",
        "coursetotal",
        "finalgrade",
        "总评",
        "总评成绩",
        "总计",
        "总分",
    }
)
_WEIGHTED_SUFFIXES = ("weightedtotal", "加权总评", "加权总分", "加权成绩")
_TOTAL_SUFFIXES = ("total", "总评", "总评成绩", "总计", "总分")

_WEIGHT_PREFIXES = ("weight:", "weight", "权重:", "权重", "占比:", "占比")
_CATEGORY_PREFIXES = ("category:", "category", "类别:", "类别")

_TRUE_FLAGS = frozenset({"1", "true", "yes", "y", "published", "已公布", "显示"})
_FALSE_FLAGS = frozenset({"0", "false", "no", "n", "unpublished", "未公布", "隐藏"})

#: 课程标题里的学期标记，如 ``2026-27 Term 1`` / ``2025-26 Semester 2``。
_TERM_RANGE_RE = re.compile(
    r"(?P<start>\d{4})\s*[-–—/]\s*(?P<end>\d{2,4})\s*"
    r"(?:term|semester|学期)\s*(?P<term>[123]|summer|fall|spring)",
    re.IGNORECASE,
)
_TERM_SINGLE_RE = re.compile(
    r"(?P<start>\d{4})\s+(?:term|semester|学期)\s*(?P<term>[123]|summer|fall|spring)",
    re.IGNORECASE,
)

#: 月份前三字母 → 月号（与公告解析一致的容错策略）。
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
_MONTH_DAY_RE = re.compile(
    r"\b(?P<month>[A-Za-z]{3,12})\.?[ \t]+(?P<day>\d{1,2})(?:st|nd|rd|th)?(?!\d)"
    r"(?:\s*,?\s*(?P<year>\d{4})(?!\d))?",
    re.IGNORECASE,
)
_DAY_MONTH_RE = re.compile(
    r"\b(?P<day>\d{1,2})(?:st|nd|rd|th)?(?!\d)\s+(?P<month>[A-Za-z]{3,12})\.?"
    r"(?:\s*,?\s*(?P<year>\d{4})(?!\d))?",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"(?P<year>\d{4})[-/](?P<month>\d{1,2})[-/](?P<day>\d{1,2})")
_SLASH_DATE_RE = re.compile(r"(?P<month>\d{1,2})/(?P<day>\d{1,2})/(?P<year>\d{2,4})")
_CN_DATE_RE = re.compile(
    r"(?:(?P<year>\d{4})\s*年\s*)?(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*日"
)


#: 页面 Total 与可见已评分项之和的容差（分）；浮点与四舍五入误差不触发提示。
TOTAL_TOLERANCE = 0.5

#: 从 ``43.35`` / ``/51`` 这类页面文本里取第一个数值。
_SCORE_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _clean(text: object) -> str:
    return " ".join(str(text or "").split())


def _compact(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def _strip_prefix(text: str, prefixes: Sequence[str]) -> str:
    """去掉页面里的 ``Weight:`` / ``Category:`` 标签，只留用户要看的值。"""
    cleaned = _clean(text)
    folded = cleaned.casefold()
    for prefix in prefixes:
        if folded.startswith(prefix):
            return cleaned[len(prefix) :].lstrip("：: ").strip()
    return cleaned


def is_blank_score(value: str) -> bool:
    """页面上的得分是否是「没有分数」的占位。"""
    return _clean(value).casefold() in _BLANK_SCORES


def parse_published_flag(value: object) -> bool | None:
    """解析页面显式公布标记；无法判定时返回 ``None``，交给调用方推断。"""
    folded = _clean(value).casefold()
    if folded in _TRUE_FLAGS:
        return True
    if folded in _FALSE_FLAGS:
        return False
    return None


def summary_kind(title: str) -> str:
    """判断一行标题是普通条目、``total`` 还是 ``weighted`` 总评。"""
    compact = _compact(title)
    if compact in _WEIGHTED_SUMMARY_TITLES or compact.endswith(_WEIGHTED_SUFFIXES):
        return "weighted"
    if compact in _TOTAL_SUMMARY_TITLES or compact.endswith(_TOTAL_SUFFIXES):
        return "total"
    return ""


def _summary_title(raw_title: str, kind: str) -> str:
    cleaned = _clean(raw_title)
    if cleaned:
        compact = _compact(cleaned)
        if compact in {
            "finalgrade",
            "gradetotal",
            "gradetotalrow",
            "totalgrade",
            "totalrow",
            "gradetotalcolumn",
        }:
            return "Total"
        if "weighted" in compact:
            return "Weighted Total"
        return cleaned
    return "Weighted Total" if kind == "weighted" else "Total"


def _summary_from_raw(raw: Mapping[str, object], *, fallback_kind: str = "") -> GradeSummary | None:
    title = _clean(raw.get("title"))
    kind = summary_kind(title) or fallback_kind
    grade = _clean(raw.get("grade"))
    points = _clean(raw.get("points_possible"))
    weight = _strip_prefix(_clean(raw.get("weight")), _WEIGHT_PREFIXES)
    if not title and not grade and not points:
        return None
    if not kind:
        # 原始行里明确写着 ``Total`` / ``Weighted Total`` 才进总评；其余当作普通条目。
        return None
    return GradeSummary(
        title=_summary_title(title, kind),
        grade=grade,
        points_possible=points,
        weight=weight,
    )


def _published(raw_published: object, grade: str) -> bool:
    """公布状态：页面显式标记优先，否则「有分数即已公布」。"""
    explicit = parse_published_flag(raw_published)
    if explicit is not None:
        return explicit
    return not is_blank_score(grade)


def parse_grade_item(raw: Mapping[str, object], course: Course) -> GradeItem | None:
    """把 My Grades 的一行原始字段转换成领域对象；空标题或总评行返回 ``None``。"""
    title = _clean(raw.get("title"))
    if not title or summary_kind(title):
        return None
    grade = _clean(raw.get("grade"))
    return GradeItem(
        course_id=course.bb_id,
        course_code=course.code,
        course_title=course.title,
        title=title,
        status=normalize_status(
            str(raw.get("status_text") or ""),
            str(raw.get("status_alt") or ""),
            str(raw.get("row_class") or ""),
        ),
        grade=grade,
        points_possible=_clean(raw.get("points_possible")),
        weight=_strip_prefix(_clean(raw.get("weight")), _WEIGHT_PREFIXES),
        category=_strip_prefix(_clean(raw.get("category")), _CATEGORY_PREFIXES),
        due_text=_strip_prefix(_clean(raw.get("due_text")), ("due:", "due", "截止:", "截止")),
        last_activity=_clean(raw.get("last_activity")),
        published=_published(raw.get("published"), grade),
        feedback=_clean(raw.get("feedback")),
    )


def _pick_summary(
    current: GradeSummary | None, candidate: GradeSummary | None
) -> GradeSummary | None:
    """同一门课出现多个总评候选时，保留信息更完整的那一条。"""
    if candidate is None:
        return current
    if current is None:
        return candidate
    if (candidate.grade or candidate.points_possible) and not (
        current.grade or current.points_possible
    ):
        return candidate
    return current


def parse_gradebook(
    raw_rows: Iterable[Mapping[str, object]],
    raw_totals: Iterable[Mapping[str, object]] = (),
    course: Course | None = None,
    *,
    include_stale: bool = False,
) -> CourseGrades:
    """把 My Grades 表格行与独立总评元素合并成一门课的成绩。

    ``course`` 省略时生成占位课程信息，便于纯解析测试；真实调用总会传入课程。
    """
    target = course or Course(bb_id="", title="")
    result = CourseGrades(
        course_id=target.bb_id,
        course_code=target.code,
        course_title=target.title,
    )

    for raw in raw_rows:
        title = _clean(raw.get("title"))
        kind = summary_kind(title)
        if kind:
            summary = _summary_from_raw(raw, fallback_kind=kind)
            if kind == "weighted":
                result.weighted_total = _pick_summary(result.weighted_total, summary)
            else:
                result.total = _pick_summary(result.total, summary)
            continue
        item = parse_grade_item(raw, target)
        if item is not None:
            result.items.append(item)

    for raw in raw_totals:
        summary = _summary_from_raw(raw, fallback_kind="total")
        if summary is None:
            continue
        if summary_kind(summary.title) == "weighted":
            result.weighted_total = _pick_summary(result.weighted_total, summary)
        else:
            result.total = _pick_summary(result.total, summary)

    result.items, result.hidden_stale = split_stale_items(
        result.items,
        target.title,
        include_stale=include_stale,
    )
    # 核对放在旧学期行过滤之后：被隐藏的行既不参与统计，也不会误触发提示。
    result.total_check = build_total_check(result)
    return result


def parse_term_start(course_title: str) -> date | None:
    """从课程标题解析本学期起点；无法识别学期时不启用旧学期隐藏。

    Blackboard 课程标题通常带 ``2026-27 Term 1`` 这类学年学期前缀。学期起点按
    校历惯例取值：Term 1 = 起始年 9 月 1 日，Term 2 = 次年 1 月 1 日，
    Summer / Term 3 = 次年 5 月 1 日。只用于判定明显早于本学期的遗留行。
    """
    title = (course_title or "").replace("\u2013", "-").replace("\u2014", "-")
    match = _TERM_RANGE_RE.search(title) or _TERM_SINGLE_RE.search(title)
    if match is None:
        return None
    start_year = int(match.group("start"))
    term = match.group("term").casefold()
    if term == "1" or term == "fall":
        return date(start_year, 9, 1)
    if term == "2" or term == "spring":
        return date(start_year + 1, 1, 1)
    return date(start_year + 1, 5, 1)


def parse_grade_due_date(text: str) -> date | None:
    """解析 My Grades 截止文本里的日期；缺少年份或无法识别时返回 ``None``。"""
    cleaned = _clean(text)
    if not cleaned:
        return None
    for pattern in (_ISO_DATE_RE, _SLASH_DATE_RE, _CN_DATE_RE):
        match = pattern.search(cleaned)
        if match is None:
            continue
        year_raw = match.group("year")
        if not year_raw:
            return None
        year = int(year_raw)
        if year < 100:
            year += 2000
        try:
            return date(year, int(match.group("month")), int(match.group("day")))
        except ValueError:
            return None
    for pattern in (_MONTH_DAY_RE, _DAY_MONTH_RE):
        for match in pattern.finditer(cleaned):
            month = _MONTH_BY_PREFIX.get(match.group("month")[:3].casefold())
            year_raw = match.group("year")
            if month is None or not year_raw:
                continue
            try:
                return date(int(year_raw), month, int(match.group("day")))
            except ValueError:
                continue
    return None


def is_stale_upcoming(item: GradeItem, term_start: date | None) -> bool:
    """判断一行是否是旧学期遗留的未提交 / 未公布行。

    规则（必须同时满足，避免误伤本学期正常 upcoming 或已提交待评分项）：

    1. 课程标题能解析出本学期起点；
    2. 页面状态归一后是 ``upcoming``（``grading`` 等状态一律保留）；
    3. 未公布且没有真实分数（空串、``-`` 等占位）；
    4. 截止日期可解析，且严格早于本学期起点。
    """
    if term_start is None or item.status != "upcoming":
        return False
    if item.published or not is_blank_score(item.grade):
        return False
    due = parse_grade_due_date(item.due_text)
    return due is not None and due < term_start


def split_stale_items(
    items: Sequence[GradeItem],
    course_title: str,
    *,
    include_stale: bool = False,
) -> tuple[list[GradeItem], int]:
    """按旧学期规则过滤条目，返回 ``(保留条目, 隐藏数量)``。

    ``include_stale=True`` 时保留全部条目并给遗留行打上 ``stale=True``，
    此时隐藏数量为 0；默认隐藏时被隐藏的行为从列表中移除。
    """
    term_start = parse_term_start(course_title)
    kept: list[GradeItem] = []
    hidden = 0
    for item in items:
        stale = is_stale_upcoming(item, term_start)
        if not stale:
            kept.append(item)
        elif include_stale:
            kept.append(replace(item, stale=True))
        else:
            hidden += 1
    return kept, hidden


def _score_pair(grade: str, points: str) -> tuple[float, float] | None:
    """把 ``43.35`` + ``/51`` 解析成 ``(得分, 满分)``；缺项或非正满分返回 ``None``。"""
    grade_text = _clean(grade)
    points_text = _clean(points)
    if is_blank_score(grade_text) or is_blank_score(points_text):
        return None
    grade_match = _SCORE_NUMBER_RE.search(grade_text)
    points_match = _SCORE_NUMBER_RE.search(points_text)
    if grade_match is None or points_match is None:
        return None
    denominator = float(points_match.group())
    if denominator <= 0:
        return None
    return float(grade_match.group()), denominator


def visible_graded_sum(items: Iterable[GradeItem]) -> tuple[float, float] | None:
    """统计当前可见的已评分条目之和，返回 ``(得分合计, 满分合计)``。

    只累加同时有真实分数与正满分的条目：未公布、无分数、缺满分的行都不参与，
    避免把 ``-`` 当成 0 分；``stale=True`` 的旧学期遗留行即使被
    ``--include-stale`` 显示也不参与统计。没有任何可累加条目时返回 ``None``。
    """
    total_grade = 0.0
    total_points = 0.0
    counted = 0
    for item in items:
        if item.stale:
            continue
        pair = _score_pair(item.grade, item.points_possible)
        if pair is None:
            continue
        total_grade += pair[0]
        total_points += pair[1]
        counted += 1
    if not counted:
        return None
    return round(total_grade, 2), round(total_points, 2)


def build_total_check(course: CourseGrades) -> TotalCheck | None:
    """对比页面总评与可见已评分项之和，仅在超出容差时返回核对结果。

    规则：

    1. 优先用页面 ``Total``，它缺分数时退回 ``Weighted Total``；
    2. 页面总评或可见条目没有可比数值（如 ``-``、缺满分）时不做判定；
    3. 得分与满分分别比较，任一差值超过 :data:`TOTAL_TOLERANCE` 才算不一致；
    4. 只用于提示，总评数值一律以页面原值为准，不推算不可见条目。
    """
    visible = visible_graded_sum(course.items)
    if visible is None:
        return None
    for summary in (course.total, course.weighted_total):
        if summary is None:
            continue
        page = _score_pair(summary.grade, summary.points_possible)
        if page is None:
            continue
        check = TotalCheck(
            summary=summary.title,
            page_grade=page[0],
            page_points=page[1],
            visible_grade=visible[0],
            visible_points=visible[1],
            tolerance=TOTAL_TOLERANCE,
        )
        return check if check.mismatch else None
    return None


def score_text(grade: str, points: str = "", *, published: bool = True) -> str:
    """人读得分：合并 ``85`` + ``/100``，未公布 / 无分数时给出清晰占位。"""
    cleaned = _clean(grade)
    if is_blank_score(cleaned):
        return "-" if published else "未公布"
    points_clean = _clean(points)
    if not points_clean:
        return cleaned
    if points_clean.startswith("/"):
        return f"{cleaned}{points_clean}"
    return f"{cleaned}/{points_clean}"


def field_text(value: str, *, placeholder: str = "-") -> str:
    """空字段的终端 / Markdown 占位。"""
    cleaned = _clean(value)
    return cleaned or placeholder


__all__ = [
    "TOTAL_TOLERANCE",
    "build_total_check",
    "field_text",
    "is_blank_score",
    "is_stale_upcoming",
    "parse_grade_due_date",
    "parse_grade_item",
    "parse_gradebook",
    "parse_published_flag",
    "parse_term_start",
    "score_text",
    "split_stale_items",
    "status_label",
    "summary_kind",
    "visible_graded_sum",
]
