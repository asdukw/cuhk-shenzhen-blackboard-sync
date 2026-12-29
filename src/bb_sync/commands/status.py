"""``bb-sync status`` —— 只读查询作业提交状态与成绩。"""

from __future__ import annotations

from datetime import datetime

import typer

from bb_sync.blackboard.models import StatusStats
from bb_sync.context import Context
from bb_sync.core import service
from bb_sync.core.output import Console
from bb_sync.core.status import status_label

HELP = """只读查询 Blackboard 的作业提交状态、回执时间和文件名。

数据来自课程 My Grades 与作业的 Review Submission History；不会上传、提交或修改
任何内容。默认查询全部课程，可用 --course 只看指定课程。

示例：
  bb-sync status                         查询全部课程
  bb-sync status --course CSC5010        只看指定课程（可重复）
  bb-sync status --include-retired       临时包含配置里已退役的课程
  bb-sync status --all                   包含未提交 / Upcoming 项
  bb-sync --json status --course CSC5010 输出机器可读 JSON
  bb-sync status --headed                有头模式（首次登录 / 观察页面）
"""

app = typer.Typer(help=HELP.splitlines()[0], add_completion=False)


def _grade_text(grade: str, points: str) -> str:
    if not grade or grade == "-":
        return "-"
    if not points:
        return grade
    return f"{grade}{points}" if points.startswith("/") else f"{grade}/{points}"


_TIME_FORMATS = ("%m/%d/%y %I:%M %p", "%m/%d/%Y %I:%M %p", "%b %d, %Y %I:%M %p")


def _parse_time(text: str) -> datetime | None:
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _same_moment(left: str, right: str) -> bool:
    left_time = _parse_time(left)
    right_time = _parse_time(right)
    return left_time is not None and right_time is not None and left_time == right_time


def _print_human(console: Console, stats: StatusStats) -> None:
    """人读模式用分块输出；文件名较长时不会被表格截断。"""
    current_course = ""
    for item in stats.items:
        if item.course_label != current_course:
            if current_course:
                console.print_raw("")
            current_course = item.course_label
            console.print_raw(current_course)

        console.print_raw(f"  {item.title}")
        meta = []
        if item.due_text:
            meta.append(f"截止 {item.due_text}")
        meta.append(f"状态 {status_label(item.status)}")
        grade = _grade_text(item.grade, item.points_possible)
        if grade != "-":
            meta.append(f"成绩 {grade}")
        console.print_raw("    " + "  |  ".join(meta))

        if item.submitted_at:
            console.print_raw(f"    回执: {item.submitted_at}")
        if item.last_activity and not _same_moment(item.submitted_at, item.last_activity):
            console.print_raw(f"    最后活动: {item.last_activity}")
        if item.files:
            console.print_raw("    文件: " + "、".join(item.files))
        console.print_raw("")


@app.command("status")
def status(
    ctx: typer.Context,
    course: list[str] = typer.Option(
        None, "--course", help="只看指定课程代码（可多次），如 --course CSC5010"
    ),
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察页面）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
    all_items: bool = typer.Option(False, "--all", help="包含未提交 / Upcoming 项"),
    include_retired: bool = typer.Option(
        False, "--include-retired", help="临时包含已退役课程（不取消配置里的 retired 状态）"
    ),
) -> None:
    """查询作业提交状态。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    settings, config_path = app_ctx.load_settings()

    options = service.StatusOptions(
        root=settings.resolve_root(config_path),
        course_dirs=dict(settings.course_dirs),
        console=console,
        courses=course or None,
        retired=list(settings.retired),
        include_retired=include_retired,
        headed=headed,
        keep_open=keep_open,
    )
    stats = service.collect_status(options)

    visible = (
        stats.items
        if all_items
        else [item for item in stats.items if item.status in {"submitted", "graded", "grading"}]
    )
    result = StatusStats(courses=stats.courses, items=visible, failed=stats.failed)

    if not result.items:
        console.log("[status] 没有可显示的作业或评分项")

    console.emit(result.as_dict())
    if not console.json_mode:
        _print_human(console, result)


__all__ = ["HELP", "app", "status"]
