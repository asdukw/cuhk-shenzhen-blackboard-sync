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

from collections.abc import Iterable, Mapping, Sequence

from bb_sync.blackboard.models import Course, CourseGrades, GradeItem, GradeSummary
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

    return result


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
    "field_text",
    "is_blank_score",
    "parse_grade_item",
    "parse_gradebook",
    "parse_published_flag",
    "score_text",
    "status_label",
    "summary_kind",
]
