"""``bb-sync submit`` —— 代提交作业（复用已有登录态）。

本模块导出的是**扁平命令**（``bb-sync submit [OPTIONS]``）。

提交不可逆：默认只打印计划，必须显式加 ``--yes`` 才会点站点上的提交按钮。
"""

from __future__ import annotations

import typer

from bb_sync.blackboard import submitter
from bb_sync.context import Context
from bb_sync.core import service
from bb_sync.core.errors import UsageError
from bb_sync.core.output import STYLE_ACCENT, STYLE_MUTED, STYLE_TEXT

SUBCOMMAND = "submit"
HELP = """把本地文件提交到 Blackboard 作业页（复用 bb-sync 的浏览器登录态）。

默认只打印提交计划，加 --yes 才真正提交；提交后以站点回执为准。

示例：
  bb-sync submit --url "<作业页地址>" --file submission.zip
  bb-sync submit --url "<作业页地址>" --file submission.zip --yes
  bb-sync submit --course _18482_1 --content _691169_1 --file report.pdf --file code.zip --yes
  bb-sync submit --url "<作业页地址>" --file submission.zip --resubmit --yes
  bb-sync submit --url "<作业页地址>" --file submission.zip --yes --headed
"""

app = typer.Typer(help=HELP.splitlines()[0], add_completion=False)


def _resolve_target(
    url: str | None, course: str | None, content: str | None
) -> submitter.AssignmentTarget:
    """确定提交目标：整条 URL，或分开给的 course / content。"""
    if url:
        if course or content:
            raise UsageError(
                "--url 不能和 --course / --content 同时使用",
                "整条粘贴作业页地址用 --url；只知道内部 ID 时用 --course + --content",
            )
        return submitter.parse_assignment_url(url)
    if not course or not content:
        raise UsageError(
            "缺少提交目标",
            '给 --url "<作业页地址>"，或同时给 --course _18482_1 --content _691169_1',
        )
    return submitter.build_target(course, content)


def _human_size(num_bytes: int) -> str:
    """把字节数转成便于阅读的大小。"""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


@app.command("submit")
def submit(
    ctx: typer.Context,
    file: list[str] = typer.Option(..., "--file", help="要提交的文件（可多次）"),
    url: str = typer.Option(None, "--url", help="作业提交页 URL（与 --course/--content 二选一）"),
    course: str = typer.Option(None, "--course", help="课程 ID，如 _18482_1"),
    content: str = typer.Option(None, "--content", help="作业内容 ID，如 _691169_1"),
    comment: str = typer.Option("", "--comment", help="提交备注（可选）"),
    resubmit: bool = typer.Option(
        False,
        "--resubmit",
        help="已有提交时点击 Start New 追加一次提交；仍需 --yes 才会真正提交",
    ),
    yes: bool = typer.Option(False, "--yes", help="确认提交；不加只打印计划"),
    headed: bool = typer.Option(False, "--headed", help="有头模式（观察提交过程 / 处理 MFA）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """代提交作业：上传文件并点击站点提交按钮。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console

    target = _resolve_target(url, course, content)
    files = submitter.resolve_files(file)

    console.rule("提交计划")
    console.line(("[提交目标] ", STYLE_ACCENT), (target.upload_url, STYLE_MUTED))
    mode = "追加提交（已有提交时点击 Start New）" if resubmit else "普通提交（已有提交会停止）"
    console.line(("[提交方式] ", STYLE_ACCENT), (mode, STYLE_TEXT))
    for path in files:
        console.line(
            ("[文件] ", STYLE_ACCENT),
            (f"{path.name}  {_human_size(path.stat().st_size)}", STYLE_TEXT),
        )

    if not yes:
        console.hint("这是预览：确认无误后加 --yes 才会真正提交（提交后不可撤回）")
        console.emit(
            {
                **target.as_dict(),
                "files": [str(p) for p in files],
                "resubmit": resubmit,
                "submitted": False,
            }
        )
        return

    options = service.SubmitOptions(
        target=target,
        files=files,
        console=console,
        comment=comment,
        resubmit=resubmit,
        headed=headed,
        keep_open=keep_open,
    )
    result = service.submit_assignment(options)
    console.emit(result.as_dict())


__all__ = ["HELP", "SUBCOMMAND", "app", "submit"]
