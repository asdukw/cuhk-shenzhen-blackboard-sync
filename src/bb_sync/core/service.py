"""同步服务：编排「登录 → 列课 → 抓内容 → 下载」的完整流程。

这一层是 CLI 与站点抓取之间的胶水，负责：
- 把 :class:`~bb_sync.core.config.Settings` 转成具体执行参数
- 驱动浏览器实例的生命周期（复用/启动分离的 Chrome/Edge、接入 CDP）
- 逐课程推进并把结果汇总成 :class:`SyncStats`

本层不直接 ``print``：全部通过注入的 :class:`~bb_sync.core.output.Console`。
"""

from __future__ import annotations

import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath

from playwright.sync_api import Page, sync_playwright

from bb_sync.blackboard import columns, content, deadlines, downloader, scraper, submitter
from bb_sync.blackboard import status as status_scraper
from bb_sync.blackboard.login import ensure_login
from bb_sync.blackboard.models import (
    ContentScan,
    Course,
    DeadlineEvidence,
    DueCoverage,
    DueFileStatus,
    DueItem,
    DueStats,
    EventChange,
    StatusStats,
    SyncStats,
)
from bb_sync.blackboard.retry import PageReader, ReadCoverage, TransientReadError, read_coverage
from bb_sync.browser import launcher
from bb_sync.browser.errors import is_target_closed
from bb_sync.core import due, due_scan, sync_files, sync_output
from bb_sync.core.config import Settings
from bb_sync.core.content_tasks import content_step_loss, missing_delivery, parse_content_tasks
from bb_sync.core.due_scan import DueScan
from bb_sync.core.errors import AuthError, ConfigError, NetworkError, NotFoundError
from bb_sync.core.output import (
    STYLE_ACCENT,
    STYLE_MUTED,
    STYLE_TEXT,
    Console,
)
from bb_sync.core.sync_files import folder_name
from bb_sync.core.sync_files import plan_course_dirs as _plan_course_dirs
from bb_sync.core.sync_output import print_saved_files as _print_saved_files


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


def _read_content(
    page,
    course: Course,
    settings: Settings,
    console: Console,
    *,
    collect_files: bool,
    on_home: content.HomeReader | None = None,
) -> ContentScan:
    """每门课只遍历一次内容区。单课失败时保留其他来源，禁止据此清空待办。"""
    label = course.code or course.title
    console.step(f"[content] {label} 读取课程内容 …")
    try:
        result = content.scan_content_tree(
            page,
            course,
            max_depth=settings.max_depth,
            keywords=settings.keywords,
            collect_files=collect_files,
            on_home=on_home,
        )
    except Exception as exc:
        if is_target_closed(exc):
            raise
        result = ContentScan(errors=[f"读取课程内容失败（{type(exc).__name__}）"])
    if result.retries:
        console.log(f"[content] {label} 菜单或目录重试 {result.retries} 次")
    console.log(f"[content] {label} 已读取 {result.pages} 页，{len(result.entries)} 个内容条目")
    return result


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

    result = _read_content(page, course, settings, console, collect_files=True, on_home=on_home)
    sync_files.download_files(
        course, course_dir, result.files, stats, downloads, console=console, dry_run=options.dry_run
    )
    return result


def _load_announcements(
    page,
    courses: list[Course],
    console: Console,
    ambiguous: dict[str, list[str]] | None = None,
    *,
    recheck: bool = False,
) -> dict[str, list[dict[str, str]]] | None:
    """一次抓取全部公告并按课程分发；返回 None 表示抓取失败（所有课程公告缺失）。"""
    try:
        if recheck:
            # 此处已经是因旧公告缺失而进行的额外复查，不在复查内再次重试。
            entries = scraper.scrape_announcement_entries(page)
        else:
            reader = PageReader(page)
            entries = reader.read(scraper.scrape_announcement_entries)
            if reader.retries:
                console.log("[due] 公告页重试成功")
        return scraper.group_announcement_entries(entries, courses, ambiguous=ambiguous)
    except Exception as exc:  # 公告失败不阻塞主流程
        if is_target_closed(exc):
            raise
        console.warn(f"公告抓取失败（全部课程）: {exc}")
        return None


