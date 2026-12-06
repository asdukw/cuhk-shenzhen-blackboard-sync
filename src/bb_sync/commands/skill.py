"""``bb-sync skill`` —— 安装 / 更新随包分发的 agent skill。"""

from __future__ import annotations

from pathlib import Path

import typer

from bb_sync.context import Context
from bb_sync.core import skill

app = typer.Typer(
    help="管理随包分发的 agent skill",
    no_args_is_help=True,
    add_completion=False,
)

_STATE_LABELS = {
    "missing": "未安装",
    "unmanaged": "非 bb-sync 管理",
    "modified": "已修改",
    "outdated": "有更新",
    "up_to_date": "已是最新",
}


def _skills_dir(directory: str | None) -> Path | None:
    return Path(directory).expanduser() if directory else None


@app.command("install")
def install(
    ctx: typer.Context,
    directory: str = typer.Option(None, "--dir", help="技能根目录，默认 ~/.agents/skills"),
    force: bool = typer.Option(False, "--force", help="覆盖手改过或非 bb-sync 管理的目录"),
) -> None:
    """安装技能到 ~/.agents/skills/bb-sync（已存在时更新）。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    before = skill.inspect_skill(_skills_dir(directory))
    status = skill.install_skill(_skills_dir(directory), force=force)
    action = "updated" if before.installed else "installed"
    payload = {**status.as_dict(), "action": action}
    console.emit(payload)
    if not console.json_mode:
        console.success(f"技能已{'更新' if action == 'updated' else '安装'}: {status.path}")
        console.log(
            f"版本 {status.installed_version or status.bundled_version}；文件 {status.files} 个"
        )


@app.command("update")
def update(
    ctx: typer.Context,
    directory: str = typer.Option(None, "--dir", help="技能根目录，默认 ~/.agents/skills"),
    force: bool = typer.Option(False, "--force", help="覆盖手改过的技能"),
) -> None:
    """更新已安装的技能；未安装时提示先运行 install。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    status = skill.update_skill(_skills_dir(directory), force=force)
    payload = {**status.as_dict(), "action": "updated"}
    console.emit(payload)
    if not console.json_mode:
        console.success(f"技能已更新: {status.path}")
        console.log(
            f"版本 {status.installed_version or status.bundled_version}；文件 {status.files} 个"
        )


@app.command("status")
def status(
    ctx: typer.Context,
    directory: str = typer.Option(None, "--dir", help="技能根目录，默认 ~/.agents/skills"),
) -> None:
    """查看已安装技能与包内版本的差异。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    current = skill.inspect_skill(_skills_dir(directory))
    payload = current.as_dict()
    if console.json_mode:
        console.emit(payload)
        return

    rows = [
        ["路径", str(current.path)],
        ["状态", _STATE_LABELS.get(current.state, current.state)],
        ["已安装版本", current.installed_version or "-"],
        ["包内版本", current.bundled_version],
        ["文件数", str(current.files)],
    ]
    console.table(["项目", "值"], rows, json_data=payload)
    if current.state == "missing":
        console.hint("运行 bb-sync skill install 安装技能")
    elif current.state == "outdated":
        console.hint("运行 bb-sync skill update 更新技能")
    elif current.state == "modified":
        console.hint("技能目录被手动修改；确认后可用 bb-sync skill update --force 覆盖")
    elif current.state == "unmanaged":
        console.hint("目标目录不是 bb-sync 管理的技能；确认后可用 --force 覆盖")


__all__ = ["app", "install", "status", "update"]
