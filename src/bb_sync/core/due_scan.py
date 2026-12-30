"""逐课核对评分列、原生详情及历史清单。所有来源合并完成后再生成覆盖统计。"""

from __future__ import annotations

from dataclasses import dataclass, field

from bb_sync.blackboard import columns, deadlines
from bb_sync.blackboard.models import (
    ContentScan,
    Course,
    DeadlineEvidence,
    DueCoverage,
    DueItem,
    EventChange,
)
from bb_sync.blackboard.retry import PAGE_READ_ERRORS, PageReader
from bb_sync.browser.errors import is_target_closed
from bb_sync.core import due
from bb_sync.core.column_plan import ColumnPlan, plan_columns
from bb_sync.core.deadline_time import SOURCE_NAMES, resolve_deadline
from bb_sync.core.errors import AuthError, UsageError
from bb_sync.core.output import Console


@dataclass
class DueScan:
    """一次全课程待办扫描的结果与失败统计。"""

    items: list[DueItem] = field(default_factory=list)
    coverage: list[DueCoverage] = field(default_factory=list)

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


@dataclass(kw_only=True)
class CourseSources:
    """一门课的独立快照。空列表只有在相应来源读取成功时才表示没有待办。"""

    course: Course
    todos: list[DueItem]
    announcements: list[DueItem]
    content: ContentScan
    tasks: list[DueItem]
    grades: list[tuple[str, DeadlineEvidence]]
    todo_error: str
    grades_error: str
    announcement_ok: bool
    announcement_error: str
    ambiguous: tuple[str, ...]
    announcement_rechecks: int
    changes: tuple[EventChange, ...]
    content_rechecks: int = 0

    @property
    def label(self) -> str:
        return self.course.code or self.course.title


@dataclass
class _Details:
    """按条目位置保留详情。重复的内容 ID 不能共享同一页证据。"""

    records: dict[int, DeadlineEvidence] = field(default_factory=dict)
    unverified: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)
    pages: int = 0
    dates: int = 0


def native_tasks(items: list[DueItem], course: Course) -> list[DueItem]:
    return [
        t
        for t in items
        if t.provider == "blackboard" and t.content_id and t.course_id == course.bb_id
    ]


def read_columns(
    reader: PageReader, sources: CourseSources, outstanding: dict[str, due.PendingContent]
) -> tuple[list[columns.GradeColumn] | None, ColumnPlan]:
    """复查正文前读取评分列。缺少来源时跳过，接口失败时仍可回读详情。"""
    if (
        sources.grades_error
        or sources.content.errors
        or sources.todo_error
        or not sources.announcement_ok
    ):
        return None, ColumnPlan()
    # 首次快照可能丢了整组原生作业，仍按旧清单或 My Grades 的线索查询一次。
    missing_old = outstanding.keys() - {t.content_id for t in sources.tasks}
    if not (native_tasks(sources.tasks, sources.course) or missing_old or sources.grades):
        return None, ColumnPlan()
    try:
        return columns.read_columns(reader.page, sources.course), ColumnPlan()
    except (*PAGE_READ_ERRORS, UsageError) as exc:
        if is_target_closed(exc):
            raise
        reason = f"评分列不可用（{type(exc).__name__}），逐项读详情"
        return None, ColumnPlan(status="unavailable", notes=[reason])


def _read_details(
    reader: PageReader, course: Course, items: list[DueItem], plan: ColumnPlan, console: Console
) -> _Details:
    details = _Details()
    label = course.code or course.title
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
            details.pages += 1
            if detail:
                details.records[index] = detail
                details.dates += int(detail.day is not None)
            # 入口原名也可能正是手工评分项的名字。两种按 ID 查证的途径
            # 都没有得到日期时，不能把成绩页的同名日期借给这个入口。
            if "grades" in item.sources and cid not in plan.matched and not (detail and detail.day):
                details.unverified.add(cid)
        except (*PAGE_READ_ERRORS, AuthError, UsageError) as exc:
            if is_target_closed(exc):
                raise
            reason = f"{item.title}（{cid}）详情读取失败（{type(exc).__name__}）"
            details.errors.append(reason)
            console.warn(f"[due] {label} {reason}")
    return details