@dataclass
class _NoticeCheck:
    """复用每门课的公告解析结果。仅未完成任务缺失时追加复查。"""

    items: list[DueItem] = field(default_factory=list)
    error: str = ""
    rechecks: int = 0
    changes: list[EventChange] = field(default_factory=list)


def _check_announcements(
    page,
    courses: list[Course],
    console: Console,
    groups: dict[str, list[dict[str, str]]] | None,
    ambiguous: dict[str, list[str]],
    path: Path,
    pending: dict[str, due.PendingTodos],
) -> dict[str, _NoticeCheck]:
    """全局页只补读一次。只替换复核通过的整门课，禁止拼接两个版本的公告。"""
    if not groups:
        return {}
    expected = due.pending_announcements(path)
    checks: dict[str, _NoticeCheck] = {}
    missing: set[str] = set()
    for course in courses:
        cid = course.bb_id
        if cid in ambiguous or cid not in groups:
            continue
        check = checks[cid] = _NoticeCheck()
        try:
            check.items = scraper.parse_announcement_due_items(
                groups[cid], course, changes=check.changes
            )
        except Exception as exc:
            if is_target_closed(exc):
                raise
            check.changes.clear()
            check.error = f"公告解析失败（{type(exc).__name__}）"
            continue
        # 混合任务可迁移，须等其他来源到齐才能下结论。此前不能让缺项公告覆盖旧文件。
        if cid in pending and pending[cid].recheck_source("announcement", check.items):
            missing.add(cid)
        if cid not in expected:
            continue
        if lost := due.missing_announcements(cid, expected[cid], check.items, check.changes):
            check.error = "未勾选的公告任务缺失或截止时刻不完整，请核对：" + "、".join(
                title for _, title in lost
            )
            missing.add(cid)
    if not missing:
        return checks

    console.log(f"[due] {len(missing)} 门课缺少上次的公告任务，复查全局公告页")
    uncertain: dict[str, list[str]] = {}
    fresh = _load_announcements(page, courses, console, uncertain, recheck=True)
    for course in courses:
        cid = course.bb_id
        if cid not in checks:
            continue
        check = checks[cid]
        if cid not in missing:
            # 复查拿到的是全局页。另一门课若有新增或更改，也须整课验证，不能只看触发者。
            # 未返回该课任何公告时，沿用该课已验证的首读，不能用空快照撤下它。
            if check.error or not fresh or cid not in fresh:
                continue
            if not fresh[cid] and groups[cid]:
                continue
            if cid not in uncertain and fresh[cid] == groups[cid]:
                continue
        check.rechecks = 1
        if not fresh or cid not in fresh:
            check.error = check.error or "复查时未取得本课程公告，请核对"
            continue
        if cid in uncertain:
            ambiguous[cid] = uncertain[cid]
            continue
        try:
            revised_changes: list[EventChange] = []
            revised = scraper.parse_announcement_due_items(
                fresh[cid], course, changes=revised_changes
            )
        except Exception as exc:
            if is_target_closed(exc):
                raise
            check.error = f"复查公告解析失败（{type(exc).__name__}）"
            continue
        reduced = Counter(scraper.announcement_keys(groups[cid])) - Counter(
            scraper.announcement_keys(fresh[cid])
        )
        if reduced or due.missing_announcements(
            cid, due.observed_notices(check.items), revised, revised_changes
        ):
            check.error = "复查时部分公告、正文或截止时刻消失，请核对"
        elif due.missing_announcements(cid, expected.get(cid, []), revised, revised_changes):
            check.error = check.error or "复查的公告仍不能核实旧清单，请核对"
        else:
            groups[cid] = fresh[cid]
            check.items = revised
            check.changes = revised_changes
            check.error = ""
    return checks


def _content_tasks(result: ContentScan, course: Course) -> list[DueItem]:
    try:
        return parse_content_tasks(result.entries, course)
    except Exception as exc:
        if is_target_closed(exc):
            raise
        result.errors.append(f"作业要求解析失败（{type(exc).__name__}）")
        return []


