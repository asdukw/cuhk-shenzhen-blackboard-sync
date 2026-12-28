"""``bb-sync due`` —— 整理全部课程的待办到 ``due.md``。"""

from __future__ import annotations

import typer

from bb_sync import paths
from bb_sync.context import Context
from bb_sync.core import service
from bb_sync.core.config import ensure_config_file
from bb_sync.core.errors import ConfigError

SUBCOMMAND = "due"
HELP = """扫描课程主页 To Do、公告和 Content 正文，按优先级生成 due.md。

公告里带日期的课堂测验与考试（quiz / exam）也会整理成待办，并在 due.md 中分别标记为
【测验】【考试】。识别课程内容中的作业和 VeriGuide 入口，保留交付区间与待核对原因。
核对 My Grades 和评分列，必要时回读原生作业详情的截止栏，标注日期冲突。不下载附件、不开始作业尝试、不提交。

示例：
  bb-sync due                         扫描全部课程并写入 <root>/due.md
  bb-sync due --course CSC5010        只扫描指定课程，范围缩小时保留原待办清单
  bb-sync due --root ~/University     临时指定输出目录
  bb-sync due --headed                有头模式（首次登录 / 观察登录过程）
  bb-sync due --headed --keep-open    跑完保留浏览器窗口，便于手动完成验证
  bb-sync --json due                  输出机器可读 JSON
"""

app = typer.Typer(help=HELP.splitlines()[0], add_completion=False)


@app.command("due")
def due(
    ctx: typer.Context,
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察登录过程）"),
    course: list[str] = typer.Option(
        None, "--course", help="只扫描指定课程代码（可多次，如 CSC5010），范围缩小时保留原待办清单"
    ),
    root: str = typer.Option(None, "--root", help="本次 due.md 的输出目录（临时覆盖配置）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """生成课程待办清单。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console

    overrides = {"root": root, "include": course or None}
    settings, config_path = app_ctx.load_settings(cli_overrides=overrides)

    if not config_path.exists():
        if app_ctx.config_file:
            raise ConfigError(
                f"未找到配置文件：{config_path}", "检查 --config 路径，或省略该参数用默认配置"
            )
        ensure_config_file(paths.BB_SYNC_HOME / "config.yaml")
        settings, config_path = app_ctx.load_settings(cli_overrides=overrides)
        console.log(f"[info] 已生成默认配置 {config_path}（可按需修改）")

    options = service.DueOptions(
        settings=settings,
        root=service.plan_root(settings, config_path, root),
        console=console,
        headed=headed,
        courses=course or None,
        keep_open=keep_open,
    )
    stats = service.run_due(options)
    console.emit(stats.as_dict())


__all__ = ["HELP", "SUBCOMMAND", "app", "due"]
