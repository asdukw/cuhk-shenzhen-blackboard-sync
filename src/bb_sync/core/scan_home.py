"""共享课程主页的 To Do 读取、重试预算与菜单确认。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from playwright.sync_api import Page

from bb_sync.blackboard import content, scraper
from bb_sync.blackboard.models import Course, DueItem
from bb_sync.blackboard.retry import PAGE_READ_ERRORS, PageReader, ReadCoverage, read_coverage
from bb_sync.browser.errors import is_target_closed
from bb_sync.core import due
from bb_sync.core.output import Console


def read_todos(
    reader: PageReader,
    course: Course,
    console: Console,
    expected: due.PendingTodos | None,
    observe_menu: Callable[[], None] | None = None,
) -> tuple[list[DueItem], str]:
    """复用单页重试预算。复查后等合并其他来源再判断旧任务是否真的缺失。"""
    preview: list[DueItem] = []

    def read(page: Page, retrying: bool) -> list[DueItem]:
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
    except PAGE_READ_ERRORS as exc:
        if is_target_closed(exc):
            raise
        console.warn(f"[due] {course.code or course.title} To Do 抓取失败: {exc}")
        if isinstance(exc, scraper.IncompleteDueError):
            return preview or exc.items, exc.message
        return preview, f"读取失败（{type(exc).__name__}）"


@dataclass
class HomeTodos:
    """只在本轮同步内复用 To Do 结果，课程菜单与 To Do 的重试、报错各自独立。"""

    console: Console
    pending: dict[str, due.PendingTodos]
    results: dict[str, tuple[list[DueItem], str, int]] = field(default_factory=dict)
    coverage: dict[str, ReadCoverage] = field(default_factory=dict)

    def read(
        self, page: Page, course: Course, observe_menu: Callable[[], None]
    ) -> tuple[bool, content.HomeCheck | None]:
        cid = course.bb_id
        prior = self.results.get(cid)
        if prior and prior[1]:
            # 上次 To Do 已失败，不在菜单的重试中再给一次独立重试。
            return True, None
        coverage = self.coverage.setdefault(cid, ReadCoverage())
        coverage.todo_snapshot = None
        reader = PageReader(page, coverage=coverage, allow_retry=prior is None)
        items, error = read_todos(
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
            current, problem = read_todos(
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