def _content_reduced(first: DueItem, revised: DueItem, *, losses: list[str] | None = None) -> bool:
    """同一轮两次目录读取之间，入口仍在也可能只加载了部分提交要求。"""

    def missing(reason: str) -> bool:
        if losses is not None:
            losses.append(f"{first.content_id} 缺少{reason}")
        return True

    before, after = first.content_snapshot, revised.content_snapshot
    if before and not after:
        return missing("正文记录")
    if before and after and (loss := content_step_loss(before, after)):
        return missing(loss)
    if (
        (first.due_window and not before and not revised.due_window)
        or (first.content_due_text and not revised.content_due_text)
        or missing_delivery(first.deliverables, revised)
        or len(first.requirements) > len(revised.requirements)
    ):
        return missing("正文时间、交付步骤或要求")
    if first.provider in {"blackboard", "veriguide"} and first.provider != revised.provider:
        return missing("原提交入口")
    if first.due_window and not first.window_year_inferred and revised.window_year_inferred:
        return missing("交付年份")

    def clauses(text: str) -> set[str]:
        return {part.strip() for part in text.replace("，", ",").split(",") if part.strip()}

    for old, new in (
        (first.requirements, revised.requirements),
        (first.deliverables, revised.deliverables),
    ):
        removed, added = set(old) - set(new), set(new) - set(old)
        if any(b in a or clauses(b) < clauses(a) for a in removed for b in added):
            return missing("部分正文要求")
    return False


def _content_losses(tasks: list[DueItem], revised: list[DueItem]) -> list[str]:
    """复查时按原入口核实交付要求，不拼接两次快照。"""
    by_id = {t.content_id: t for t in revised}
    losses: list[str] = []
    for task in tasks:
        if task.content_id not in by_id:
            losses.append(f"{task.content_id} 缺少入口")
        else:
            _content_reduced(task, by_id[task.content_id], losses=losses)
    return losses


def _reduced_content_ids(tasks: list[DueItem], pending: dict[str, due.PendingContent]) -> set[str]:
    """在合并外部日期之前，只检查旧清单原本从正文取得的信息。"""
    return {
        task.content_id
        for task in tasks
        if task.content_id in pending and pending[task.content_id].reduced(task)
    }


def _verify_content(
    course: Course,
    result: ContentScan,
    tasks: list[DueItem],
    pending: dict[str, due.PendingContent],
    rows: list[columns.GradeColumn] | None,
    recheck: Callable[[Course], ContentScan] | None,
    console: Console,
) -> tuple[ContentScan, list[DueItem], int]:
    """旧任务、正文或带日期的评分列缺失时，只复查一次本课程，不猜测提交页地址。"""

    expected = {r.content_id for r in rows or [] if r.content_id and r.due_at}
    known = {t.content_id for t in tasks}
    native = {t.content_id for t in due_scan.native_tasks(tasks, course)}
    rechecks = 0
    if (
        not result.errors
        and recheck
        and (pending.keys() - known or expected - native or _reduced_content_ids(tasks, pending))
    ):
        console.log(f"[content] {course.code} 旧待办、正文或评分列对应入口不完整，复查本课程目录")
        rechecks = 1
        fresh = recheck(course)
        revised = _content_tasks(fresh, course)
        losses = _content_losses(tasks, revised)
        if fresh.errors or losses:
            # 两次快照不可拼接，复查有缺损时保留首轮预览。
            result.errors.extend(
                fresh.errors or [f"复查时部分作业入口或正文缺失（{'、'.join(losses)}）"]
            )
            result.retries += fresh.retries
        else:
            fresh.retries += result.retries
            result, tasks = fresh, revised
    if missing := pending.keys() - {t.content_id for t in tasks}:
        result.errors.append(
            f"上次未勾选的 Content 任务缺失（{', '.join(sorted(missing))}），请核实是否已撤下"
        )
    if lost := _reduced_content_ids(tasks, pending):
        result.errors.append(
            f"未勾选任务的 Content 正文缺少原有时间、交付步骤或要求（{', '.join(sorted(lost))}），"
            "请核实原文是否变更，确认后可用 --root 在新目录生成清单"
        )
    return result, tasks, rechecks


