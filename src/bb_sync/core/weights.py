"""配置手动权重：读取 ``weights``、类别归因与加权估算。

本模块是纯逻辑，不导入 Playwright / Rich / 外部解析库；``grades`` 命令在函数内
延迟导入它，``--help`` 冷启动不会因此多付依赖成本。

权重只来自 ``config.yaml`` 的 ``weights``（课程代码 → 类别 / 关键词 → 百分比）：:

    weights:
      CSC5010:
        Homework: 30
        Midterm: 20
        Project: 50

归因时先按类别名做整词匹配，再按内置别名（Homework / Assignment / Project /
Midterm / Final / Quiz ...）匹配条目标题与页面类别字段；无法唯一归因的条目不硬塞
权重，只在估算里列出来。配置里没有该课程权重时不产生任何估算。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import replace

from bb_sync.blackboard.models import (
    Course,
    CourseGrades,
    GradeItem,
    WeightCategory,
    WeightEstimate,
    WeightsInfo,
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")

#: 常见成绩类别别名。键是内部规范类别，值同时用于识别权重表类别和成绩条目。
_CATEGORY_ALIASES: dict[str, tuple[str, ...]] = {
    "homework": ("homework", "home work", "hw", "作业", "平时作业"),
    "assignment": (
        "assignment",
        "assignments",
        "programming assignment",
        "written assignment",
        "作业",
        "任务",
    ),
    "project": ("project", "projects", "course project", "group project", "项目", "课程项目"),
    "midterm": ("midterm", "mid term", "mid-term", "midterm exam", "期中", "期中考试"),
    "final": ("final", "finals", "final exam", "期末考试", "期末"),
    "quiz": ("quiz", "quizzes", "小测", "测验", "随堂测验"),
    "exam": ("exam", "exams", "test", "tests", "考试"),
    "lab": ("lab", "labs", "laboratory", "实验"),
    "tutorial": ("tutorial", "tutorials", "recitation", "指导"),
    "participation": (
        "participation",
        "class participation",
        "attendance",
        "课堂参与",
        "参与",
        "出勤",
    ),
    "presentation": ("presentation", "presentations", "demo", "展示", "演讲"),
    "report": ("report", "reports", "报告"),
    "paper": ("paper", "papers", "essay", "essays", "论文"),
    "discussion": ("discussion", "discussions", "讨论"),
    "reading": (
        "reading",
        "readings",
        "阅读",
    ),
}


def format_number(value: float) -> str:
    """把权重 / 估算数值渲染成紧凑文本（``30.0`` → ``30``，``12.5`` 保留）。"""
    rounded = round(float(value), 2)
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:g}"


def _norm(text: object) -> str:
    """归一化文本：大小写、全角百分号与标点都不影响匹配。"""
    raw = str(text or "").casefold().replace("％", "%")
    raw = re.sub(r"[\u2010-\u2015\u2212]", "-", raw)
    raw = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", raw)
    return " ".join(raw.split())


def _phrase_in(text: str, phrase: str) -> bool:
    """整词 / 整体包含判断；中文按连续片段，英文按空格边界。"""
    if not phrase:
        return False
    if _CJK_RE.search(phrase):
        return phrase.replace(" ", "") in text.replace(" ", "")
    return f" {phrase} " in f" {text} "


def _canonical_tags(text: str) -> set[str]:
    """把类别名 / 条目名映射到规范类别集合。"""
    normalized = _norm(text)
    tags: set[str] = set()
    for canonical, aliases in _CATEGORY_ALIASES.items():
        if any(_phrase_in(normalized, _norm(alias)) for alias in aliases):
            tags.add(canonical)
    return tags


def _course_keys(course: Course) -> list[str]:
    """课程的查找键，全部大写；顺序为代码、本地目录名、标题。"""
    keys: list[str] = []
    for value in (course.code, course.slug, course.title):
        cleaned = str(value or "").strip().upper()
        if cleaned and cleaned not in keys:
            keys.append(cleaned)
    return keys


def _build_info(source: str, categories: Mapping[str, float]) -> WeightsInfo:
    """把类别映射打包成 ``WeightsInfo``，并在合计不是 100% 时给出提示。"""
    rows = tuple(
        WeightCategory(name=name, weight=float(weight)) for name, weight in categories.items()
    )
    total = round(sum(category.weight for category in rows), 2)
    detail = ""
    if abs(total - 100.0) > 1e-6:
        detail = f"权重合计 {format_number(total)}%，与 100% 不一致（仍继续估算）"
    return WeightsInfo(
        source=source,
        status="parsed",
        categories=rows,
        total_weight=total,
        detail=detail,
    )


def weights_for_course(
    configured: Mapping[str, Mapping[str, float]],
    course: Course,
) -> WeightsInfo | None:
    """从配置权重里取出该课程的手动权重；没有配置或为空时返回 ``None``。

    查找键接受课程代码、本地目录名与完整标题（大小写不敏感）。配置校验已在
    :mod:`bb_sync.core.config` 完成，这里只做匹配与展示来源的组装。
    """
    normalized = {str(key).strip().upper(): values for key, values in configured.items()}
    for key in _course_keys(course):
        if key not in normalized:
            continue
        categories = {name: float(weight) for name, weight in normalized[key].items()}
        if not categories:
            return None
        return _build_info(f"config:{key}", categories)
    return None


def _item_score(item: GradeItem) -> float | None:
    """从一个评分项里取百分制得分；分数 / 满分缺失时不猜造。"""
    grade = str(item.grade or "").strip()
    if not grade:
        return None
    if grade.endswith("%"):
        number = _NUMBER_RE.search(grade)
        return float(number.group()) if number else None
    ratio = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*/\s*(-?\d+(?:\.\d+)?)\s*", grade)
    if ratio:
        numerator = float(ratio.group(1))
        denominator = float(ratio.group(2))
        return numerator / denominator * 100 if denominator else None
    points = _NUMBER_RE.search(str(item.points_possible or ""))
    grade_number = _NUMBER_RE.search(grade)
    if grade_number is None or points is None:
        return None
    denominator = abs(float(points.group()))
    return float(grade_number.group()) / denominator * 100 if denominator else None


def _category_score(items: Sequence[GradeItem]) -> float | None:
    """一个类别内已评分条目的平均得分率；没有可用分数时返回 ``None``。"""
    scores = [score for item in items if (score := _item_score(item)) is not None]
    if not scores:
        return None
    return sum(scores) / len(scores)


def _attribute_items(
    items: Sequence[GradeItem],
    categories: Sequence[WeightCategory],
) -> tuple[dict[int, WeightCategory], list[str]]:
    """把每个成绩项归因到类别。

    返回 ``(条目下标 → 类别, 未归因条目名称)``。同一类别名可能在配置里大小写
    不同，这里按 ``casefold`` 合并，避免重复计算。
    """
    by_name: dict[str, WeightCategory] = {}
    for category in categories:
        by_name.setdefault(_norm(category.name), category)

    assigned_items: dict[int, WeightCategory] = {}
    unmapped: list[str] = []
    for index, item in enumerate(items):
        text = _norm(f"{item.title} {item.category}")
        scored: list[tuple[float, WeightCategory]] = []
        for key, category in by_name.items():
            score = 0.0
            if _phrase_in(text, key):
                score = max(score, 100.0 + len(key))
            for tag in _canonical_tags(category.name):
                for alias in _CATEGORY_ALIASES[tag]:
                    if _phrase_in(text, _norm(alias)):
                        score = max(score, 10.0 + len(alias))
            if score > 0:
                scored.append((score, category))
        if not scored:
            unmapped.append(item.title)
            continue
        best = max(score for score, _ in scored)
        winners = [category for score, category in scored if score == best]
        if len(winners) == 1:
            assigned_items[index] = winners[0]
        else:
            # 同分即歧义：不硬塞，只列出条目让用户自己调整权重类别。
            unmapped.append(item.title)
    return assigned_items, unmapped


def _estimate(
    categories: Sequence[WeightCategory],
    items: Sequence[GradeItem],
    assigned_items: Mapping[int, WeightCategory],
    unmapped: Sequence[str],
) -> WeightEstimate:
    """按归因结果计算已获得权重与折算分；不把估算冒充官方 Total。"""
    by_name: dict[str, list[GradeItem]] = {_norm(c.name): [] for c in categories}
    for index, category in assigned_items.items():
        by_name.setdefault(_norm(category.name), []).append(items[index])

    graded_weight = 0.0
    earned_weight = 0.0
    unmatched_weight = 0.0
    ungraded_weight = 0.0
    for category in categories:
        members = by_name.get(_norm(category.name), [])
        if not members:
            unmatched_weight += category.weight
            continue
        score = _category_score(members)
        if score is None:
            ungraded_weight += category.weight
            continue
        graded_weight += category.weight
        earned_weight += category.weight * score / 100.0

    current_score = earned_weight / graded_weight * 100.0 if graded_weight > 0 else None
    return WeightEstimate(
        available=graded_weight > 0,
        graded_weight=round(graded_weight, 2),
        earned_weight=round(earned_weight, 2),
        current_score=round(current_score, 2) if current_score is not None else None,
        unmatched_weight=round(unmatched_weight, 2),
        ungraded_weight=round(ungraded_weight, 2),
        unmapped_items=tuple(unmapped),
    )


def apply_weights(course_grades: CourseGrades, info: WeightsInfo) -> CourseGrades:
    """把手动权重挂到成绩条目上，并补上课程级估算；无权重时原样返回。"""
    if not info.categories:
        return replace(course_grades, weights=info)

    assigned, unmapped = _attribute_items(course_grades.items, info.categories)
    items = [
        replace(
            item,
            weight_category=assigned[index].name if index in assigned else "",
            weight_percent=assigned[index].weight if index in assigned else None,
        )
        for index, item in enumerate(course_grades.items)
    ]
    estimate = _estimate(info.categories, course_grades.items, assigned, unmapped)
    return replace(
        course_grades,
        items=items,
        weights=replace(info, estimate=estimate),
    )


__all__ = [
    "apply_weights",
    "format_number",
    "weights_for_course",
]