def _apply_details(
    sources: CourseSources,
    items: list[DueItem],
    original: list[DueItem],
    plan: ColumnPlan,
    details: _Details,
) -> list[DueItem]:
    """未核实的入口需从初次合并重新计算，防止同名独立评分日期留在该入口上。"""
    course = sources.course
    if details.unverified:
        items = due.merge_grade_deadlines(
            course, original, sources.grades, unverified_native=details.unverified
        )
    resolved: list[DueItem] = []
    # 合并成绩只会在原列表末尾追加独立项。逐项保留详情，重复 ID 也不能借用另一页的结果。
    for index, item in enumerate(items):
        detail = details.records.get(index)
        stamp = (
            plan.matched.get(item.content_id)
            if item.provider == "blackboard" and item.course_id == course.bb_id
            else None
        )
        resolved.append(resolve_deadline(item, *(e for e in (detail, stamp) if e)))
    return resolved


def _check_history(
    sources: CourseSources,
    items: list[DueItem],
    expected: due.PendingTodos | None,
    outstanding: dict[str, due.PendingContent],
    console: Console,
) -> None:
    """核对本课程原任务及多来源依据。各来源只保留首条错误。"""
    if expected is None:
        return
    course = sources.course
    label = sources.label
    if not sources.todo_error and (missing := expected.missing(course.bb_id, items)):
        sources.todo_error = (
            f"未勾选的 To Do 任务或日期缺失（{'、'.join(missing)}），"
            "请核实是否已撤下，确认后可在旧清单勾选再同步"
        )
        console.warn(f"[due] {label} {sources.todo_error}")
    losses = expected.missing_mixed(course.bb_id, items)
    for task in items:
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
            sources.announcement_ok = False
            sources.announcement_error = sources.announcement_error or message
        elif source == "grades":
            sources.grades_error = sources.grades_error or message
        else:
            sources.todo_error = sources.todo_error or message


def _coverage(
    sources: CourseSources, plan: ColumnPlan, details: _Details, page_retries: int
) -> DueCoverage:
    result = sources.content
    return DueCoverage(
        course_id=sources.course.bb_id,
        course=sources.label,
        todo_ok=not sources.todo_error,
        announcement_ok=sources.announcement_ok,
        content_pages=result.pages,
        content_entries=len(result.entries),
        content_errors=tuple(result.errors),
        todo_error=sources.todo_error,
        grades_error=sources.grades_error,
        grade_dates=len(sources.grades),
        detail_pages=details.pages,
        detail_dates=details.dates,
        detail_errors=tuple(details.errors),
        content_retries=result.retries,
        page_retries=page_retries,
        columns_status=plan.status,
        columns_used=len(plan.ready),
        column_dates=plan.dates,
        column_notes=tuple(plan.notes),
        unmatched_columns=tuple(
            {"column_id": col.column_id, "content_id": col.content_id, "due_at": col.raw}
            for col in plan.unmatched
        ),
        ambiguous_announcements=sources.ambiguous,
        content_rechecks=sources.content_rechecks,
        announcement_rechecks=sources.announcement_rechecks,
        announcement_error=sources.announcement_error,
        event_changes=sources.changes,
    )


def resolve_course(
    reader: PageReader,
    sources: CourseSources,
    rows: list[columns.GradeColumn] | None,
    plan: ColumnPlan,
    expected: due.PendingTodos | None,
    outstanding: dict[str, due.PendingContent],
    console: Console,
) -> tuple[list[DueItem], DueCoverage]:
    """正文复查后再按评分列决定需要读取的原生详情，最后检查整门课的覆盖情况。"""
    course = sources.course
    label = sources.label
    for reason in sources.content.errors:
        console.warn(f"[content] {label} {reason}")
    original = due.merge_due_items(sources.todos, sources.announcements, sources.tasks)
    # 先按标题找候选，供评分列决定哪些入口需要读详情。归属待 ID 证据核实。
    items = due.merge_grade_deadlines(course, original, sources.grades)
    items = [resolve_deadline(item) for item in items]
    if rows is not None:
        plan = plan_columns(native_tasks(items, course), rows, len(sources.grades))
        if sources.content.errors:
            plan.ready.clear()
        # 旧清单的冲突须读原生详情复核，不能单靠评分列消除提示。
        for content_id, old in outstanding.items():
            if old.conflict and plan.ready.pop(content_id, None):
                plan.notes.append(f"{content_id} 上次截止时间有冲突，重新核对详情")
    for note in plan.notes:
        console.log(f"[due] {label} {note}")
    details = _read_details(reader, course, items, plan, console)
    resolved = _apply_details(sources, items, original, plan, details)
    _check_history(sources, resolved, expected, outstanding, console)
    console.log(
        f"[due] {label} My Grades {len(sources.grades)} 条日期记录，评分列代替 {len(plan.ready)} 页，"
        f"详情 {details.pages} 页，读到 {details.dates} 个截止日期，单页重试 {reader.retries} 次"
    )
    return resolved, _coverage(sources, plan, details, reader.retries)