def _read_todos(
    reader: PageReader,
    course: Course,
    console: Console,
    expected: due.PendingTodos | None,
    observe_menu: Callable[[], None] | None = None,
) -> tuple[list[DueItem], str]:
    """复用单页重试预算。复查后等合并其他来源再判断旧任务是否真的缺失。"""
    preview: list[DueItem] = []

    def read(page, retrying: bool) -> list[DueItem]:
        nonlocal preview
        if observe_menu is not None and not retrying:
            items = scraper.scrape_due_items(page, course, console, observe_menu)
        else:
            items = scraper.scrape_due_items(page, course, console)
        if expected and (lost := read_coverage().missing_todos(items)):
            raise scraper.IncompleteDueError(
                f"复查时部分 To Do 任务或截止时刻缺失（{'、'.join(lost)}）", preview
            )
        if (
            not retrying
            and expected
            and (expected.missing(course.bb_id, items) or expected.recheck_source("todo", items))
        ):
            preview = items
            console.log(f"[due] {course.code or course.title} 缺少上次的待办，复查本课程 To Do")
            raise scraper.IncompleteDueError("未勾选的 To Do 任务缺失", items)
        return items

    try:
        return reader.read_attempt(read), ""
    except Exception as exc:
        if is_target_closed(exc):
            raise
        console.warn(f"[due] {course.code or course.title} To Do 抓取失败: {exc}")
        if isinstance(exc, scraper.IncompleteDueError):
            return preview or exc.items, exc.message
        return preview, f"读取失败（{type(exc).__name__}）"


@dataclass
class _HomeTodos:
    """只在本轮同步内复用 To Do 结果，课程菜单与 To Do 的重试、报错各自独立。"""

    console: Console
    pending: dict[str, due.PendingTodos]
    results: dict[str, tuple[list[DueItem], str, int]] = field(default_factory=dict)
    coverage: dict[str, ReadCoverage] = field(default_factory=dict)

    def read(
        self, page, course: Course, observe_menu: Callable[[], None]
    ) -> tuple[bool, content.HomeCheck | None]:
        cid = course.bb_id
        prior = self.results.get(cid)
        if prior and prior[1]:
            # 上次 To Do 已失败，不在菜单的重试中再给一次独立重试。
            return True, None
        coverage = self.coverage.setdefault(cid, ReadCoverage())
        coverage.todo_snapshot = None
        reader = PageReader(page, coverage=coverage, allow_retry=prior is None)
        items, error = _read_todos(
            reader, course, self.console, None if prior else self.pending.get(cid), observe_menu
        )
        if prior and error:
            items = prior[0]
        self.results[cid] = items, error, prior[2] if prior else reader.retries
        if error:
            # 只有 To Do 自己重新导航且未能确认页面时，菜单才需要从头打开。
            return not reader.retries, None
        if coverage.todo_snapshot is None:
            return True, None

        def confirm() -> bool:
            previous, problem, retries = self.results[cid]
            if problem:
                return True
            snapshot = coverage.todo_snapshot
            # 原页局部复核，不重新导航，沿用已见行、时刻和已尝试展开的分组。
            current, problem = _read_todos(
                PageReader(page, coverage=coverage, allow_retry=False),
                course,
                self.console,
                None,
                observe_menu,
            )
            self.results[cid] = previous if problem else current, problem, retries
            # 即使变化后恢复原值，重新稳定也会产生新快照，菜单要重新确认。
            return not problem and coverage.todo_snapshot is snapshot

        return True, confirm


def _read_grades(
    reader: PageReader, course: Course, expected: due.PendingTodos | None, console: Console
) -> tuple[list[tuple[str, DeadlineEvidence]], str]:
    """旧清单的成绩日期缺失时，复用当前页面的一次重试。复查失败仍保留首读预览。"""
    preview: list[tuple[str, DeadlineEvidence]] = []

    def read(page, retrying: bool) -> list[tuple[str, DeadlineEvidence]]:
        nonlocal preview
        rows = deadlines.read_grade_deadlines(page, course)
        if not retrying and expected and expected.recheck_grades(course, rows):
            preview = rows
            console.log(f"[due] {course.code} 缺少上次的成绩日期，复查 My Grades")
            raise TransientReadError("My Grades 日期缺失")
        return rows

    try:
        return reader.read_attempt(read), ""
    except Exception as exc:
        if is_target_closed(exc):
            raise
        return preview, f"My Grades 未读全（{type(exc).__name__}）"


