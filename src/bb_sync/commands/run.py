"""``bb-sync run`` —— 执行一次课程同步。

本模块导出的是**扁平命令**（``bb-sync run [OPTIONS]``）。
"""

from __future__ import annotations

import typer

from bb_sync.context import Context
from bb_sync.core import service
from bb_sync.core.config import load_or_init_settings

HELP = """执行一次课程同步并更新 due.md（下载目录取配置里的 root，可用 --root 临时覆盖）。

示例：
  bb-sync run                        增量同步全部课程并更新待办清单
  bb-sync run --course CSC5010       只同步指定课程，范围缩小时保留原待办清单
  bb-sync run --include-retired      临时包含配置里已退役的课程（不取消退役状态）
  bb-sync run --dry-run              预览下载和待办，不写文件
  bb-sync run --headed               有头模式（首次登录 / 观察登录过程）
  bb-sync run --headed --keep-open   跑完保留浏览器窗口，便于手动完成验证
  bb-sync --json run                 输出机器可读 JSON，便于脚本消费
"""

#: 单命令 Typer app：借 Typer 从函数签名推导参数，随后由 cli 层取出那条命令平铺
app = typer.Typer(help=HELP.splitlines()[0], add_completion=False)


@app.command("run")
def run(
    ctx: typer.Context,
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察登录过程）"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只列出文件，不下载"),
    course: list[str] = typer.Option(
        None, "--course", help="只同步指定课程代码（可多次，如 CSC5010），范围缩小时保留原待办清单"
    ),
    root: str = typer.Option(None, "--root", help="本次同步的下载目录（临时覆盖配置里的 root）"),
    include_retired: bool = typer.Option(
        False, "--include-retired", help="临时包含已退役课程（不取消配置里的 retired 状态）"
    ),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """执行一次课程同步并更新待办清单。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console

    overrides = {"root": root, "include": course or None}
    settings, config_path, created = load_or_init_settings(
        app_ctx.config_file, cli_overrides=overrides
    )
    if created:
        console.log(f"[info] 已生成默认配置 {config_path}（可按需修改）")

    options = service.SyncOptions(
        settings=settings,
        config_path=config_path,
        root=service.plan_root(settings, config_path, root),
        console=console,
        headed=headed,
        dry_run=dry_run,
        courses=course or None,
        include_retired=include_retired,
        keep_open=keep_open,
    )
    stats = service.run_sync(options)

    # 结果走 stdout：--json 时输出统计对象；人读模式下汇总已在 stderr 打印
    console.emit(stats.as_dict())


__all__ = ["HELP", "app", "run"]
