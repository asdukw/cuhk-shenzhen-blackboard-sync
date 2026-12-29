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
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path, PurePosixPath

from bb_sync.blackboard import columns, content, deadlines, downloader, scraper, submitter
from bb_sync.blackboard import grades as grades_scraper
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
    FileItem,
    GradesStats,
    SavedFile,
    StaleCourse,
    StatusStats,
    SyncStats,
)
from bb_sync.blackboard.retry import PageReader, ReadCoverage, TransientReadError, read_coverage
from bb_sync.browser import launcher
from bb_sync.browser.errors import is_target_closed
from bb_sync.core import activity, course_dirs, due
from bb_sync.core import grades as grades_writer
from bb_sync.core import weights as weights_writer
from bb_sync.core.column_plan import ColumnPlan, plan_columns
from bb_sync.core.config import Settings
from bb_sync.core.content_tasks import content_step_loss, missing_delivery, parse_content_tasks
from bb_sync.core.course_dirs import folder_name
from bb_sync.core.deadline_time import SOURCE_NAMES, resolve_deadline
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
    coverage: list[DueCoverage] = field(default_factory=list)
    excluded_grades: dict[str, tuple[tuple[str, DeadlineEvidence], ...]] = field(
        default_factory=dict
    )

    @property
    def todo_failed(self) -> int:
        return sum(not row.todo_ok for row in self.coverage)

    @property
    def announcement_failed(self) -> int:
        return sum(not row.announcement_ok for row in self.coverage)

    @property
    def content_failed(self) -> int:
        return sum(bool(row.content_errors) for row in self.coverage)

    @property
    def incomplete(self) -> int:
        return sum(not row.complete for row in self.coverage)

    @property
    def all_failed(self) -> int:
        return sum(
            not row.todo_ok and not row.announcement_ok and bool(row.content_errors)
            for row in self.coverage
        )

    @property
    def both_failed(self) -> int:
        """原有两个来源均失败的课程数，和加入 Content 后的 all_failed 分开。"""
        return sum(not row.todo_ok and not row.announcement_ok for row in self.coverage)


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
    root: Path = Path(".")
    retired: list[str] = field(default_factory=list)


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
    root: Path = Path(".")
    course_dirs: dict[str, str] = field(default_factory=dict)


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
        course_dirs.claim(course_dir, course)

    if settings.announcements and announcements is not None:
        scraper.write_announcements(course, course_dir, announcements, options.dry_run, console)

    result = _read_content(page, course, settings, console, collect_files=True, on_home=on_home)
    _sync_files(course, course_dir, result.files, options, stats, downloads)
    return result


def _sync_files(
    course: Course,
    course_dir: Path,
    files: list[FileItem],
    options: SyncOptions,
    stats: SyncStats,
    downloads: downloader.DownloadSession,
) -> None:
    console = options.console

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

    if not options.dry_run:
        downloader.cleanup_stale_parts(course_dir)
    index = downloader.build_index(course_dir)
    label = course.code or course.title
    for item in uniq.values():
        try:
            status, name = downloads.download_item(item, course_dir, options.dry_run, index)
            if status == "downloaded":
                target = downloads.saved_path
                if target is None or not target.is_file():
                    raise NetworkError(f"未找到下载后的附件：{name}")
                _record_saved(stats, label, course_dir, item, target)
        except Exception as exc:  # 单个文件失败不中断整门课
            if is_target_closed(exc):
                raise
            stats.bump("failed")
            console.warn(f"    [{item.category}] 下载失败: {exc}")
            continue
        stats.bump(status)
        display_category = item.category
        if status == "exists":
            # 已有文件可能按自己的分类目录归档（如同名副本已在 assignments/）；
            # 日志按实际所在目录显示，避免出现 ``[lectures] assignments/...``。
            first = name.split("/", 1)[0]
            if first in priority:
                display_category = first
        _log_item(console, status, display_category, name)