def _course_notices(
    course: Course,
    console: Console,
    announcements: dict[str, list[dict[str, str]]] | None,
    check: _NoticeCheck | None,
    uncertain: tuple[str, ...],
) -> tuple[list[DueItem], bool]:
    """优先复用全局公告复核结果，区分本课空分组和公告源不可用。"""
    label = course.code or course.title
    if check is not None:
        if check.error:
            console.warn(f"[due] {label} {check.error}")
        return check.items, not check.error and not uncertain
    if announcements is None:
        return [], False
    try:
        if course.bb_id not in announcements:
            raise ValueError("缺少本课程的公告分组")
        entries = announcements[course.bb_id]
        return scraper.parse_announcement_due_items(entries, course), not uncertain
    except Exception as exc:
        if is_target_closed(exc):
            raise
        console.warn(f"[due] {label} 公告解析失败: {exc}")
        return [], False


def _collect_course_sources(
    reader: PageReader,
    course: Course,
    console: Console,
    *,
    home: _HomeTodos | None,
    expected: due.PendingTodos | None,
    announcements: dict[str, list[dict[str, str]]] | None,
    check: _NoticeCheck | None,
    uncertain: tuple[str, ...],
    result: ContentScan | None,
) -> due_scan.CourseSources:
    label = course.code or course.title
    if uncertain:
        console.warn(
            f"[due] {label} 有 {len(uncertain)} 条公告归属不明确，请核对：{'、'.join(uncertain)}"
        )
    if home and course.bb_id in home.results:
        todo_items, todo_error, reader.retries = home.results[course.bb_id]
    else:
        # 菜单导航失败或没有共同主页时，仍单独尝试读取 To Do。
        todo_items, todo_error = _read_todos(reader, course, console, expected)
    notices, announcement_ok = _course_notices(course, console, announcements, check, uncertain)
    if result is None:
        result = ContentScan(errors=["未取得课程内容扫描结果"])
    tasks = _content_tasks(result, course)
    console.log(f"[due] {label} 核对 My Grades 和原生作业详情 …")
    grade_rows, grades_error = _read_grades(reader, course, expected, console)
    if grades_error:
        console.warn(f"[due] {label} {grades_error}")

    return due_scan.CourseSources(
        course=course,
        todos=todo_items,
        announcements=notices,
        content=result,
        tasks=tasks,
        grades=grade_rows,
        todo_error=todo_error,
        grades_error=grades_error,
        announcement_ok=announcement_ok,
        announcement_error=check.error if check else "",
        ambiguous=uncertain,
        announcement_rechecks=check.rechecks if check else 0,
        changes=tuple(dict.fromkeys(check.changes)) if check else (),
    )


def _scan_course(
    reader: PageReader,
    sources: due_scan.CourseSources,
    console: Console,
    expected: due.PendingTodos | None,
    outstanding: dict[str, due.PendingContent],
    recheck: Callable[[Course], ContentScan] | None,
) -> tuple[list[DueItem], DueCoverage]:
    """先用评分列检查正文是否漏读，再合并证据、按需回读详情。"""
    rows, plan = due_scan.read_columns(reader, sources, outstanding)
    sources.content, sources.tasks, sources.content_rechecks = _verify_content(
        sources.course, sources.content, sources.tasks, outstanding, rows, recheck, console
    )
    return due_scan.resolve_course(reader, sources, rows, plan, expected, outstanding, console)


