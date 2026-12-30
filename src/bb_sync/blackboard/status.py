"""只读查询课程作业提交状态。

数据源分工：

- ``My Grades`` 提供作业清单、截止日期、最后活动时间、状态与成绩；
- 课程内容区提供作业提交页的 ``content_id``；
- 已经提交过的作业，再打开提交页会直接进入 ``Review Submission History``，
  从那里补上回执时间与文件名。

整个流程只做 ``goto`` 和读取 DOM，不点击提交、不上传文件。
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import replace

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard import content, submitter
from bb_sync.blackboard.models import BASE, AssignmentLink, Course, SubmissionItem
from bb_sync.blackboard.page_state import CONTENT_SETTLE_MS
from bb_sync.blackboard.retry import PAGE_READ_ERRORS
from bb_sync.browser.errors import is_target_closed
from bb_sync.core import status as status_core
from bb_sync.core.errors import AuthError, NetworkError
from bb_sync.core.output import Console
from bb_sync.core.timeouts import NAVIGATION_MS, NAVIGATION_SLOW_MS, POLL_INTERVAL_MS

GRADEBOOK_PATH = "/webapps/gradebook/do/student/viewGrades"

_GRADE_ROWS_TIMEOUT_MS = 8_000
_FILTER_SETTLE_MS = 1_200
_GRADE_COUNT_ATTEMPTS = 12
_RECEIPT_SETTLE_MS = 600

#: Blackboard 内部 ID 形如 ``_691169_1``
_ID_RE = re.compile(r"content_id=(_[0-9A-Za-z]+_1)")

_GRADE_ROW_JS = """
els => els.map(row => {
  const titleEl = row.querySelector(".cell.gradable span[id^='_'], .cell.gradable a");
  const dueEl = row.querySelector(".cell.gradable .activityType");
  const lastEl = row.querySelector(".cell.activity .lastActivityDate");
  const statusEl = row.querySelector(".cell.activity .activityType");
  const statusImg = row.querySelector(".cell.gradeStatus img");
  const gradeEl = row.querySelector(".cell.grade .grade");
  const pointsEl = row.querySelector(".cell.grade .pointsPossible");
  return {
    title: (titleEl?.innerText || "").trim(),
    due_text: (dueEl?.innerText || "").trim(),
    last_activity: (lastEl?.innerText || "").trim(),
    status_text: (statusEl?.innerText || "").trim(),
    status_alt: (statusImg?.getAttribute("alt") || "").trim(),
    grade: (gradeEl?.innerText || "").trim(),
    points_possible: (pointsEl?.innerText || "").trim(),
    row_class: row.className || ""
  };
}).filter(x => x.title)
"""

_ANCHOR_JS = """
els => els.map(e => ({
  text: (e.innerText || e.textContent || "").trim(),
  title: (e.getAttribute("title") || "").trim(),
  href: e.href || "",
  cls: typeof e.className === "string" ? e.className : ""
}))
"""


def _check_login(page: Page) -> None:
    """命令跑到一半登录态失效时，给出可操作的错误。"""
    url = page.url.lower()
    if "adfs" in url or "/webapps/login" in url:
        raise AuthError(
            "读取提交状态时被退回登录页",
            "登录态已失效；重跑一次让 bb-sync 重新登录（必要时加 --headed）",
        )


def _read_rows(page: Page, selector: str, script: str) -> list[dict[str, str]]:
    """成绩行及链接脚本均返回文本字段。损坏的响应不能充当已确认的空列表。"""
    rows = page.eval_on_selector_all(selector, script)
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not all(isinstance(v, str) for v in row.values())
        for row in rows
    ):
        raise NetworkError("提交状态页面返回格式异常")
    return rows


def scrape_grade_rows(page: Page, course: Course, console: Console) -> list[SubmissionItem]:
    """读取一门课的 My Grades 表格。"""
    url = f"{BASE}{GRADEBOOK_PATH}?course_id={course.bb_id}"
    resp = page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_SLOW_MS)
    _check_login(page)
    if resp and resp.status >= 400:
        raise NetworkError(f"My Grades 返回 HTTP {resp.status}")

    with contextlib.suppress(PWTimeout):
        page.wait_for_selector(".sortable_item_row, .gradeTableNew", timeout=_GRADE_ROWS_TIMEOUT_MS)
    # 站点可能记住上次的 Graded / Upcoming 过滤；先切回 All，再等表格分批渲染完。
    try:
        page.evaluate(
            "() => { if (window.mygrades && mygrades.filter) mygrades.filter('A', true); }"
        )
    except PAGE_READ_ERRORS as exc:
        if is_target_closed(exc):
            raise
    page.wait_for_timeout(_FILTER_SETTLE_MS)
    last_count = -1
    stable = 0
    for _ in range(_GRADE_COUNT_ATTEMPTS):
        count = page.locator(".sortable_item_row").count()
        stable = stable + 1 if count == last_count else 0
        last_count = count
        if count and stable >= 2:
            break
        page.wait_for_timeout(POLL_INTERVAL_MS)
    raw = _read_rows(page, ".sortable_item_row", _GRADE_ROW_JS)
    items = status_core.parse_grade_rows(raw, course)
    console.debug(f"[status] {course.code or course.title}: {len(items)} 行")
    return items


def _collect_area_links(
    page: Page,
    url: str,
    depth: int,
    max_depth: int,
    visited: set[str],
    links: list[AssignmentLink],
    seen: set[str],
    *,
    menu_ids: set[str] | None = None,
) -> None:
    """递归收集一个内容区（含子文件夹）里的作业提交入口。"""
    if depth > max_depth or url in visited:
        return
    visited.add(url)
    try:
        resp = page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_MS)
        _check_login(page)
        if resp and resp.status >= 400:
            return
        page.wait_for_timeout(CONTENT_SETTLE_MS)
    except PAGE_READ_ERRORS as exc:
        if is_target_closed(exc):
            raise
        return

    anchors = _read_rows(page, "a[href*='uploadAssignment']", _ANCHOR_JS)
    for anchor in anchors:
        href = str(anchor.get("href") or "")
        match = _ID_RE.search(href)
        if not match:
            continue
        content_id = match.group(1)
        if content_id in seen:
            continue
        title = (
            str(anchor.get("text") or "").strip()
            or str(anchor.get("title") or "").strip()
            or content_id
        )
        seen.add(content_id)
        links.append(AssignmentLink(title=title, url=href, content_id=content_id))

    if depth >= max_depth:
        return
    subs = _read_rows(page, "a[href*='listContent.jsp']", _ANCHOR_JS)
    for sub in subs:
        sub_url = str(sub.get("href") or "")
        if not sub_url:
            continue
        match = _ID_RE.search(sub_url)
        if match and menu_ids and match.group(1) in menu_ids:
            continue
        _collect_area_links(
            page,
            sub_url,
            depth + 1,
            max_depth,
            visited,
            links,
            seen,
            menu_ids=menu_ids,
        )


def scrape_assignment_links(
    page: Page, course: Course, console: Console, *, max_depth: int = 2
) -> list[AssignmentLink]:
    """收集课程内容区里的全部作业提交入口。"""
    try:
        menu = content.collect_menu_links(page, course)
    except PAGE_READ_ERRORS as exc:  # 内容区结构变化不应该让整条 status 失败
        if is_target_closed(exc):
            raise
        console.debug(f"[status] {course.code or course.title}: 读取内容区失败: {exc}")
        return []

    links: list[AssignmentLink] = []
    seen: set[str] = set()
    visited: set[str] = set()
    menu_ids = {match.group(1) for url, _ in menu if (match := _ID_RE.search(url))}
    for area_url, _area_name in menu:
        _collect_area_links(
            page,
            area_url,
            1,
            max_depth,
            visited,
            links,
            seen,
            menu_ids=menu_ids,
        )
    console.debug(f"[status] {course.code or course.title}: {len(links)} 个作业入口")
    return links


def enrich_receipt(
    page: Page,
    course: Course,
    item: SubmissionItem,
    link: AssignmentLink,
    console: Console,
) -> SubmissionItem:
    """打开提交页，补上已有提交的回执时间与文件名。"""
    target = submitter.build_target(course.bb_id, link.content_id)
    try:
        page.goto(target.upload_url, wait_until="domcontentloaded", timeout=NAVIGATION_SLOW_MS)
        _check_login(page)
        page.wait_for_timeout(_RECEIPT_SETTLE_MS)
    except PWTimeout:
        return replace(item, content_id=link.content_id)

    when = submitter.existing_submission(page)
    if when is None:
        return replace(item, content_id=link.content_id)

    anchors = _read_rows(page, "a", _ANCHOR_JS)
    files = status_core.parse_submission_files(anchors)
    console.debug(
        f"[status] {course.code or course.title} / {item.title}: 回执 {when}，{len(files)} 个文件"
    )
    next_status = item.status
    if next_status in {"upcoming", "unknown"}:
        next_status = "submitted"
    return replace(
        item,
        status=next_status,
        content_id=link.content_id,
        submitted_at=when,
        files=files or item.files,
    )


def scrape_course_status(page: Page, course: Course, console: Console) -> list[SubmissionItem]:
    """读取一门课的作业状态，并按需补上提交回执。"""
    items = scrape_grade_rows(page, course, console)
    if not items:
        return []
    links = scrape_assignment_links(page, course, console)
    enriched: list[SubmissionItem] = []
    for item in items:
        link = status_core.match_assignment_link(item.title, links)
        if link is None:
            enriched.append(item)
            continue
        if status_core.needs_receipt(item):
            try:
                enriched.append(enrich_receipt(page, course, item, link, console))
            except PAGE_READ_ERRORS as exc:
                if is_target_closed(exc):
                    raise
                console.debug(
                    f"[status] {course.code or course.title} / {item.title}: 读取回执失败: {exc}"
                )
                enriched.append(replace(item, content_id=link.content_id))
        else:
            enriched.append(replace(item, content_id=link.content_id))
    return enriched


__all__ = [
    "GRADEBOOK_PATH",
    "enrich_receipt",
    "scrape_assignment_links",
    "scrape_course_status",
    "scrape_grade_rows",
]