def _record_saved(
    stats: SyncStats, course_label: str, course_dir: Path, item: FileItem, target: Path
) -> None:
    """分类取本轮来源，路径取下载器实际写入的文件，包括历史路径和冲突副本。"""
    stats.files.append(
        SavedFile(
            course=course_label,
            category=item.category,
            name=downloader.relative_path(target.resolve(), course_dir.resolve()),
            path=str(target.resolve()),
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
    page,
    courses: list[Course],
    console: Console,
    ambiguous: dict[str, list[str]] | None = None,
    *,
    recheck: bool = False,
    retired: Collection[str] = (),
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
        return scraper.group_announcement_entries(
            entries, courses, ambiguous=ambiguous, retired=retired
        )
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
    *,
    catalog: list[Course],
    retired: Collection[str],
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
    fresh = _load_announcements(page, catalog, console, uncertain, recheck=True, retired=retired)
    for course in courses:
        cid = course.bb_id
        if cid not in checks:
            continue
        check = checks[cid]
        # 存在歧义时，能明确归属的公告列表可能为空，不能走下方的空快照回退。
        if cid in uncertain:
            check.rechecks = 1
            ambiguous[cid] = uncertain[cid]
            continue
        if cid not in missing:
            # 复查拿到的是全局页。另一门课若有新增或更改，也须整课验证，不能只看触发者。
            # 未返回该课任何公告时，沿用该课已验证的首读，不能用空快照撤下它。
            if check.error or not fresh or cid not in fresh:
                continue
            if not fresh[cid] and groups[cid]:
                continue
            if fresh[cid] == groups[cid]:
                continue
        check.rechecks = 1
        if not fresh or cid not in fresh:
            check.error = check.error or "复查时未取得本课程公告，请核对"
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


def _native_tasks(items: list[DueItem], course: Course) -> list[DueItem]:
    return [
        t
        for t in items
        if t.provider == "blackboard" and t.content_id and t.course_id == course.bb_id
    ]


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

    def reduced(items: list[DueItem]) -> set[str]:
        return {
            t.content_id
            for t in items
            if t.content_id in pending and pending[t.content_id].reduced(t)
        }

    expected = {r.content_id for r in rows or [] if r.content_id and r.due_at}
    known = {t.content_id for t in tasks}
    native = {t.content_id for t in _native_tasks(tasks, course)}
    rechecks = 0
    if (
        not result.errors
        and recheck
        and (pending.keys() - known or expected - native or reduced(tasks))
    ):
        console.log(f"[content] {course.code} 旧待办、正文或评分列对应入口不完整，复查本课程目录")
        rechecks = 1
        fresh = recheck(course)
        revised = _content_tasks(fresh, course)
        by_id = {t.content_id: t for t in revised}
        losses: list[str] = []
        for task in tasks:
            if task.content_id not in by_id:
                losses.append(f"{task.content_id} 缺少入口")
            else:
                _content_reduced(task, by_id[task.content_id], losses=losses)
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
    if lost := reduced(tasks):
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
        excluded = rows.excluded if isinstance(rows, deadlines.GradeDeadlines) else ()
        if (
            not retrying
            and expected
            and expected.without_stale_grades(excluded).recheck_grades(course, rows)
        ):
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
        label = course.code or course.title
        reader = PageReader(page)
        announcement_items: list[DueItem] = []
        announcement_ok = False
        uncertain = tuple((ambiguous or {}).get(course.bb_id, ()))
        if uncertain:
            console.warn(
                f"[due] {label} 有 {len(uncertain)} 条公告归属不明确，请核对：{'、'.join(uncertain)}"
            )
        expected = home.pending.get(course.bb_id) if home else None
        if home and course.bb_id in home.results:
            todo_items, todo_error, reader.retries = home.results[course.bb_id]
        else:
            # 菜单导航失败或没有共同主页时，仍单独尝试读取 To Do。
            todo_items, todo_error = _read_todos(reader, course, console, expected)
        check = (checks or {}).get(course.bb_id)
        if check is not None:
            announcement_items = check.items
            announcement_ok = not check.error and not uncertain
            if check.error:
                console.warn(f"[due] {label} {check.error}")
        elif announcements is not None:
            try:
                if course.bb_id not in announcements:
                    raise ValueError("缺少本课程的公告分组")
                entries = announcements[course.bb_id]
                announcement_items = scraper.parse_announcement_due_items(entries, course)
                announcement_ok = not uncertain
            except Exception as exc:  # 公告解析失败不影响已读到的 To Do
                if is_target_closed(exc):
                    raise
                console.warn(f"[due] {label} 公告解析失败: {exc}")
        result = content_scans.get(course.bb_id)
        if result is None:
            result = ContentScan(errors=["未取得课程内容扫描结果"])
        tasks = _content_tasks(result, course)
        console.log(f"[due] {label} 核对 My Grades 和原生作业详情 …")
        grade_rows, grades_error = _read_grades(reader, course, expected, console)
        if grades_error:
            console.warn(f"[due] {label} {grades_error}")
        elif isinstance(grade_rows, deadlines.GradeDeadlines) and grade_rows.excluded:
            scan.excluded_grades[course.bb_id] = grade_rows.excluded
            if expected:
                expected = expected.without_stale_grades(grade_rows.excluded)

        plan = ColumnPlan()
        rows = None
        outstanding = (pending or {}).get(course.bb_id, {})
        # 首次快照可能丢了整组原生作业，仍按旧清单或 My Grades 的线索查询一次。
        missing_old = outstanding.keys() - {t.content_id for t in tasks}
        if (
            not (grades_error or result.errors)
            and not todo_error
            and announcement_ok
            and (_native_tasks(tasks, course) or missing_old or grade_rows)
        ):
            try:
                rows = columns.read_columns(page, course)
            except Exception as exc:
                if is_target_closed(exc):
                    raise
                reason = f"评分列不可用（{type(exc).__name__}），逐项读详情"
                plan = ColumnPlan(status="unavailable", notes=[reason])
        result, tasks, rechecks = _verify_content(
            course, result, tasks, outstanding, rows, recheck, console
        )
        for reason in result.errors:
            console.warn(f"[content] {label} {reason}")
        original = due.merge_due_items(todo_items, announcement_items, tasks)
        # 先按标题找候选，供评分列决定哪些入口需要读详情。归属待 ID 证据核实。
        items = due.merge_grade_deadlines(course, original, grade_rows)
        items = [resolve_deadline(item) for item in items]
        if rows is not None:
            plan = plan_columns(_native_tasks(items, course), rows, len(grade_rows))
            if result.errors:
                plan.ready.clear()
            # 旧清单的冲突须读原生详情复核，不能单靠评分列消除提示。
            for content_id, old in outstanding.items():
                if old.conflict and plan.ready.pop(content_id, None):
                    plan.notes.append(f"{content_id} 上次截止时间有冲突，重新核对详情")
        for note in plan.notes:
            console.log(f"[due] {label} {note}")
        detail_pages = detail_dates = 0
        detail_errors: list[str] = []
        details: dict[int, DeadlineEvidence] = {}
        unverified: set[str] = set()
        for index, item in enumerate(items):
            cid = item.content_id
            if (
                item.provider != "blackboard"
                or item.course_id != course.bb_id
                or not cid
                or cid in plan.ready
            ):
                continue
            try:
                detail = reader.read(deadlines.read_detail_deadline, course, cid)
                detail_pages += 1
                if detail:
                    details[index] = detail
                    detail_dates += int(detail.day is not None)
                # 入口原名也可能正是手工评分项的名字。两种按 ID 查证的途径
                # 都没有得到日期时，不能把成绩页的同名日期借给这个入口。
                if (
                    "grades" in item.sources
                    and cid not in plan.matched
                    and not (detail and detail.day)
                ):
                    unverified.add(cid)
            except Exception as exc:
                if is_target_closed(exc):
                    raise
                reason = f"{item.title}（{cid}）详情读取失败（{type(exc).__name__}）"
                detail_errors.append(reason)
                console.warn(f"[due] {label} {reason}")
        if unverified:
            items = due.merge_grade_deadlines(
                course, original, grade_rows, unverified_native=unverified
            )
        # 合并成绩只会在原列表末尾追加独立项。逐项保留详情，重复 ID 也不能借用另一页的结果。
        for index, item in enumerate(items):
            detail = details.get(index)
            stamp = (
                plan.matched.get(item.content_id)
                if item.provider == "blackboard" and item.course_id == course.bb_id
                else None
            )
            scan.items.append(resolve_deadline(item, *(e for e in (detail, stamp) if e)))
        if not todo_error and expected and (missing := expected.missing(course.bb_id, scan.items)):
            todo_error = (
                f"未勾选的 To Do 任务或日期缺失（{'、'.join(missing)}），"
                "请核实是否已撤下，确认后可在旧清单勾选再同步"
            )
            console.warn(f"[due] {label} {todo_error}")
        announcement_error = check.error if check else ""
        if expected:
            losses = expected.missing_mixed(course.bb_id, scan.items)
            for task in scan.items:
                if task.course_id != course.bb_id or task.content_id not in expected.content_dates:
                    continue
                origin, _ = expected.content_dates[task.content_id]
                prior = outstanding.get(task.content_id)
                if prior and not prior.reduced(task) and prior.reduced(task, merged=True):
                    losses.setdefault(origin, []).append(task.title)
            for source, titles in losses.items():
                message = (
                    f"多来源任务或截止依据缺失（{SOURCE_NAMES[source]}：{'、'.join(titles)}），"
                    "保留旧清单，确认已撤下后可勾选旧项再同步"
                )
                console.warn(f"[due] {label} {message}")
                if source == "announcement":
                    announcement_ok = False
                    announcement_error = announcement_error or message
                elif source == "grades":
                    grades_error = grades_error or message
                else:
                    todo_error = todo_error or message
        console.log(
            f"[due] {label} My Grades {len(grade_rows)} 条日期记录，评分列代替 {len(plan.ready)} 页，"
            f"详情 {detail_pages} 页，读到 {detail_dates} 个截止日期，单页重试 {reader.retries} 次"
        )
        scan.coverage.append(
            DueCoverage(
                course.bb_id,
                label,
                not todo_error,
                announcement_ok,
                result.pages,
                len(result.entries),
                tuple(result.errors),
                todo_error=todo_error,
                grades_error=grades_error,
                grade_dates=len(grade_rows),
                detail_pages=detail_pages,
                detail_dates=detail_dates,
                detail_errors=tuple(detail_errors),
                content_retries=result.retries,
                page_retries=reader.retries,
                columns_status=plan.status,
                columns_used=len(plan.ready),
                column_dates=plan.dates,
                column_notes=tuple(plan.notes),
                unmatched_columns=tuple(
                    {"column_id": col.column_id, "content_id": col.content_id, "due_at": col.raw}
                    for col in plan.unmatched
                ),
                ambiguous_announcements=uncertain,
                content_rechecks=rechecks,
                announcement_rechecks=check.rechecks if check else 0,
                announcement_error=announcement_error,
                event_changes=tuple(dict.fromkeys(check.changes)) if check else (),
            )
        )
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


def _course_scope(
    page, options: SyncOptions | DueOptions | CourseListOptions | StatusOptions | GradesOptions
) -> tuple[list[Course], list[Course], set[str]]:
    """列表一次返回全部课程。先确定目录与退役别名，再仅对指定课程读取详情。"""
    if isinstance(options, (SyncOptions, DueOptions)):
        settings = options.settings
        include = options.courses or settings.include
    else:
        settings = options
        include = options.courses
    catalog = scraper.scrape_courses(page, "all", options.console)
    course_dirs.assign(catalog, options.root or Path("."), settings.course_dirs)
    course_dirs.resolve_retired_aliases(catalog, settings.retired, options.console)
    selected = catalog
    missing: set[str] = set()
    if isinstance(include, list) and include:
        wanted = {code.upper() for code in include}
        selected = [c for c in catalog if c.code and c.code.upper() in wanted]
        missing = wanted - {c.code.upper() for c in selected}
    return selected, catalog, missing


def _due_courses(
    page, options: SyncOptions | DueOptions
) -> tuple[list[Course], list[Course], set[str]]:
    """先核对 BB 是否返回所有指定课程，再过滤已退役的课程。"""
    selected, catalog, missing = _course_scope(page, options)
    if not selected:
        raise NotFoundError(
            "未发现课程，未写入 due.md",
            "请核对登录状态与选课范围，或用 bb-sync course list 查看课程",
        )
    courses = _apply_retired_filter(
        selected,
        options.settings.retired,
        include_retired=options.include_retired,
        console=options.console,
    )
    return courses, catalog, missing


def _update_due_file(
    options: SyncOptions | DueOptions,
    courses: list[Course],
    scan: DueScan,
    *,
    missing: set[str],
    dry_run: bool = False,
    blocked: int = 0,
) -> DueFileStatus:
    """两个命令共用相同的保护条件，明确区分预览、跳过和真正的空清单。"""
    console = options.console
    path = options.root / "due.md"
    status = due.update_due_markdown(
        path,
        courses,
        scan.items,
        failed=scan.incomplete + len(missing) + blocked,
        dry_run=dry_run,
        excluded_grades=scan.excluded_grades,
        event_changes={
            row.course_id: row.event_changes for row in scan.coverage if row.event_changes
        },
    )
    if not status.complete:
        reasons = []
        if missing:
            reasons.append(f"未找到指定课程 {', '.join(sorted(missing))}")
        if blocked:
            reasons.append(f"{blocked} 门课目录冲突")
        if scan.todo_failed:
            reasons.append(f"{scan.todo_failed} 门课 To Do 抓取失败")
        if scan.announcement_failed:
            reasons.append(f"{scan.announcement_failed} 门课公告抓取失败")
        if scan.content_failed:
            reasons.append(f"{scan.content_failed} 门课 Content 扫描不完整")
        if grades_failed := sum(bool(row.grades_error) for row in scan.coverage):
            reasons.append(f"{grades_failed} 门课 My Grades 读取失败")
        if detail_failed := sum(len(row.detail_errors) for row in scan.coverage):
            reasons.append(f"{detail_failed} 个作业详情未读全")
        if unmatched := sum(len(row.unmatched_columns) for row in scan.coverage):
            reasons.append(f"{unmatched} 个带截止日期的评分列未匹配原生入口，请核对")
        if status == DueFileStatus.SKIPPED_SCOPE:
            if options.settings.retired and not options.include_retired:
                reasons.append(
                    "本次课程范围未覆盖原清单，请用 --include-retired 包含退役课程或用 --root 指定新目录"
                )
            else:
                reasons.append("本次课程范围未覆盖原清单，请恢复完整范围或用 --root 指定新目录")
        if not reasons:
            reasons.append(
                "写入前发现旧清单中有未勾选的 To Do、公告、Content 任务或正文缺失，请重新核对"
            )
        console.warn(
            f"[due] 待办扫描不完整（{'，'.join(reasons)}），未写入 {path}。"
            f"本次仅供预览，共读到 {len(scan.items)} 项，请核对 Blackboard。"
        )
    elif status == DueFileStatus.DRY_RUN:
        console.log(f"[due] 待办 {len(scan.items)} 项（dry-run，未写入 due.md）")
    else:
        result = f"已写入 {path}" if status == DueFileStatus.WRITTEN else f"{path} 内容未变，未重写"
        console.line(
            ("[due] ", STYLE_ACCENT), (f"发现 {len(scan.items)} 项待办，{result}", STYLE_TEXT)
        )
        if note := due.conflict_note(scan.items):
            console.line(("[due] ", STYLE_ACCENT), (note, STYLE_WARN))
    for row in scan.coverage:
        for change in row.event_changes:
            old = str(change.old_date or "原日期未注明")
            new = "已取消" if change.cancelled else str(change.new_date or "新日期待确认")
            console.warn(f"[due] {row.course} · {change.title} · {old} → {new}，请核对公告")
    for item in scan.items:
        if item.date_conflict:
            console.warn(f"[due] {item.course_label} {item.title} · {item.review_reasons[0]}")
    review = sum(item.needs_review for item in scan.items)
    if review:
        console.warn(f"[due] {review} 项待办需要核对，请查看原文和交付要求。")
    return status


def _update_activity(
    options: SyncOptions,
    courses: list[Course],
    scan: DueScan,
    downloads: Counter[str],
    download_failed: set[str],
    local_dates: dict[str, date | None],
    announcements: dict[str, list[dict[str, str]]] | None,
) -> list[StaleCourse]:
    """复用核对后的每课结果，未读全的来源不能把旧记录更新为空。"""
    by_course: dict[str, list[DueItem]] = {}
    for item in scan.items:
        by_course.setdefault(item.course_id, []).append(item)
    signals = [
        activity.CourseActivitySignal(
            course=course,
            downloaded=downloads[course.bb_id],
            download_failed=course.bb_id in download_failed,
            announcements=(
                announcements.get(course.bb_id)
                if announcements is not None and coverage.announcement_ok
                else None
            ),
            due_items=by_course.get(course.bb_id, []),
            due_complete=coverage.complete,
            local_material_date=local_dates[course.bb_id],
        )
        for course, coverage in zip(courses, scan.coverage, strict=True)
    ]
    updated, stale = activity.evaluate_courses(
        activity.load_activity_store(),
        signals,
        stale_days=options.settings.stale_days,
        retired=options.settings.retired,
    )
    if not options.dry_run:
        try:
            activity.save_activity_store(updated)
        except OSError as exc:
            options.console.warn(f"保存课程活跃度状态失败: {exc}")
    return stale


def run_sync(options: SyncOptions) -> SyncStats:
    """执行一次完整同步。"""
    console = options.console
    settings = options.settings

    first_run = ensure_root_directory(options.root)
    if first_run:
        console.log(f"[info] 首次运行：课程文件将下载到 {options.root}")
        console.log("       （永久修改：bb-sync config set root <目录>；临时指定：--root）")

    stats = SyncStats()

    with launcher.open_page(console, headed=options.headed, keep_open=options.keep_open) as page:
        ensure_login(page, console, headed=options.headed)
        courses, catalog, missing = _due_courses(page, options)

        writable = course_dirs.writable(courses, options.root, console, catalog=catalog)
        blocked = len(courses) - len(writable)
        courses = writable
        ambiguous: dict[str, list[str]] = {}
        announcements = _load_announcements(
            page, catalog, console, ambiguous, retired=settings.retired
        )
        home = _HomeTodos(console, due.pending_todos(options.root / "due.md"))
        checks = _check_announcements(
            page,
            courses,
            console,
            announcements,
            ambiguous,
            options.root / "due.md",
            home.pending,
            catalog=catalog,
            retired=settings.retired,
        )
        _print_plan(console, courses, options.root, options.dry_run)

        downloads = downloader.DownloadSession(page, page.request, console)
        downloaded: Counter[str] = Counter()
        download_failed: set[str] = set()
        local_dates: dict[str, date | None] = {}
        content_scans: dict[str, ContentScan] = {}
        deferred: dict[str, list[dict[str, str]]] = {}
        for course in courses:
            stats.courses.append(course.code or course.title)
            local_dates[course.bb_id] = activity.latest_course_material_date(
                options.root / course.slug
            )
            course_announcements = (
                None
                if announcements is None
                or course.bb_id in ambiguous
                or (course.bb_id in checks and checks[course.bb_id].error)
                else announcements.get(course.bb_id)
            )
            # 混合行可能已改由其他来源提供。等本课核对完成后再决定能否更新公告原文。
            prior = home.pending.get(course.bb_id)
            if (
                settings.announcements
                and course_announcements
                and prior
                and (
                    any("announcement" in t.sources for t in prior.mixed.values())
                    or any(source == "announcement" for source, _ in prior.content_dates.values())
                )
            ):
                deferred[course.bb_id] = course_announcements
                course_announcements = None
            before = stats.downloaded + stats.would_download
            failures = stats.failed
            content_scans[course.bb_id] = sync_course(
                page,
                course,
                options.root / course.slug,
                options,
                stats,
                downloads,
                course_announcements,
                on_home=home.read,
            )

            if stats.failed > failures:
                download_failed.add(course.bb_id)
            downloaded[course.bb_id] = stats.downloaded + stats.would_download - before

        def recheck(course: Course) -> ContentScan:
            fresh = _read_content(page, course, settings, console, collect_files=True)
            seen = {item.url for item in content_scans[course.bb_id].files}
            if extra := [item for item in fresh.files if item.url not in seen]:
                before = stats.downloaded + stats.would_download
                failures = stats.failed
                _sync_files(course, options.root / course.slug, extra, options, stats, downloads)
                if stats.failed > failures:
                    download_failed.add(course.bb_id)
                downloaded[course.bb_id] += stats.downloaded + stats.would_download - before
            return fresh

        scan = _scan_due_items(
            page,
            courses,
            console,
            announcements,
            content_scans=content_scans,
            pending=due.pending_content_details(options.root / "due.md"),
            home=home,
            recheck=recheck,
            ambiguous=ambiguous,
            checks=checks,
        )
        stats.due_coverage = scan.coverage
        stats.due_items = scan.items
        for course, coverage in zip(courses, scan.coverage, strict=True):
            if coverage.complete and (entries := deferred.get(course.bb_id)):
                scraper.write_announcements(
                    course, options.root / course.slug, entries, options.dry_run, console
                )

    stats.stale_courses = _update_activity(
        options, courses, scan, downloaded, download_failed, local_dates, announcements
    )
    _print_summary(console, stats, options.dry_run)
    _print_saved_files(console, stats.files)
    stats.due_file_status = _update_due_file(
        options, courses, scan, missing=missing, dry_run=options.dry_run, blocked=blocked
    )
    if scan.items or (
        stats.due_file_status.complete and not any(r.event_changes for r in scan.coverage)
    ):
        _print_due_details(console, scan.items)
    _print_stale_courses(console, stats.stale_courses, settings.stale_days)
    return stats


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
        due_date = due.display_date(item)
        if item.year_unverified:
            due_date += "（年份为推断）"
        if item.due_time:
            due_date += f" {item.due_time}"
        if item.date_conflict:
            due_date += "（时间冲突）"
        end = item.due_date or (item.due_window[1] if item.due_window else None)
        date_style = STYLE_TEXT if end else STYLE_MUTED
        if end is not None and end < day:
            due_date = f"{due_date}（{due.relative_due(item, day)}）"
            date_style = STYLE_ERROR  # 逾期 / 已考过：唯一需要马上去看的
        elif end == day:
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
            (" · VeriGuide" if item.provider == "veriguide" else "", STYLE_MUTED),
        )
        if item.content_due_text and item.content_due_text not in item.deliverables:
            console.log(f"      时间原文 · {item.content_due_text}")
        if item.needs_review:
            console.log(f"      待核对 · {'，'.join(item.review_reasons)}")
        for record in item.deadline_evidence:
            if (
                item.date_conflict
                or (record.source == "todo" and item.needs_review)
                or record.source
                in (
                    "detail",
                    "columns",
                    "grades",
                    "announcement",
                )
            ):
                console.log(f"      {SOURCE_NAMES[record.source]} · {record.display_text}")
        for requirement in (*item.deliverables, *item.requirements):
            console.log(f"      · {requirement}")
        if item.source_url:
            console.log(f"      来源 · {item.source_url}")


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
        courses, _, _ = _course_scope(page, options)
    return courses


def run_due(options: DueOptions) -> DueStats:
    """扫描 To Do、公告及课程正文，生成全局 ``due.md``。"""
    console = options.console
    settings = options.settings
    first_run = ensure_root_directory(options.root)
    if first_run:
        console.log(f"[info] 待办文件路径 {options.root / 'due.md'}")

    stats = DueStats(path=str(options.root / "due.md"))
    with launcher.open_page(console, headed=options.headed, keep_open=options.keep_open) as page:
        ensure_login(page, console, headed=options.headed)
        courses, catalog, missing = _due_courses(page, options)
        stats.courses = [course.code or course.title for course in courses]
        ambiguous: dict[str, list[str]] = {}
        announcements = _load_announcements(
            page, catalog, console, ambiguous, retired=settings.retired
        )
        home = _HomeTodos(console, due.pending_todos(options.root / "due.md"))
        checks = _check_announcements(
            page,
            courses,
            console,
            announcements,
            ambiguous,
            options.root / "due.md",
            home.pending,
            catalog=catalog,
            retired=settings.retired,
        )
        content_scans = {
            course.bb_id: _read_content(
                page, course, settings, console, collect_files=False, on_home=home.read
            )
            for course in courses
        }
        scan = _scan_due_items(
            page,
            courses,
            console,
            announcements,
            content_scans=content_scans,
            pending=due.pending_content_details(options.root / "due.md"),
            home=home,
            recheck=lambda c: _read_content(page, c, settings, console, collect_files=False),
            ambiguous=ambiguous,
            checks=checks,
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
    stats.due_file_status = _update_due_file(options, courses, scan, missing=missing)
    if scan.items:
        _print_due_details(console, scan.items)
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

        courses, _, _ = _course_scope(page, options)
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

        courses, catalog, _ = _course_scope(page, options)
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

        if options.write and root is not None:
            writable = course_dirs.writable(courses, root, console, catalog=catalog)
            stats.failed = len(courses) - len(writable)
            courses = writable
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
                target = root / course.slug / "grades.md"
                try:
                    with course_dirs.writing(target.parent, course):
                        grades_writer.write_grades_markdown(target, course_grades)
                except ConfigError as exc:
                    stats.failed += 1
                    console.warn(f"{label} 写入 grades.md 失败: {exc}")
                    continue
                except OSError as exc:
                    console.warn(f"{label} 写入 grades.md 失败: {exc}")
                else:
                    course_grades = replace(course_grades, path=str(target))
                    console.log(f"[grades] {label} 已写入 {target}")

            stats.courses.append(course_grades)

        if not stats.courses:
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
