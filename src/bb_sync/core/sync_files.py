"""规划并检查根目录、分配课程目录，按分类和 URL 去重，复查只下载新条目。"""

from __future__ import annotations

import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path, PurePosixPath

from bb_sync.blackboard import downloader, scraper
from bb_sync.blackboard.models import Course, FileItem, SavedFile, SyncStats
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.config import Settings
from bb_sync.core.errors import ConfigError
from bb_sync.core.output import (
    STYLE_HEADING,
    STYLE_MUTED,
    STYLE_SUCCESS,
    STYLE_TEXT,
    STYLE_WARN,
    Console,
)


def plan_root(settings: Settings, config_path: Path, cli_root: str | None) -> Path:
    """计算下载根目录：CLI ``--root`` > 配置 ``root``。

    相对路径基准：CLI 传的相对路径以 CWD 为基准，配置里的相对路径以配置文件目录为基准。
    """
    if cli_root:
        raw = Path(cli_root).expanduser()
        return raw if raw.is_absolute() else (Path.cwd() / raw).resolve()
    return settings.resolve_root(config_path)


def _macos_volume_root(root: Path) -> Path | None:
    """返回根目录所属的 macOS ``/Volumes/<名称>``，不在该位置则返回 None。"""
    if sys.platform != "darwin":
        return None
    posix = PurePosixPath(str(root).replace("\\", "/"))
    if len(posix.parts) < 3 or posix.parts[:2] != ("/", "Volumes"):
        return None
    return Path(posix.parts[0]) / posix.parts[1] / posix.parts[2]


def drive_available(root: Path) -> bool:
    """检查盘符或 macOS 外接卷的根位置当前是否存在。"""
    location = Path(root.anchor) if root.drive else _macos_volume_root(root)
    if location is None:
        return True
    try:
        return location.exists()
    except OSError:
        return False


def _drive_label(root: Path) -> str:
    """磁盘不可用时，用于错误信息的盘符或挂载点。"""
    if root.drive:
        return root.drive
    volume = _macos_volume_root(root)
    return str(volume) if volume is not None else str(root)


def ensure_root_directory(root: Path) -> bool:
    """确保下载根目录可用，返回调用前该目录是否尚不存在。"""
    first_run = not root.exists()
    if not drive_available(root):
        raise ConfigError(
            f"下载根目录所在磁盘不可用：{_drive_label(root)}（当前配置：{root}）",
            "请确认该磁盘已连接/挂载，或用 --root <可用目录> 临时指定；"
            "也可运行 bb-sync config set root <可用目录> 永久修改",
        )
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigError(
            f"无法创建下载根目录：{root}",
            f"{exc}；请检查路径权限，或运行 bb-sync config set root <可用目录> 修改配置",
        ) from exc
    return first_run


def folder_name(course: Course, explicit_dirs: dict[str, str]) -> str:
    """课程本地文件夹名：显式映射优先，否则自动生成。"""
    if course.code and course.code in explicit_dirs:
        return explicit_dirs[course.code]
    return scraper.make_slug(course)


def plan_course_dirs(courses: list[Course], root: Path, explicit: dict[str, str]) -> None:
    """在写任何课程文件前统一分配目录。列表与同步使用相同的冲突判定。"""

    def key(folder: str) -> str:
        # 默认的 macOS/Windows 文件系统通常不区分大小写，另需识别符号链接和 .. 别名。
        path = (root / folder / "announcements.md").resolve()
        return unicodedata.normalize("NFC", str(path)).casefold()

    def other_title(folder: str, title: str) -> str:
        # 上次同步可能只有旧学期。只识别工具自己写出的公告标题，不把手写标题当归属。
        path = root / folder / "announcements.md"
        if not path.is_file():
            return ""
        try:
            with path.open(encoding="utf-8") as stream:
                heading = stream.readline(2048).strip()
        except (OSError, UnicodeError) as exc:
            raise ConfigError(f"无法核对旧公告归属，未写入 {path}") from exc
        match = re.fullmatch(r"# (.+) — 公告", heading)
        return match[1] if match and match[1] != title else ""

    for course in courses:
        course.slug = folder_name(course, explicit)
    counts = Counter(key(c.slug) for c in courses)
    used: dict[str, Course] = {}
    for course in courses:
        base = course.slug
        owner = other_title(base, course.title)
        if course.code not in explicit and re.fullmatch(r"_\d+_1", course.bb_id):
            distinct = f"{base}_bb{course.bb_id}"
            if counts[key(base)] > 1 or owner or (root / distinct).is_dir():
                course.slug = distinct
                owner = other_title(distinct, course.title)
        target = key(course.slug)
        if other := used.get(target):
            owner = other.title
        if owner:
            raise ConfigError(
                f"课程目录冲突：{owner} 与 {course.title} 指向同一位置 {root / course.slug}",
                "请调整 course_dirs 或移除重名映射，使用按课程 ID 区分的自动目录",
            )
        used[target] = course