def _scan_due_items(
    page,
    courses: list[Course],
    console: Console,
    announcements: dict[str, list[dict[str, str]]] | None = None,
    *,
    content_scans: dict[str, ContentScan],
    pending: dict[str, dict[str, due.PendingContent]] | None = None,
    home: _HomeTodos | None = None,
    recheck: Callable[[Course], ContentScan] | None = None,
    ambiguous: dict[str, list[str]] | None = None,
    checks: dict[str, _NoticeCheck] | None = None,
) -> DueScan:
    """逐课程抓取 To Do，与已取得的公告和内容合并。缺少来源时不假定该来源为空。"""
    scan = DueScan()
    for course in courses:
        cid = course.bb_id
        reader = PageReader(page)
        expected = home.pending.get(cid) if home else None
        sources = _collect_course_sources(
            reader,
            course,
            console,
            home=home,
            expected=expected,
            announcements=announcements,
            check=(checks or {}).get(cid),
            uncertain=tuple((ambiguous or {}).get(cid, ())),
            result=content_scans.get(cid),
        )
        items, coverage = _scan_course(
            reader, sources, console, expected, (pending or {}).get(cid, {}), recheck
        )
        scan.items.extend(items)
        scan.coverage.append(coverage)
    scan.items = due.sort_due_items(scan.items)
    return scan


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


@dataclass
class _ScanInputs:
    """两个命令共享首轮公告和课程主页结果。正文复查不重置主页的读取预算。"""

    announcements: dict[str, list[dict[str, str]]] | None
    ambiguous: dict[str, list[str]]
    checks: dict[str, _NoticeCheck]
    home: _HomeTodos

    def writable_notices(self, cid: str) -> list[dict[str, str]] | None:
        """未取得公告、归属不确定或复核失败时，保护本课已保存的公告。"""
        if self.announcements is None or cid in self.ambiguous:
            return None
        if cid in self.checks and self.checks[cid].error:
            return None
        return self.announcements.get(cid)

    def defer_notices(self, cid: str) -> bool:
        """混合行可能已改由其他来源提供，须等本课覆盖完整后再写公告。"""
        prior = self.home.pending.get(cid)
        if prior is None:
            return False
        return any("announcement" in t.sources for t in prior.mixed.values()) or any(
            source == "announcement" for source, _ in prior.content_dates.values()
        )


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


def _prepare_scan(
    page: Page, courses: list[Course], options: SyncOptions | DueOptions
) -> _ScanInputs:
    console = options.console
    path = options.root / "due.md"
    ambiguous: dict[str, list[str]] = {}
    announcements = _load_announcements(page, courses, console, ambiguous)
    home = _HomeTodos(console, due.pending_todos(path))
    checks = _check_announcements(
        page, courses, console, announcements, ambiguous, path, home.pending
    )
    return _ScanInputs(announcements, ambiguous, checks, home)


def _finish_scan(
    page: Page,
    courses: list[Course],
    options: SyncOptions | DueOptions,
    inputs: _ScanInputs,
    scans: dict[str, ContentScan],
    recheck: Callable[[Course], ContentScan],
) -> DueScan:
    """按调用命令提供的复查策略补读漏项，始终复用本轮的课程内容。"""
    return _scan_due_items(
        page,
        courses,
        options.console,
        inputs.announcements,
        content_scans=scans,
        pending=due.pending_content_details(options.root / "due.md"),
        home=inputs.home,
        recheck=recheck,
        ambiguous=inputs.ambiguous,
        checks=inputs.checks,
    )


