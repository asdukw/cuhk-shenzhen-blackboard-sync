"""编排待办的各课来源。调用方决定复查目录时是否需要补下载附件。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from playwright.sync_api import Page

from bb_sync.blackboard import deadlines
from bb_sync.blackboard.models import ContentScan, Course, DeadlineEvidence, DueCoverage, DueItem
from bb_sync.blackboard.retry import PAGE_READ_ERRORS, PageReader, TransientReadError
from bb_sync.browser.errors import is_target_closed
from bb_sync.core import due, due_scan, scan_content, scan_home, scan_notices
from bb_sync.core.due_scan import DueScan
from bb_sync.core.errors import AuthError, UsageError
from bb_sync.core.output import Console


@dataclass
class ScanInputs:
    """两个命令共享首轮公告和课程主页结果。正文复查不重置主页的读取预算。"""

    home: scan_home.HomeTodos
    announcements: scan_notices.NoticeGroups | None = None
    ambiguous: dict[str, list[str]] = field(default_factory=dict)
    checks: dict[str, scan_notices.NoticeCheck] = field(default_factory=dict)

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


def prepare_scan(page: Page, courses: list[Course], console: Console, path: Path) -> ScanInputs:
    """首读和复查使用同一公告入口，主页读取预算只在这里初始化一次。"""
    ambiguous: dict[str, list[str]] = {}
    announcements = scan_notices.load_announcements(page, courses, console, ambiguous)
    home = scan_home.HomeTodos(console, due.pending_todos(path))
    checks = scan_notices.check_announcements(
        page, courses, console, announcements, ambiguous, path, home.pending
    )
    return ScanInputs(home=home, announcements=announcements, ambiguous=ambiguous, checks=checks)


def _read_grades(
    reader: PageReader, course: Course, expected: due.PendingTodos | None, console: Console
) -> tuple[list[tuple[str, DeadlineEvidence]], str]:
    """旧清单的成绩日期缺失时，复用当前页面的一次重试。复查失败仍保留首读预览。"""
    preview: list[tuple[str, DeadlineEvidence]] = []

    def read(page: Page, retrying: bool) -> list[tuple[str, DeadlineEvidence]]:
        nonlocal preview
        rows = deadlines.read_grade_deadlines(page, course)
        if not retrying and expected and expected.recheck_grades(course, rows):
            preview = rows
            console.log(f"[due] {course.code} 缺少上次的成绩日期，复查 My Grades")
            raise TransientReadError("My Grades 日期缺失")
        return rows

    try:
        return reader.read_attempt(read), ""
    except (*PAGE_READ_ERRORS, AuthError, UsageError) as exc:
        if is_target_closed(exc):
            raise
        return preview, f"My Grades 未读全（{type(exc).__name__}）"


def _collect_course_sources(
    reader: PageReader,
    course: Course,
    console: Console,
    inputs: ScanInputs,
    expected: due.PendingTodos | None,
    result: ContentScan | None,
) -> due_scan.CourseSources:
    label = course.code or course.title
    cid = course.bb_id
    check = inputs.checks.get(cid)
    uncertain = tuple(inputs.ambiguous.get(cid, ()))
    if uncertain:
        console.warn(
            f"[due] {label} 有 {len(uncertain)} 条公告归属不明确，请核对：{'、'.join(uncertain)}"
        )
    if cid in inputs.home.results:
        todo_items, todo_error, reader.retries = inputs.home.results[cid]
    else:
        # 菜单导航失败或没有共同主页时，仍单独尝试读取 To Do。
        todo_items, todo_error = scan_home.read_todos(reader, course, console, expected)
    notices, announcement_ok = scan_notices.course_notices(
        course, console, inputs.announcements, check, uncertain
    )
    if result is None:
        result = ContentScan(errors=["未取得课程内容扫描结果"])
    tasks = scan_content.collect_tasks(result, course)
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
    sources.content, sources.tasks, sources.content_rechecks = scan_content.verify_content(
        sources.course, sources.content, sources.tasks, outstanding, rows, recheck, console
    )
    return due_scan.resolve_course(reader, sources, rows, plan, expected, outstanding, console)


def scan_due_items(
    page: Page,
    courses: list[Course],
    console: Console,
    inputs: ScanInputs,
    *,
    content_scans: dict[str, ContentScan],
    pending: dict[str, dict[str, due.PendingContent]] | None = None,
    recheck: Callable[[Course], ContentScan] | None = None,
) -> DueScan:
    """按输入顺序记录每门课的覆盖情况，待所有课程核对完毕再统一排序条目。"""
    scan = DueScan()
    for course in courses:
        cid = course.bb_id
        reader = PageReader(page)
        expected = inputs.home.pending.get(cid)
        sources = _collect_course_sources(
            reader, course, console, inputs, expected, content_scans.get(cid)
        )
        items, coverage = _scan_course(
            reader, sources, console, expected, (pending or {}).get(cid, {}), recheck
        )
        scan.items.extend(items)
        scan.coverage.append(coverage)
    scan.items = due.sort_due_items(scan.items)
    return scan