def download_files(
    course: Course,
    course_dir: Path,
    files: list[FileItem],
    stats: SyncStats,
    downloads: downloader.DownloadSession,
    *,
    console: Console,
    dry_run: bool,
    previous: list[FileItem] | None = None,
) -> None:
    """首轮同步全部候选；复查时跳过首轮已发现的 URL，包括下载失败的文件。"""
    if previous is not None:
        seen = {item.url for item in previous}
        files = [item for item in files if item.url not in seen]
        if not files:
            return

    # 去重（同一文件可能出现在多个位置）。按分类优先级排序后处理，
    # 让同一文件名同时出现在具体内容区（assignments/tutorials）与兜底 lectures 时，
    # 落盘位置不随左侧菜单顺序变化。
    priority = {"assignments": 0, "tutorials": 1, "lectures": 2}
    uniq: dict[str, FileItem] = {}
    for item in sorted(files, key=lambda entry: priority.get(entry.category, 3)):
        uniq.setdefault(item.url, item)
    console.line(
        ("    发现 ", STYLE_MUTED),
        (str(len(uniq)), STYLE_HEADING),
        (" 个文件", STYLE_MUTED),
    )

    index = downloader.build_index(course_dir)
    label = course.code or course.title
    for item in uniq.values():
        try:
            status, name = downloads.download_item(item, course_dir, dry_run, index)
        except downloader.DOWNLOAD_ERRORS as exc:  # 单个文件失败不中断整门课
            if is_target_closed(exc):
                raise
            stats.bump("failed")
            console.warn(f"    [{item.category}] 下载失败: {exc}")
            continue
        stats.bump(status)
        if status == "downloaded":
            _record_saved(stats, label, course_dir, item, name)
        display_category = item.category
        if status == "exists":
            # 已有文件可能按自己的分类目录归档（如同名副本已在 assignments/）；
            # 日志按实际所在目录显示，避免出现 ``[lectures] assignments/...``。
            first = name.split("/", 1)[0]
            if first in priority:
                display_category = first
        _log_item(console, status, display_category, name)


def _record_saved(
    stats: SyncStats, course_label: str, course_dir: Path, item: FileItem, name: str
) -> None:
    """把本次新落盘的文件记入明细，供末尾汇总与 ``--json`` 使用。

    落盘位置直接复用 :func:`bb_sync.blackboard.downloader.category_dir`，
    与真实写入保持同一套目录规则（作业会落到 ``assignments/hwN/``；编号以实际
    下载文件名 ``name`` 为准，避免页面显示名不含 hwN 时明细与落盘不一致）。
    """
    target = downloader.category_dir(course_dir, item, name=name) / name
    stats.files.append(
        SavedFile(
            course=course_label,
            category=item.category,
            name=downloader.relative_path(target, course_dir),
            path=str(target),
        )
    )


def _log_item(console: Console, status: str, category: str, name: str) -> None:
    """按状态打印单条下载结果（全部走 stderr）。

    状态用符号 + 颜色双重表达（``↓`` 绿 = 新下载、``=`` 淡 = 已存在、
    ``?`` 黄 = dry-run），丢掉颜色后依然一眼分得清。
    """
    badge = (f"[{category}] ", STYLE_MUTED)
    if status == "downloaded":
        console.line(("    ↓ ", STYLE_SUCCESS), badge, (name, STYLE_TEXT))
    elif status == "would-download":
        console.line(("    ? ", STYLE_WARN), badge, (f"{name} (dry-run)", STYLE_TEXT))
    elif status == "exists":
        console.line(("    = ", STYLE_MUTED), badge, (f"{name} (已存在，跳过)", STYLE_MUTED))
    elif status == "empty":
        console.warn(f"    [{category}] {name} 内容为空，跳过")