def _sync_courses(
    page: Page,
    courses: list[Course],
    options: SyncOptions,
    inputs: _ScanInputs,
    stats: SyncStats,
    downloads: downloader.DownloadSession,
) -> tuple[dict[str, ContentScan], dict[str, list[dict[str, str]]]]:
    """逐课处理首轮附件，返回内容快照及要等多来源核对后再写的公告。"""
    scans: dict[str, ContentScan] = {}
    deferred: dict[str, list[dict[str, str]]] = {}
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
    inputs: _ScanInputs,
    stats: SyncStats,
    downloads: downloader.DownloadSession,
) -> DueScan:
    """只有 run 会下载文件，并在核对后写入课程公告。"""
    scans, deferred = _sync_courses(page, courses, options, inputs, stats, downloads)

    def recheck(course: Course) -> ContentScan:
        fresh = _read_content(page, course, options.settings, options.console, collect_files=True)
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

    scan = _finish_scan(page, courses, options, inputs, scans, recheck)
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

    # ---- 浏览器：独立 profile，登录态跨次运行保留；跑完默认自动关闭 ----
    scope = launcher.browser_session(console, headed=options.headed, keep_open=options.keep_open)

    with (
        scope as session,
        sync_playwright() as p,
        launcher.connect(p, session) as (_pw_browser, ctx, page),
    ):
        console.debug(f"[browser] CDP 已接入 (UA: {ctx.browser.version if ctx.browser else '?'})")

        ensure_login(page, console, headed=options.headed)
        courses = _discover_courses(page, options)
        # 先核对所有目录，再开始写任何课程文件。
        _plan_course_dirs(courses, options.root, options.settings.course_dirs)
        inputs = _prepare_scan(page, courses, options)
        sync_output.print_plan(console, courses, options.root, options.dry_run)
        downloads = downloader.DownloadSession(page, ctx.request)
        scan = _sync_and_scan(page, courses, options, inputs, stats, downloads)

    # 浏览器由 browser_session 收尾：默认已关闭（--keep-open 则留在后台）
    sync_output.print_summary(console, stats, options.dry_run)
    _print_saved_files(console, stats.files)
    stats.due_file_status = _update_due_file(options, courses, scan, dry_run=options.dry_run)
    if scan.items or (
        stats.due_file_status.complete and not any(r.event_changes for r in scan.coverage)
    ):
        _print_due_details(console, scan.items)
    return stats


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
        sync_output.print_due_item(console, item, day)


def list_courses(options: SyncOptions) -> list[Course]:
    """仅列出课程（不下载），供 ``bb-sync course list`` 使用。"""
    console = options.console
    scope = launcher.browser_session(console, headed=options.headed, keep_open=options.keep_open)
    with (
        scope as session,
        sync_playwright() as p,
        launcher.connect(p, session) as (_pw_browser, _ctx, page),
    ):
        ensure_login(page, console, headed=options.headed)
        include = options.courses if options.courses else "all"
        courses = scraper.scrape_courses(page, include, console)
        _plan_course_dirs(courses, options.root, options.settings.course_dirs)
    return courses


def run_due(options: DueOptions) -> DueStats:
    """扫描 To Do、公告及课程正文，生成全局 ``due.md``。"""
    console = options.console
    settings = options.settings
    first_run = ensure_root_directory(options.root)
    if first_run:
        console.log(f"[info] 待办文件路径 {options.root / 'due.md'}")

    stats = DueStats(path=str(options.root / "due.md"))

    scope = launcher.browser_session(console, headed=options.headed, keep_open=options.keep_open)
    with (
        scope as session,
        sync_playwright() as p,
        launcher.connect(p, session) as (_pw_browser, _ctx, page),
    ):
        ensure_login(page, console, headed=options.headed)
        courses = _discover_courses(page, options)
        stats.courses = [course.code or course.title for course in courses]
        inputs = _prepare_scan(page, courses, options)
        content_scans = {
            course.bb_id: _read_content(
                page, course, settings, console, collect_files=False, on_home=inputs.home.read
            )
            for course in courses
        }
        scan = _finish_scan(
            page,
            courses,
            options,
            inputs,
            content_scans,
            recheck=lambda c: _read_content(page, c, settings, console, collect_files=False),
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
        _print_due_details(console, scan.items)
    return stats


def submit_assignment(options: SubmitOptions) -> submitter.SubmitResult:
    """上传并提交一次作业。

    复用 ``browser_session`` 的浏览器实例与 profile：登录态、代理、cookie 都跟
    ``bb-sync run`` 完全一致，不需要第二次登录。
    """
    console = options.console
    scope = launcher.browser_session(console, headed=options.headed, keep_open=options.keep_open)

    with (
        scope as session,
        sync_playwright() as p,
        launcher.connect(p, session) as (_pw_browser, _ctx, page),
    ):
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
    scope = launcher.browser_session(console, headed=options.headed, keep_open=options.keep_open)

    with (
        scope as session,
        sync_playwright() as p,
        launcher.connect(p, session) as (_pw_browser, _ctx, page),
    ):
        ensure_login(page, console, headed=options.headed)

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
