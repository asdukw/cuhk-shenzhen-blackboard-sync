"""同步服务：编排「登录 → 列课 → 抓内容 → 下载」的完整流程。

这一层是 CLI 与站点抓取之间的胶水，负责：
- 把 :class:`~bb_sync.core.config.Settings` 转成具体执行参数
- 驱动浏览器实例的生命周期（复用/启动分离的 Chrome/Edge、接入 CDP）
- 逐课程推进并把结果汇总成 :class:`SyncStats`

本层不直接 ``print``：全部通过注入的 :class:`~bb_sync.core.output.Console`。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path, PurePosixPath

from bb_sync.blackboard import downloader, scraper, submitter
from bb_sync.blackboard import grades as grades_scraper
from bb_sync.blackboard import status as status_scraper
from bb_sync.blackboard.login import ensure_login
from bb_sync.blackboard.models import (
    Course,
    DueItem,
    DueStats,
    FileItem,
    GradesStats,
    SavedFile,
    StaleCourse,
    StatusStats,
    SyncStats,
)
from bb_sync.browser import launcher
from bb_sync.browser.errors import is_target_closed
from bb_sync.core import activity, due
from bb_sync.core import grades as grades_writer
from bb_sync.core import weights as weights_writer
from bb_sync.core.config import Settings
from bb_sync.core.errors import AuthError, ConfigError, NetworkError, NotFoundError
from bb_sync.core.output import (
    STYLE_ACCENT,
    STYLE_BADGE,
    STYLE_ERROR,
    STYLE_HEADING,
    STYLE_MUTED,
    STYLE_SUCCESS,
    STYLE_TEXT,
    STYLE_WARN,
    Console,
)


@dataclass
class SyncOptions:
    """一次同步的运行时选项（已完成配置分层合并）。"""

    settings: Settings
    config_path: Path
    root: Path
    console: Console
    headed: bool = False
    dry_run: bool = False
    courses: list[str] | None = None
    #: 临时包含已退役课程（不取消配置文件中的 retired 状态）
    include_retired: bool = False
    #: 跑完保留后台浏览器（默认跑完就关）
    keep_open: bool = False


@dataclass
class DueOptions:
    """``bb-sync due`` 的运行时选项。"""

    settings: Settings
    root: Path
    console: Console
    headed: bool = False
    courses: list[str] | None = None
    #: 临时包含已退役课程（不取消配置文件中的 retired 状态）
    include_retired: bool = False
    #: 跑完保留后台浏览器（默认跑完就关）
    keep_open: bool = False


@dataclass
class DueScan:
    """一次全课程待办扫描的结果与失败统计。"""

    items: list[DueItem] = field(default_factory=list)
    todo_failed: int = 0  # Due / To Do 模块抓取失败的课程数
    announcement_failed: int = 0  # 公告抓取失败的课程数
    both_failed: int = 0  # 两个来源都失败的课程数（该课程结果完全缺失）
    incomplete_course_ids: set[str] = field(default_factory=set)  # 至少一个来源失败的课程 ID

    @property
    def incomplete(self) -> int:
        """至少一个来源失败的课程数，用于提示 due.md 可能不完整。"""
        return self.todo_failed + self.announcement_failed - self.both_failed


@dataclass
class SubmitOptions:
    """``bb-sync submit`` 的运行时选项。"""

    target: submitter.AssignmentTarget
    files: list[Path]
    console: Console
    comment: str = ""
    resubmit: bool = False
    headed: bool = False
    #: 跑完保留后台浏览器（默认跑完就关）
    keep_open: bool = False


@dataclass
class CourseListOptions:
    """``bb-sync course list`` 的运行时选项。"""

    console: Console
    courses: list[str] | None = None
    course_dirs: dict[str, str] = field(default_factory=dict)
    headed: bool = False
    #: 跑完保留后台浏览器（默认跑完就关）
    keep_open: bool = False


@dataclass
class StatusOptions:
    """``bb-sync status`` 的运行时选项。"""

    console: Console
    courses: list[str] | None = None
    retired: list[str] = field(default_factory=list)
    #: 临时包含已退役课程（不取消配置文件中的 retired 状态）
    include_retired: bool = False
    headed: bool = False
    #: 跑完保留后台浏览器（默认跑完就关）
    keep_open: bool = False


@dataclass
class GradesOptions:
    """``bb-sync grades`` 的运行时选项。"""

    console: Console
    courses: list[str] | None = None
    retired: list[str] = field(default_factory=list)
    #: 临时包含已退役课程（不取消配置文件中的 retired 状态）
    include_retired: bool = False
    headed: bool = False
    #: 跑完保留后台浏览器（默认跑完就关）
    keep_open: bool = False
    #: 把每门课的成绩写入对应课程目录下的 grades.md（默认只读不写盘）
    write: bool = False
    #: 课程资源根目录（仅在 --write 时需要）
    root: Path | None = None
    #: 课程代码 → 本地文件夹名的显式映射
    course_dirs: dict[str, str] = field(default_factory=dict)
    #: 配置文件里的 weights：课程代码 → 类别 → 百分比
    weights: dict[str, dict[str, float]] = field(default_factory=dict)
    #: 临时显示旧学期遗留的 upcoming 行（默认隐藏）
    include_stale: bool = False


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


def _drive_available(root: Path) -> bool:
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
    if not _drive_available(root):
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


def sync_course(
    page,
    course: Course,
    course_dir: Path,
    options: SyncOptions,
    stats: SyncStats,
    downloads: downloader.DownloadSession,
    announcements: list[dict[str, str]] | None = None,
) -> None:
    """同步单门课程：公告 → 内容区 → 逐文件下载。"""
    console = options.console
    settings = options.settings
    keywords = settings.keywords

    console.line(
        ("=== ", STYLE_MUTED),
        (course.code or "?", f"{STYLE_ACCENT} {STYLE_HEADING}"),
        (" | ", STYLE_MUTED),
        (course.title, STYLE_HEADING),
        (" → ", STYLE_MUTED),
        (str(course_dir), STYLE_MUTED),
        (" ===", STYLE_MUTED),
    )
    if not options.dry_run:
        course_dir.mkdir(parents=True, exist_ok=True)

    if settings.announcements and announcements is not None:
        scraper.write_announcements(course, course_dir, announcements, options.dry_run, console)

    all_items: list[FileItem] = []
    visited: set[str] = set()
    menu = scraper.collect_menu_links(page, course)
    menu_ids = {cid for url, _ in menu if (cid := scraper.content_id(url))}
    areas = ", ".join(n for _, n in menu) or "(无)"
    console.line(("    内容区: ", STYLE_MUTED), (areas, STYLE_TEXT))
    for area_url, area_name in menu:
        all_items += scraper.find_files(
            page,
            area_url,
            area_name,
            1,
            settings.max_depth,
            keywords,
            visited,
            menu_ids=menu_ids,
        )

    # 去重（同一文件可能出现在多个位置）。按分类优先级排序后处理，
    # 让同一文件名同时出现在具体内容区（assignments/tutorials）与兜底 lectures 时，
    # 落盘位置不随左侧菜单顺序变化。
    priority = {"assignments": 0, "tutorials": 1, "lectures": 2}
    uniq: dict[str, FileItem] = {}
    for item in sorted(all_items, key=lambda entry: priority.get(entry.category, 3)):
        uniq.setdefault(item.url, item)
    console.line(
        ("    发现 ", STYLE_MUTED),
        (str(len(uniq)), STYLE_HEADING),
        (" 个文件", STYLE_MUTED),
    )

    if not options.dry_run:
        downloader.cleanup_stale_parts(course_dir)
    index = downloader.build_index(course_dir)
    label = course.code or course.title
    for item in uniq.values():
        try:
            status, name = downloads.download_item(item, course_dir, options.dry_run, index)
        except Exception as exc:  # 单个文件失败不中断整门课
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


def _print_plan(console: Console, courses: list[Course], root: Path, dry_run: bool) -> None:
    """开始下载前，先打印「将要写入哪些目录」的计划，方便确认落点。

    每个课程目录都显示为**绝对路径**——相对路径容易让人误判落盘位置。
    """
    console.rule("同步计划")
    console.line(("根目录: ", STYLE_MUTED), (str(root), STYLE_TEXT))
    console.log("课程目录:", level="muted")
    for course in courses:
        label = course.code or course.title
        console.line(
            ("  ", STYLE_TEXT),
            (f"{label:<10}", STYLE_ACCENT),
            (" → ", STYLE_MUTED),
            (str(root / course.slug), STYLE_MUTED),
        )
    console.line(
        ("合计 ", STYLE_MUTED),
        (str(len(courses)), STYLE_HEADING),
        (" 门课程", STYLE_MUTED),
        ("（dry-run，不会写入）" if dry_run else "", STYLE_WARN),
    )
    console.log("")


def _load_announcements(
    page, courses: list[Course], console: Console
) -> dict[str, list[dict[str, str]]] | None:
    """一次抓取全部公告并按课程分发；返回 None 表示抓取失败（所有课程公告缺失）。"""
    try:
        entries = scraper.scrape_announcement_entries(page)
    except Exception as exc:  # 公告失败不阻塞主流程
        if is_target_closed(exc):
            raise
        console.warn(f"公告抓取失败（全部课程）: {exc}")
        return None
    return scraper.group_announcement_entries(entries, courses)


def _scan_due_items(
    page,
    courses: list[Course],
    console: Console,
    announcements: dict[str, list[dict[str, str]]] | None = None,
) -> DueScan:
    """逐课程抓取 To Do；公告复用已按课程分发的全局抓取结果，并统计失败情况。"""
    scan = DueScan()
    for course in courses:
        label = course.code or course.title
        todo_items: list[DueItem] = []
        announcement_items: list[DueItem] = []
        todo_ok = False
        announcement_ok = False
        try:
            todo_items = scraper.scrape_due_items(page, course, console)
            todo_ok = True
        except Exception as exc:  # 单门课失败不阻断其它课程
            if is_target_closed(exc):
                raise
            scan.todo_failed += 1
            console.warn(f"[due] {label} To Do 抓取失败: {exc}")
        if announcements is not None:
            try:
                entries = announcements.get(course.bb_id, [])
                announcement_items = scraper.parse_announcement_due_items(entries, course)
                announcement_ok = True
            except Exception as exc:  # 公告解析失败不影响已读到的 To Do
                if is_target_closed(exc):
                    raise
                console.warn(f"[due] {label} 公告解析失败: {exc}")
        if not announcement_ok:
            scan.announcement_failed += 1
        if not todo_ok and not announcement_ok:
            scan.both_failed += 1
        if not todo_ok or not announcement_ok:
            scan.incomplete_course_ids.add(course.bb_id)
        # 公告里的作业 deadline 常与 To Do 模块重复：同一个事件只保留 To Do 那份。
        scan.items.extend(due.merge_due_items(todo_items, announcement_items))
    scan.items = due.sort_due_items(scan.items)
    return scan


def _apply_retired_filter(
    courses: list[Course],
    retired: list[str],
    *,
    include_retired: bool,
    console: Console,
) -> list[Course]:
    """默认跳过 ``retired`` 列表中的课程；传入 ``--include-retired`` 时临时保留。"""
    if include_retired or not retired:
        return courses
    active, skipped = activity.filter_retired_courses(courses, retired)
    if skipped:
        names = ", ".join(course.code or course.title for course in skipped)
        console.log(f"[scan] 已跳过 {len(skipped)} 门退役课程: {names}")
    if not active:
        raise NotFoundError(
            "所有匹配课程均已退役，本次无可处理课程",
            "加 --include-retired 临时包含已退役课程，或运行 bb-sync course unretire <课程> 恢复",
        )
    return active


def run_sync(options: SyncOptions) -> SyncStats:
    """执行一次完整同步。"""
    console = options.console
    settings = options.settings

    first_run = ensure_root_directory(options.root)
    if first_run:
        console.log(f"[info] 首次运行：课程文件将下载到 {options.root}")
        console.log("       （永久修改：bb-sync config set root <目录>；临时指定：--root）")

    include = options.courses if options.courses else settings.include
    explicit_dirs = settings.course_dirs
    stats = SyncStats()

    # ---- 浏览器：独立 profile，登录态跨次运行保留；跑完默认自动关闭 ----
    with launcher.open_page(console, headed=options.headed, keep_open=options.keep_open) as page:
        ensure_login(page, console, headed=options.headed)

        all_courses = scraper.scrape_courses(page, include, console)
        if not all_courses:
            raise NotFoundError(
                "未发现课程",
                "确认已登录且账号下有课程；也可用 bb-sync course list 先看看",
            )
        courses = _apply_retired_filter(
            all_courses,
            settings.retired,
            include_retired=options.include_retired,
            console=console,
        )
        retired_ids = {c.bb_id for c in all_courses} - {c.bb_id for c in courses}

        # 先算出每门课的落盘目录并整体打印，再逐门开始下载
        for course in courses:
            course.slug = folder_name(course, explicit_dirs)
        announcements = _load_announcements(page, courses, console)
        _print_plan(console, courses, options.root, options.dry_run)

        downloads = downloader.DownloadSession(page, page.request, options.console)
        course_downloads: dict[str, int] = {}
        local_material_dates: dict[str, date | None] = {}
        for course in courses:
            stats.courses.append(course.code or course.title)
            course_dir = options.root / course.slug
            local_material_dates[course.bb_id] = activity.latest_course_material_date(course_dir)
            course_announcements = (
                None if announcements is None else announcements.get(course.bb_id, [])
            )
            before_downloaded = stats.downloaded
            before_would = stats.would_download
            sync_course(
                page,
                course,
                course_dir,
                options,
                stats,
                downloads,
                course_announcements,
            )
            delta_downloaded = stats.downloaded - before_downloaded
            delta_would = stats.would_download - before_would
            course_downloads[course.bb_id] = delta_downloaded + (
                delta_would if options.dry_run else 0
            )

        scan = _scan_due_items(page, courses, console, announcements)
        due_items = scan.items
        due_path = options.root / "due.md"
        if options.dry_run:
            if scan.both_failed == len(courses):
                message = "待办抓取全部失败"
            elif not due_items and not scan.incomplete:
                message = "Congratulations! 没有待办"
            else:
                message = f"待办 {len(due_items)} 项"
            console.line(
                ("[due] ", STYLE_ACCENT),
                (f"{message}（dry-run，未写入 due.md）", STYLE_MUTED),
            )
        elif scan.both_failed == len(courses):
            console.warn("[due] 所有课程待办抓取失败，保留现有 due.md")
        else:
            write_status = due.update_due_markdown(
                due_path,
                courses,
                due_items,
                failed=scan.incomplete,
                retired_course_ids=retired_ids,
            )
            if write_status == due.DueWriteStatus.SKIPPED_SCOPE:
                console.warn(f"[due] 本次课程范围未覆盖原清单中的其他课程，已保留现有 {due_path}")
            elif write_status == due.DueWriteStatus.SKIPPED_INCOMPLETE:
                console.warn(
                    f"[due] 有 {scan.incomplete} 门课程待办或公告读取失败，已保留现有 {due_path}"
                )
            else:
                changed = write_status == due.DueWriteStatus.WRITTEN
                tail = _due_write_tail(changed)
                if due_items:
                    console.line(
                        ("[due] ", STYLE_ACCENT), (f"{len(due_items)} 项{tail}", STYLE_TEXT)
                    )
                elif scan.incomplete:
                    console.line(
                        ("[due] ", STYLE_ACCENT),
                        (f"未读取到待办（部分课程失败）{tail}", STYLE_MUTED),
                    )
                else:
                    console.line(
                        ("[due] ", STYLE_ACCENT),
                        (f"Congratulations! 没有待办{tail}", STYLE_SUCCESS),
                    )
                if note := due.conflict_note(due_items):
                    console.line(("[due] ", STYLE_ACCENT), (note, STYLE_WARN))

        due_by_course: dict[str, list[DueItem]] = {}
        for item in due_items:
            due_by_course.setdefault(item.course_id, []).append(item)
        signals = [
            activity.CourseActivitySignal(
                course=course,
                downloaded=course_downloads.get(course.bb_id, 0),
                announcements=(
                    None if announcements is None else announcements.get(course.bb_id, [])
                ),
                due_items=due_by_course.get(course.bb_id, []),
                due_complete=course.bb_id not in scan.incomplete_course_ids,
                local_material_date=local_material_dates.get(course.bb_id),
            )
            for course in courses
        ]
        existing_store = activity.load_activity_store()
        updated_store, stale_courses = activity.evaluate_courses(
            existing_store,
            signals,
            stale_days=settings.stale_days,
            retired=settings.retired,
        )
        stats.stale_courses = stale_courses
        if not options.dry_run:
            try:
                activity.save_activity_store(updated_store)
            except OSError as exc:
                console.warn(f"保存课程活跃度状态失败: {exc}")

    # 浏览器由 open_page 收尾：默认已关闭（--keep-open 则留在后台）
    _print_summary(console, stats, options.dry_run)
    _print_saved_files(console, stats.files)
    if scan.both_failed < len(courses):
        _print_due_details(console, due_items, scan.incomplete)
    _print_stale_courses(console, stats.stale_courses, settings.stale_days)
    return stats


def _due_write_tail(changed: bool) -> str:
    """due.md 写入结果的后缀：没变化时说明未重写，免得以为命令没生效。"""
    return " → due.md" if changed else "（due.md 内容未变，未重写）"


def _print_summary(console: Console, stats: SyncStats, dry_run: bool) -> None:
    """汇总输出（stderr，人读）。"""
    console.rule("汇总")
    if dry_run:
        console.line(
            ("待下载: ", STYLE_TEXT),
            (str(stats.would_download), f"{STYLE_HEADING} {STYLE_WARN}"),
            (" 个文件（未实际下载）", STYLE_MUTED),
        )
    else:
        console.line(
            ("新下载 ", STYLE_TEXT),
            (str(stats.downloaded), f"{STYLE_HEADING} {STYLE_SUCCESS}"),
            (" 个，已存在跳过 ", STYLE_MUTED),
            (str(stats.exists), STYLE_HEADING),
            (" 个", STYLE_MUTED),
        )
    if stats.failed:
        console.line(
            ("! 失败 ", STYLE_WARN),
            (str(stats.failed), f"{STYLE_HEADING} {STYLE_WARN}"),
            (" 个", STYLE_WARN),
        )


def _print_saved_files(console: Console, files: list[SavedFile]) -> None:
    """在 ``run`` 最后逐行列出本次新下载的文件（stderr）。

    行格式 ``[new] 课程 | 相对路径``——路径本身以类别目录开头（``lectures/``、
    ``assignments/hw2/``），不必再单独标一次类别。逐文件日志负责「跑的时候看进度」，
    这里负责「跑完了看这一轮到底多了什么」。没有新文件时不打印标题，避免空区块。
    """
    if not files:
        return
    console.rule("新下载明细")
    for saved in files:
        console.line(
            ("[new] ", STYLE_SUCCESS),
            (saved.course, STYLE_ACCENT),
            (" | ", STYLE_MUTED),
            (saved.name, STYLE_TEXT),
        )


def _print_due_details(
    console: Console, items: list[DueItem], failed: int = 0, *, today: date | None = None
) -> None:
    """在 ``run`` 最后逐行打印待办明细（stderr）。

    行格式 ``[due] 日期（状态）| 课程 | 标题``；只有**已经过去**的条目才带状态，
    否则整屏都是「还有 N 天」，反而看不出哪条已经过期。
    """
    if not items:
        if failed:
            console.log("[due] 没有可显示的待办明细（部分课程抓取失败）")
        else:
            console.log("[due] Congratulations! 没有待办。")
        return
    day = today or date.today()
    console.rule("待办明细")
    for item in items:
        due_date = item.due_date.isoformat() if item.due_date else "日期未知"
        date_style = STYLE_TEXT if item.due_date is not None else STYLE_MUTED
        if item.due_date is not None and item.due_date < day:
            due_date = f"{due_date}（{due.relative_due(item, day)}）"
            date_style = STYLE_ERROR  # 逾期 / 已考过：唯一需要马上去看的
        elif item.due_date == day:
            date_style = STYLE_WARN
        label = due.kind_label(item.kind)
        badge = f"【{label}】" if label else ""
        console.line(
            ("[due] ", STYLE_ACCENT),
            (due_date, date_style),
            (" | ", STYLE_MUTED),
            (item.course_label, STYLE_ACCENT),
            (" | ", STYLE_MUTED),
            (badge, STYLE_BADGE),
            (due.display_title(item), STYLE_TEXT),
        )


def _print_stale_courses(
    console: Console, stale_courses: list[StaleCourse], stale_days: int
) -> None:
    """在 ``run`` 末尾向 stderr 输出低打扰退役提示（``--quiet`` 下静默）。"""
    if not stale_courses or console.quiet:
        return
    console.hint(activity.format_stale_hint(stale_courses, stale_days))


def list_courses(options: CourseListOptions) -> list[Course]:
    """仅列出课程（不下载），供 ``bb-sync course list`` 使用。"""
    console = options.console
    with launcher.open_page(console, headed=options.headed, keep_open=options.keep_open) as page:
        ensure_login(page, console, headed=options.headed)
        include = options.courses if options.courses else "all"
        courses = scraper.scrape_courses(page, include, console)
        for course in courses:
            course.slug = folder_name(course, options.course_dirs)
    return courses


def run_due(options: DueOptions) -> DueStats:
    """扫描课程主页的 To Do 模块，并生成全局 ``due.md``。"""
    console = options.console
    settings = options.settings
    first_run = ensure_root_directory(options.root)
    if first_run:
        console.log(f"[info] 待办文件将写入 {options.root / 'due.md'}")

    include = options.courses if options.courses else settings.include
    stats = DueStats(path=str(options.root / "due.md"))

    with launcher.open_page(console, headed=options.headed, keep_open=options.keep_open) as page:
        ensure_login(page, console, headed=options.headed)

        all_courses = scraper.scrape_courses(page, include, console)
        if not all_courses:
            raise NotFoundError(
                "未发现课程",
                "确认已登录且账号下有课程；也可用 bb-sync course list 先看看",
            )
        courses = _apply_retired_filter(
            all_courses,
            settings.retired,
            include_retired=options.include_retired,
            console=console,
        )
        retired_ids = {c.bb_id for c in all_courses} - {c.bb_id for c in courses}

        stats.courses = [course.code or course.title for course in courses]
        announcements = _load_announcements(page, courses, console)
        scan = _scan_due_items(page, courses, console, announcements)
        stats.failed = scan.todo_failed
        stats.announcement_failed = scan.announcement_failed

        if scan.both_failed == len(courses):
            raise NetworkError(
                "所有课程的待办与公告都抓取失败",
                "检查网络连接与登录状态，或先用 bb-sync run --headed 刷新登录态",
            )

        stats.items = scan.items
        write_status = due.update_due_markdown(
            options.root / "due.md",
            courses,
            scan.items,
            failed=scan.incomplete,
            retired_course_ids=retired_ids,
        )

    console.rule("待办汇总")
    if write_status == due.DueWriteStatus.SKIPPED_SCOPE:
        summary_tail = f"本次课程范围未覆盖原清单，已保留现有 {stats.path}"
    elif write_status == due.DueWriteStatus.SKIPPED_INCOMPLETE:
        summary_tail = f"部分课程读取失败，已保留现有 {stats.path}"
    elif write_status == due.DueWriteStatus.WRITTEN:
        summary_tail = f"已写入 {stats.path}"
    else:
        summary_tail = f"{stats.path} 内容未变，未重写"
    console.line(
        ("发现 ", STYLE_TEXT),
        (str(stats.total), f"{STYLE_HEADING} {STYLE_WARN if stats.total else STYLE_SUCCESS}"),
        (" 项待办，", STYLE_TEXT),
        (summary_tail, STYLE_MUTED),
    )
    if write_status == due.DueWriteStatus.SKIPPED_SCOPE:
        console.warn(f"[due] 本次课程范围未覆盖原清单中的其他课程，已保留现有 {stats.path}")
    problems = []
    if stats.failed:
        problems.append(f"{stats.failed} 门课程 To Do 抓取失败")
    if stats.announcement_failed:
        problems.append(f"{stats.announcement_failed} 门课程公告抓取失败")
    if note := due.conflict_note(stats.items):
        console.line(("[due] ", STYLE_ACCENT), (note, STYLE_WARN))
    if problems:
        tail = (
            "已保留现有 due.md"
            if write_status == due.DueWriteStatus.SKIPPED_INCOMPLETE
            else "due.md 可能不完整"
        )
        console.warn("；".join(problems) + f"，{tail}")
    return stats


def submit_assignment(options: SubmitOptions) -> submitter.SubmitResult:
    """上传并提交一次作业。

    复用 ``open_page`` 的浏览器实例与 profile：登录态、代理、cookie 都跟
    ``bb-sync run`` 完全一致，不需要第二次登录。
    """
    console = options.console
    with launcher.open_page(console, headed=options.headed, keep_open=options.keep_open) as page:
        ensure_login(page, console, headed=options.headed)
        result = submitter.submit_assignment(
            page,
            options.target,
            options.files,
            console,
            comment=options.comment,
            resubmit=options.resubmit,
        )

    console.line(
        ("[submit] ", STYLE_ACCENT),
        (f"已提交 {len(result.files)} 个文件 → ", STYLE_TEXT),
        (result.target.upload_url, STYLE_MUTED),
    )
    return result


def collect_status(options: StatusOptions) -> StatusStats:
    """只读收集作业提交状态；单门课失败不影响其他课程。"""
    console = options.console
    stats = StatusStats()
    with launcher.open_page(console, headed=options.headed, keep_open=options.keep_open) as page:
        ensure_login(page, console, headed=options.headed)

        include = options.courses if options.courses else "all"
        courses = scraper.scrape_courses(page, include, console)
        if not courses:
            raise NotFoundError(
                "未发现课程",
                "确认课程代码拼写；也可用 bb-sync course list 先看看账号下有哪些课",
            )
        courses = _apply_retired_filter(
            courses,
            options.retired,
            include_retired=options.include_retired,
            console=console,
        )

        stats.courses = [course.code or course.title for course in courses]
        for course in courses:
            label = course.code or course.title
            console.step(f"[status] {label} 读取 My Grades")
            try:
                stats.items.extend(status_scraper.scrape_course_status(page, course, console))
            except AuthError:
                raise
            except Exception as exc:
                if is_target_closed(exc):
                    raise
                stats.failed += 1
                console.warn(f"{label} 读取提交状态失败: {exc}")

        if stats.failed == len(courses):
            raise NetworkError(
                "所有课程的 My Grades 都读取失败",
                "检查网络与登录状态；也可先运行 bb-sync run --headed 刷新登录态",
            )

    console.log(f"[status] 扫描到 {stats.total} 个作业 / 评分项")
    return stats


def collect_grades(options: GradesOptions) -> GradesStats:
    """只读收集 My Grades 成绩与总评；单门课失败不影响其他课程。

    可选 ``write=True`` 时把每门课的结果写到 ``<root>/<课程目录>/grades.md``，
    复用同步的课程目录命名与配置映射；写入失败只警告，不丢掉已经读取到的成绩。
    """
    console = options.console
    stats = GradesStats()
    root = options.root
    if options.write:
        if root is None:
            raise ConfigError(
                "--write 需要课程资源根目录",
                "请先运行 bb-sync config set root <目录>，或在配置文件中设置 root",
            )
        ensure_root_directory(root)

    with launcher.open_page(console, headed=options.headed, keep_open=options.keep_open) as page:
        ensure_login(page, console, headed=options.headed)

        include = options.courses if options.courses else "all"
        courses = scraper.scrape_courses(page, include, console)
        if not courses:
            raise NotFoundError(
                "未发现课程",
                "确认课程代码拼写；也可用 bb-sync course list 先看看账号下有哪些课",
            )
        courses = _apply_retired_filter(
            courses,
            options.retired,
            include_retired=options.include_retired,
            console=console,
        )

        for course in courses:
            label = course.code or course.title
            console.step(f"[grades] {label} 读取 My Grades")
            try:
                course_grades = grades_scraper.scrape_course_grades(
                    page,
                    course,
                    console,
                    include_stale=options.include_stale,
                )
            except AuthError:
                raise
            except Exception as exc:
                if is_target_closed(exc):
                    raise
                stats.failed += 1
                console.warn(f"{label} 读取成绩失败: {exc}")
                continue

            weights_info = weights_writer.weights_for_course(options.weights, course)
            if weights_info is not None:
                if weights_info.detail:
                    console.warn(f"{label} {weights_info.detail}")
                course_grades = weights_writer.apply_weights(course_grades, weights_info)

            if options.write and root is not None:
                course.slug = folder_name(course, options.course_dirs)
                target = root / course.slug / "grades.md"
                try:
                    grades_writer.write_grades_markdown(target, course_grades)
                except OSError as exc:
                    console.warn(f"{label} 写入 grades.md 失败: {exc}")
                else:
                    course_grades = replace(course_grades, path=str(target))
                    console.log(f"[grades] {label} 已写入 {target}")

            stats.courses.append(course_grades)

        if stats.failed == len(courses):
            raise NetworkError(
                "所有课程的 My Grades 都读取失败",
                "检查网络与登录状态；也可先运行 bb-sync run --headed 刷新登录态",
            )

    console.log(f"[grades] 读取到 {stats.total} 个成绩项")
    return stats


__all__ = [
    "CourseListOptions",
    "SyncOptions",
    "DueOptions",
    "SubmitOptions",
    "GradesOptions",
    "StatusOptions",
    "collect_grades",
    "collect_status",
    "ensure_root_directory",
    "folder_name",
    "list_courses",
    "plan_root",
    "run_sync",
    "run_due",
    "submit_assignment",
    "sync_course",
]
