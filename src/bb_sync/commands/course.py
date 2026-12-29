"""``bb-sync course`` —— 课程相关操作（列课、退役与恢复）。

``retire`` / ``unretire`` 仅做本地配置行级编辑，不导入浏览器或 Playwright；
``list`` 在调用时延迟导入 :mod:`bb_sync.core.service`，保持冷启动轻量。
"""

from __future__ import annotations

from pathlib import Path

import typer

from bb_sync.context import Context
from bb_sync.core import activity, config_store
from bb_sync.core.config import config_target, ensure_config_file, read_raw
from bb_sync.core.errors import ConfigError, UsageError

HELP = """课程操作（列课、退役与恢复）。

已退役课程保存在配置文件的 retired 列表中，默认在 run / due / status / grades 时跳过
（不会删除本地已下载文件），可随时用 --include-retired 临时包含或 unretire 恢复。

示例：
  bb-sync course list                   列出全部课程（含 [retired] 标记）
  bb-sync course list --course CSC5010  只看指定课程（可重复）
  bb-sync course list --headed          有头模式（首次登录 / 观察页面）
  bb-sync --json course list            输出机器可读 JSON
  bb-sync course retire _12345_1        仅退役该 Blackboard ID 对应的课程
  bb-sync course retire CSC1001         退役所有同代码课程，含各学期
  bb-sync course retire CSC1001 MAT1001 批量退役多门课程
  bb-sync course unretire CSC1001       将课程移出退役列表
"""

app = typer.Typer(help=HELP.splitlines()[0], no_args_is_help=True, add_completion=False)


def _clean_course_args(courses: list[str] | None, *, action: str) -> list[str]:
    """清理并去重命令行传入的课程标识；为空时抛 :class:`UsageError`。"""
    if not courses:
        raise UsageError(
            f"请至少指定一个要{action}的课程",
            f"例如：bb-sync course {'retire' if action == '退役' else 'unretire'} CSC1001",
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in courses:
        item = activity.normalize_course_identifier(raw)
        if not item:
            continue
        key = activity.course_match_key(item)
        if key not in seen:
            seen.add(key)
            cleaned.append(item)
    if not cleaned:
        raise UsageError(
            f"请至少指定一个有效的课程标识用于{action}",
            f"例如：bb-sync course {'retire' if action == '退役' else 'unretire'} CSC1001",
        )
    return cleaned


def _read_file_retired(path: Path) -> list[str]:
    """仅从目标配置文件读取 ``retired`` 列表（不受环境变量临时覆盖干扰）。"""
    raw = read_raw(path)
    value = raw.get("retired")
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, list):
        out: list[str] = []
        for entry in value:
            if not isinstance(entry, str):
                raise ConfigError(
                    f"配置文件中的 retired 包含非字符串项：{entry!r}",
                    f"请检查 {path} 中的 retired 配置格式",
                )
            text = entry.strip()
            if text:
                out.append(text)
        return out
    raise ConfigError(
        f"配置文件中的 retired 必须是列表：{path}",
        "请将其改为 YAML 列表，例如 retired: [CSC1001]",
    )


def _resolve_config_path(app_ctx: Context, *, create_if_missing: bool) -> Path:
    """定位目标配置文件；显式 ``--config`` 缺失时直接报 :class:`ConfigError`。"""
    target = config_target(app_ctx.config_file)
    if not target.exists():
        if app_ctx.config_file:
            raise ConfigError(
                f"未找到配置文件：{target}",
                "检查 --config 路径，或省略该参数用默认配置",
            )
        if create_if_missing:
            ensure_config_file(target)
    return target


