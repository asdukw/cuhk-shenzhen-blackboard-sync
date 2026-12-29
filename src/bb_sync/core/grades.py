"""课程成绩的 Markdown 渲染与原子写入（零 Playwright 依赖）。

``bb-sync grades --write`` 只更新每门课目录下的 ``grades.md``，不碰课件、公告或
``due.md``。写入沿用项目的原子替换约定：先写同目录临时文件并 ``fsync``，再用
``os.replace`` 覆盖目标，避免中断时留下半截文件。
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

from bb_sync.blackboard.grades_parsing import score_text, status_label
from bb_sync.blackboard.models import CourseGrades, GradeItem

#: 表格单元格里必须转义的 Markdown 结构字符。
_CELL_ESCAPE_RE = re.compile(r"([\\`*_\[\]|])")


def _cell(text: object, placeholder: str = "-") -> str:
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return placeholder
    return _CELL_ESCAPE_RE.sub(r"\\\1", cleaned)


def _published_label(item: GradeItem) -> str:
    return "已公布" if item.published else "未公布"


def build_grades_markdown(
    course_grades: CourseGrades,
    *,
    generated_at: datetime | None = None,
) -> str:
    """生成 ``grades.md`` 全文；``generated_at`` 可注入以便离线测试。"""
    stamp = (generated_at or datetime.now()).strftime("%Y-%m-%d %H:%M")
    label = course_grades.course_label
    lines = [
        f"# {label} 成绩",
        f"<!-- bb-sync:course-id {course_grades.course_id} -->",
        "",
        f"> 更新时间：{stamp}（本地时间）",
        "> 数据来自 Blackboard My Grades，只读抓取；页面未提供的字段以 `-` 或「未公布」占位。",
    ]
    if course_grades.course_title and course_grades.course_title != label:
        lines.append(f"> 课程：{course_grades.course_title}")
    lines.append("")

    lines.extend(["## 总评", ""])
    summaries = [
        summary
        for summary in (course_grades.total, course_grades.weighted_total)
        if summary is not None
    ]
    if summaries:
        for summary in summaries:
            score = score_text(summary.grade, summary.points_possible, published=True)
            weight = f"（权重 {summary.weight}）" if summary.weight else ""
            lines.append(f"- **{summary.title}**：{score}{weight}")
    else:
        lines.append("- 页面未提供 Total / Weighted Total")
    lines.append("")

    lines.extend(["## 评分项", ""])
    if course_grades.items:
        lines.append("| 名称 | 得分 | 满分 | 权重 | 类别 | 截止 | 状态 | 公布 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for item in course_grades.items:
            lines.append(
                "| "
                + " | ".join(
                    [
                        _cell(item.title),
                        _cell(
                            score_text(item.grade, "", published=item.published),
                            placeholder="未公布",
                        ),
                        _cell(item.points_possible),
                        _cell(item.weight, "—"),
                        _cell(item.category, "—"),
                        _cell(item.due_text, "—"),
                        _cell(status_label(item.status), "—"),
                        _published_label(item),
                    ]
                )
                + " |"
            )
    else:
        lines.append("- 页面没有可显示的评分项")
    lines.append("")

    feedback_items = [item for item in course_grades.items if item.feedback]
    if feedback_items:
        lines.extend(["## 教师反馈", ""])
        for item in feedback_items:
            lines.append(f"### {_cell(item.title)}")
            lines.append("")
            lines.append("> " + item.feedback.replace("\n", "\n> "))
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_grades_markdown(
    path: Path,
    course_grades: CourseGrades,
    *,
    generated_at: datetime | None = None,
) -> bool:
    """原子写入课程成绩；返回是否真的落盘。"""
    content = build_grades_markdown(course_grades, generated_at=generated_at)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return True


__all__ = ["build_grades_markdown", "write_grades_markdown"]
