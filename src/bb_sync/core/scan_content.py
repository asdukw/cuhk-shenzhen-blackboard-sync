"""读取课程目录，比较正文和交付要求，必要时用完整的复查快照替换首读结果。"""

from __future__ import annotations

from collections.abc import Callable

from playwright.sync_api import Page

from bb_sync.blackboard import columns, content
from bb_sync.blackboard.models import ContentScan, Course, DueItem
from bb_sync.blackboard.retry import PAGE_READ_ERRORS
from bb_sync.browser.errors import is_target_closed
from bb_sync.core import content_tasks, due, due_scan
from bb_sync.core.config import Settings
from bb_sync.core.errors import NetworkError
from bb_sync.core.output import Console


def read_content(
    page: Page,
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
    except PAGE_READ_ERRORS as exc:
        if is_target_closed(exc):
            raise
        result = ContentScan(errors=[f"读取课程内容失败（{type(exc).__name__}）"])
    if result.retries:
        console.log(f"[content] {label} 菜单或目录重试 {result.retries} 次")
    console.log(f"[content] {label} 已读取 {result.pages} 页，{len(result.entries)} 个内容条目")
    return result


def collect_tasks(result: ContentScan, course: Course) -> list[DueItem]:
    try:
        return content_tasks.parse_content_tasks(result.entries, course)
    except NetworkError as exc:
        result.errors.append(f"作业要求解析失败（{type(exc).__name__}）")
        return []


def content_reduced(first: DueItem, revised: DueItem, *, losses: list[str] | None = None) -> bool:
    """同一轮两次目录读取之间，入口仍在也可能只加载了部分提交要求。"""

    def missing(reason: str) -> bool:
        if losses is not None:
            losses.append(f"{first.content_id} 缺少{reason}")
        return True

    before, after = first.content_snapshot, revised.content_snapshot
    if before and not after:
        return missing("正文记录")
    if before and after and (loss := content_tasks.content_step_loss(before, after)):
        return missing(loss)
    if (
        (first.due_window and not before and not revised.due_window)
        or (first.content_due_text and not revised.content_due_text)
        or content_tasks.missing_delivery(first.deliverables, revised)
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
            content_reduced(task, by_id[task.content_id], losses=losses)
    return losses


def _reduced_content_ids(tasks: list[DueItem], pending: dict[str, due.PendingContent]) -> set[str]:
    """在合并外部日期之前，只检查旧清单原本从正文取得的信息。"""
    return {
        task.content_id
        for task in tasks
        if task.content_id in pending and pending[task.content_id].reduced(task)
    }


def verify_content(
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
        revised = collect_tasks(fresh, course)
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