@app.command("list")
def list_cmd(
    ctx: typer.Context,
    course: list[str] = typer.Option(None, "--course", help="只看指定课程代码（可多次）"),
    headed: bool = typer.Option(False, "--headed", help="有头模式（首次登录 / 观察页面）"),
    keep_open: bool = typer.Option(
        False, "--keep-open", help="跑完保留后台浏览器（连续运行 / 调试用）"
    ),
) -> None:
    """列出账号下可同步的课程（不下载任何文件，已退役课程标注 [retired]）。"""
    from bb_sync.core import service

    app_ctx: Context = ctx.obj
    console = app_ctx.console
    settings, config_path = app_ctx.load_settings()
    options = service.CourseListOptions(
        root=settings.resolve_root(config_path),
        console=console,
        courses=course or None,
        course_dirs=dict(settings.course_dirs),
        retired=list(settings.retired),
        headed=headed,
        keep_open=keep_open,
    )
    courses = service.list_courses(options)
    retired_list = settings.retired
    records = [
        {**c.as_dict(), "retired": activity.is_course_retired(c, retired_list)} for c in courses
    ]
    console.table(
        ["课程代码", "课程 ID", "标题", "本地文件夹", "状态"],
        [
            [
                c.code or "-",
                c.bb_id,
                c.title,
                c.slug,
                "[retired]" if activity.is_course_retired(c, retired_list) else "",
            ]
            for c in courses
        ],
        json_data=records,
    )


@app.command("retire")
def retire_cmd(
    ctx: typer.Context,
    courses: list[str] = typer.Argument(
        None,
        metavar="COURSE...",
        help="要退役的课程 ID、目录、标题或代码。按代码操作会影响所有同码学期",
    ),
) -> None:
    """将一个或多个课程加入当前生效配置文件的 retired 列表（幂等去重）。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    targets = _clean_course_args(courses, action="退役")
    config_path = _resolve_config_path(app_ctx, create_if_missing=True)

    existing = _read_file_retired(config_path)
    existing_keys = {activity.course_match_key(item): item for item in existing}

    updated = list(existing)
    added: list[str] = []
    already_retired: list[str] = []
    for item in targets:
        key = activity.course_match_key(item)
        if key in existing_keys:
            already_retired.append(existing_keys[key])
        else:
            existing_keys[key] = item
            updated.append(item)
            added.append(item)

    if added:
        config_store.apply_to_file(config_path, "retired", config_store.format_yaml_list(updated))
        console.success(f"已退役课程：{', '.join(added)}（已写入 {config_path}）")
        if any(activity.is_course_code(item) for item in added):
            console.hint(
                "按代码退役会跳过所有同码课程。只退役一个学期请使用 course list 中的课程 ID。"
            )
    if already_retired:
        console.log(f"[course] 以下课程已在退役列表中，跳过：{', '.join(already_retired)}")

    console.emit(
        {
            "action": "retire",
            "path": str(config_path),
            "added": added,
            "already_retired": already_retired,
            "retired": updated,
        }
    )


@app.command("unretire")
def unretire_cmd(
    ctx: typer.Context,
    courses: list[str] = typer.Argument(
        None,
        metavar="COURSE...",
        help="要恢复的一个或多个课程代码或标题，如 CSC1001",
    ),
) -> None:
    """将一个或多个课程从当前生效配置文件的 retired 列表移除（幂等）。"""
    app_ctx: Context = ctx.obj
    console = app_ctx.console
    targets = _clean_course_args(courses, action="恢复")
    config_path = _resolve_config_path(app_ctx, create_if_missing=False)

    existing = _read_file_retired(config_path) if config_path.exists() else []
    existing_keys = {activity.course_match_key(item): item for item in existing}

    removed: list[str] = []
    removed_keys: set[str] = set()
    not_found: list[str] = []
    for item in targets:
        key = activity.course_match_key(item)
        if key in existing_keys:
            removed.append(existing_keys[key])
            removed_keys.add(key)
        else:
            not_found.append(item)

    updated = [item for item in existing if activity.course_match_key(item) not in removed_keys]
    if removed:
        config_store.apply_to_file(config_path, "retired", config_store.format_yaml_list(updated))
        console.success(f"已恢复课程：{', '.join(removed)}（已写入 {config_path}）")
    if not_found:
        console.log(f"[course] 以下课程不在退役列表中：{', '.join(not_found)}")

    console.emit(
        {
            "action": "unretire",
            "path": str(config_path),
            "removed": removed,
            "not_found": not_found,
            "retired": updated,
        }
    )


__all__ = ["HELP", "app", "list_cmd", "retire_cmd", "unretire_cmd"]
