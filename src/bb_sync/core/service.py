"""Blackboard 命令服务。统一管理浏览器会话，按命令选择下载、待办或提交策略。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, sync_playwright

from bb_sync.blackboard import content, downloader, scraper, submitter
from bb_sync.blackboard import deadlines as deadlines
from bb_sync.blackboard import status as status_scraper
from bb_sync.blackboard.login import ensure_login
from bb_sync.blackboard.models import (
    ContentScan,
    Course,
    DueFileStatus,
    DueStats,
    StatusStats,
    SyncStats,
)
from bb_sync.blackboard.retry import PAGE_READ_ERRORS
from bb_sync.browser import launcher
from bb_sync.browser.errors import is_target_closed
from bb_sync.core import due, scan_content, scan_courses, scan_notices, sync_files, sync_output
from bb_sync.core.config import Settings
from bb_sync.core.content_tasks import parse_content_tasks as parse_content_tasks
from bb_sync.core.due_scan import DueScan
from bb_sync.core.errors import NetworkError, NotFoundError
from bb_sync.core.output import (
    STYLE_ACCENT,
    STYLE_MUTED,
    STYLE_TEXT,
    Console,
)
from bb_sync.core.sync_files import ensure_root_directory, folder_name, plan_root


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
    #: 跑完保留后台浏览器（默认跑完就关）
    keep_open: bool = False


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
class StatusOptions:
    """``bb-sync status`` 的运行时选项。"""

    console: Console
    courses: list[str] | None = None
    headed: bool = False
    #: 跑完保留后台浏览器（默认跑完就关）
    keep_open: bool = False


@contextmanager
def _logged_in(
    options: SyncOptions | DueOptions | SubmitOptions | StatusOptions, *, log_browser: bool = False
) -> Iterator[tuple[BrowserContext, Page]]:
    """每条命令独占一个标签页。先释放标签页，再退出 Playwright 和浏览器会话。"""
    console = options.console
    with (
        launcher.browser_session(
            console, headed=options.headed, keep_open=options.keep_open
        ) as session,
        sync_playwright() as playwright,
        launcher.connect(playwright, session) as (_, context, page),
    ):
        if log_browser:
            console.debug(
                f"[browser] CDP 已接入 (UA: {context.browser.version if context.browser else '?'})"
            )
        ensure_login(page, console, headed=options.headed)
        yield context, page


def sync_course(
    page,
    course: Course,
    course_dir: Path,
    options: SyncOptions,
    stats: SyncStats,
    downloads: downloader.DownloadSession,
    announcements: list[dict[str, str]] | None = None,
    *,
    on_home: content.HomeReader | None = None,
) -> ContentScan:
    """同步单门课程，待办直接复用本次读取的内容条目。"""
    console = options.console
    settings = options.settings

    sync_output.print_course(console, course, course_dir)
    if not options.dry_run:
        course_dir.mkdir(parents=True, exist_ok=True)

    if settings.announcements and announcements is not None:
        scraper.write_announcements(course, course_dir, announcements, options.dry_run, console)

    result = scan_content.read_content(
        page, course, settings, console, collect_files=True, on_home=on_home
    )
    sync_files.download_files(
        course, course_dir, result.files, stats, downloads, console=console, dry_run=options.dry_run
    )
    return result


def _update_due_file(
    options: SyncOptions | DueOptions,
    courses: list[Course],
    scan: DueScan,
    *,
    dry_run: bool = False,
) -> DueFileStatus:
    """两个命令共用相同的保护条件，明确区分预览、跳过和真正的空清单。"""
    console = options.console
    include = options.courses or options.settings.include
    missing: set[str] = set()
    if isinstance(include, list):
        missing = {code.upper() for code in include} - {c.code.upper() for c in courses}

    path = options.root / "due.md"
    status = due.update_due_markdown(
        path,
        courses,
        scan.items,
        failed=scan.incomplete + len(missing),
        dry_run=dry_run,
        event_changes={
            row.course_id: row.event_changes for row in scan.coverage if row.event_changes
        },
    )
    sync_output.report_due_status(console, path, scan, missing, status)
    return status


def _discover_courses(page: Page, options: SyncOptions | DueOptions) -> list[Course]:
    """同步和待办都要求确认非空课程范围，不能据此把旧清单清空。"""
    include = options.courses or options.settings.include
    courses = scraper.scrape_courses(page, include, options.console)
    if not courses:
        raise NotFoundError(
            "未发现课程，未写入 due.md",
            "请核对登录状态与选课范围，或用 bb-sync course list 查看课程",
        )
    return courses


def _sync_courses(
    page: Page,
    courses: list[Course],
    options: SyncOptions,
    inputs: scan_courses.ScanInputs,
    stats: SyncStats,
    downloads: downloader.DownloadSession,
) -> tuple[dict[str, ContentScan], scan_notices.NoticeGroups]:
    """逐课处理首轮附件，返回内容快照及要等多来源核对后再写的公告。"""
    scans: dict[str, ContentScan] = {}
    deferred: scan_notices.NoticeGroups = {}
    for course in courses:
        stats.courses.append(course.code or course.title)
        entries = inputs.writable_notices(course.bb_id)
        if options.settings.announcements and entries and inputs.defer_notices(course.bb_id):
            deferred[course.bb_id] = entries
            entries = None
        scans[course.bb_id] = sync_course(
            page,
            course,
            options.root / course.slug,
            options,
            stats,
            downloads,
            entries,
            on_home=inputs.home.read,
        )
    return scans, deferred


def _sync_and_scan(
    page: Page,
    courses: list[Course],
    options: SyncOptions,
    inputs: scan_courses.ScanInputs,
    stats: SyncStats,
    downloads: downloader.DownloadSession,
) -> DueScan:
    """只有 run 会下载文件，并在核对后写入课程公告。"""
    scans, deferred = _sync_courses(page, courses, options, inputs, stats, downloads)

    def recheck(course: Course) -> ContentScan:
        fresh = scan_content.read_content(
            page, course, options.settings, options.console, collect_files=True
        )
        sync_files.download_files(
            course,
            options.root / course.slug,
            fresh.files,
            stats,
            downloads,
            console=options.console,
            dry_run=options.dry_run,
            previous=scans[course.bb_id].files,
        )
        return fresh

    scan = scan_courses.scan_due_items(
        page,
        courses,
        options.console,
        inputs,
        content_scans=scans,
        pending=due.pending_content_details(options.root / "due.md"),
        recheck=recheck,
    )
    stats.due_coverage = scan.coverage
    stats.due_items = scan.items
    for course, coverage in zip(courses, scan.coverage, strict=True):
        if coverage.complete and (entries := deferred.get(course.bb_id)):
            scraper.write_announcements(
                course, options.root / course.slug, entries, options.dry_run, options.console
            )
    return scan


def run_sync(options: SyncOptions) -> SyncStats:
    """执行一次完整同步。"""
    console = options.console

    first_run = ensure_root_directory(options.root)
    if first_run:
        console.log(f"[info] 首次运行：课程文件将下载到 {options.root}")
        console.log("       （永久修改：bb-sync config set root <目录>；临时指定：--root）")

    stats = SyncStats()

    with _logged_in(options, log_browser=True) as (ctx, page):
        courses = _discover_courses(page, options)
        # 先核对所有目录，再开始写任何课程文件。
        sync_files.plan_course_dirs(courses, options.root, options.settings.course_dirs)
        inputs = scan_courses.prepare_scan(page, courses, console, options.root / "due.md")
        sync_output.print_plan(console, courses, options.root, options.dry_run)
        downloads = downloader.DownloadSession(page, ctx.request)
        scan = _sync_and_scan(page, courses, options, inputs, stats, downloads)

    sync_output.print_summary(console, stats, options.dry_run)
    sync_output.print_saved_files(console, stats.files)
    stats.due_file_status = _update_due_file(options, courses, scan, dry_run=options.dry_run)
    if scan.items or (
        stats.due_file_status.complete and not any(r.event_changes for r in scan.coverage)
    ):
        sync_output.print_due_details(console, scan.items)
    return stats


def list_courses(options: SyncOptions) -> list[Course]:
    """仅列出课程（不下载），供 ``bb-sync course list`` 使用。"""
    console = options.console
    with _logged_in(options) as (_, page):
        include = options.courses if options.courses else "all"
        courses = scraper.scrape_courses(page, include, console)
        sync_files.plan_course_dirs(courses, options.root, options.settings.course_dirs)
    return courses


def run_due(options: DueOptions) -> DueStats:
    """扫描 To Do、公告及课程正文，生成全局 ``due.md``。"""
    console = options.console
    settings = options.settings
    first_run = ensure_root_directory(options.root)
    if first_run:
        console.log(f"[info] 待办文件路径 {options.root / 'due.md'}")

    stats = DueStats(path=str(options.root / "due.md"))

    with _logged_in(options) as (_, page):
        courses = _discover_courses(page, options)
        stats.courses = [course.code or course.title for course in courses]
        inputs = scan_courses.prepare_scan(page, courses, console, options.root / "due.md")
        content_scans = {
            course.bb_id: scan_content.read_content(
                page, course, settings, console, collect_files=False, on_home=inputs.home.read
            )
            for course in courses
        }
        scan = scan_courses.scan_due_items(
            page,
            courses,
            console,
            inputs,
            content_scans=content_scans,
            pending=due.pending_content_details(options.root / "due.md"),
            recheck=lambda c: scan_content.read_content(
                page, c, settings, console, collect_files=False
            ),
        )
        stats.due_coverage = scan.coverage
        stats.failed = scan.todo_failed
        stats.announcement_failed = scan.announcement_failed

        if scan.all_failed == len(courses) and not scan.items:
            raise NetworkError(
                "所有课程的 To Do、公告和 Content 均抓取失败，未写入 due.md",
                "检查网络连接与登录状态，或先用 bb-sync run --headed 刷新登录态",
            )

        stats.items = scan.items

    console.rule("待办汇总")
    stats.due_file_status = _update_due_file(options, courses, scan)
    if scan.items:
        sync_output.print_due_details(console, scan.items)
    return stats


def submit_assignment(options: SubmitOptions) -> submitter.SubmitResult:
    """上传并提交一次作业。

    复用 ``browser_session`` 的浏览器实例与 profile：登录态、代理、cookie 都跟
    ``bb-sync run`` 完全一致，不需要第二次登录。
    """
    console = options.console
    with _logged_in(options) as (_, page):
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
    with _logged_in(options) as (_, page):
        include = options.courses if options.courses else "all"
        courses = scraper.scrape_courses(page, include, console)
        if not courses:
            raise NotFoundError(
                "未发现课程",
                "确认课程代码拼写；也可用 bb-sync course list 先看看账号下有哪些课",
            )

        stats.courses = [course.code or course.title for course in courses]
        for course in courses:
            label = course.code or course.title
            console.step(f"[status] {label} 读取 My Grades")
            try:
                stats.items.extend(status_scraper.scrape_course_status(page, course, console))
            except PAGE_READ_ERRORS as exc:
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


__all__ = [
    "SyncOptions",
    "DueOptions",
    "SubmitOptions",
    "StatusOptions",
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
