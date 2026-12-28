"""``bb-sync course`` —— 课程相关操作（当前提供 list）。"""

from __future__ import annotations

import typer

from bb_sync.context import Context
from bb_sync.core import service

HELP = """课程操作（列出可同步的课程）。

示例：
  bb-sync course list                   列出全部可同步课程
  bb-sync course list --course CSC5010  只看指定课程（可重复）
  bb-sync course list --headed          有头模式（首次登录 / 观察页面）
  bb-sync --json course list            输出机器可读 JSON
"""

app = typer.Typer(help=HELP.splitlines()[0], no_args_is_help=True, add_completion=False)


@app.command("list")
def list_cmd(
    ctx: typer.Context,
    course: list[str] = typer.Option(None, "--course", help="只看指定课程代码（可多次）"),
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察页面）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """列出账号下可同步的课程（不下载任何文件）。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    settings, _config_path = app_ctx.load_settings()
    options = service.CourseListOptions(
        console=console,
        courses=course or None,
        course_dirs=dict(settings.course_dirs),
        headed=headed,
        keep_open=keep_open,
    )
    courses = service.list_courses(options)
    records = [c.as_dict() for c in courses]
    console.table(
        ["课程代码", "标题", "本地文件夹"],
        [[c.code or "-", c.title, c.slug] for c in courses],
        json_data=records,
    )


__all__ = ["HELP", "app", "list_cmd"]
