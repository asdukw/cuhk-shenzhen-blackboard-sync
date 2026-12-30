"""仅从 My Grades 和原生作业详情的截止栏读取日期，不查询成绩或回执。"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, Route

from bb_sync.blackboard import status, submitter
from bb_sync.blackboard.content_text import parse_due_date
from bb_sync.blackboard.models import BASE, Course, DeadlineEvidence
from bb_sync.blackboard.page_state import checked_text_pairs, wait_for_content
from bb_sync.blackboard.retry import http_error, read_coverage, stable_view
from bb_sync.core.deadline_time import extract_time, extract_times
from bb_sync.core.due_identity import grade_title_keys
from bb_sync.core.errors import AuthError, NetworkError, UsageError
from bb_sync.core.timeouts import NAVIGATION_MS

_DEADLINE_READY_MS = 5_000
_GRADE_SNAPSHOT_ATTEMPTS = 10

# 按行限制在作业名称这一格。相邻的最后活动时间和成绩都不是截止时间。
_GRADES = r"""() => {
    const table = document.querySelector('#contentPanel') || document.querySelector('.gradeTableNew');
    if (!table) return null;
    const busy = table.closest('[aria-busy=true]') || table.querySelector('[aria-busy=true]');
    // 仅识别明确选中的筛选按钮；不调用站点的筛选函数或改写用户设置。
    for (const el of document.querySelectorAll("[onclick*='mygrades.filter'], [href*='mygrades.filter']")) {
        const active = '[aria-selected=true], [aria-pressed=true], [aria-current=page], .active, .selected';
        if (!el.matches(active) && !el.closest('li')?.matches(active)) continue;
        const action = (el.getAttribute('onclick') || '') + ' ' + (el.getAttribute('href') || '');
        const code = action.match(/\bmygrades\.filter\(\s*['"]([A-Z])['"]/i)?.[1];
        if (code && code.toUpperCase() !== 'A') return null;
    }
    const rows = [...table.querySelectorAll('.sortable_item_row')];
    const empty = [...table.querySelectorAll('.noItems')].some(el => el.getClientRects().length);
    if (!rows.length) return !busy && empty ? [] : null;
    const partial = busy || empty || rows.some((row, i) =>
        row.querySelectorAll('.cell.gradable').length !== 1 ||
        (row.hasAttribute('aria-setsize') && Number(row.getAttribute('aria-setsize')) !== rows.length) ||
        (row.hasAttribute('aria-posinset') && Number(row.getAttribute('aria-posinset')) !== i + 1)
    );
    const text = n => (n?.textContent || '').trim().replace(/\s+/g, ' ');
    const data = rows.filter(row => row.querySelectorAll('.cell.gradable').length === 1).map(row => {
        const cell = row.querySelector('.cell.gradable');
        const activity = text(cell.querySelector('.activityType'));
        const title = text(cell.querySelector("span[id^='_'], a"));
        // 汇总行可能只有纯文本标题。
        return [title || (activity ? '' : text(cell)), activity];
    });
    return partial ? {partial: data} : data;
}"""

# 详情常默认折叠，innerText 读不到子项。只读 Due Date 相邻的值，不展开或操作表单。
_DETAIL = r"""() => {
    const root = document.querySelector('#assignmentInfo, #assignmentInformation, #stepcontent1 #metadata');
    if (!root) return null;
    const busy = root.closest('[aria-busy=true]') || root.querySelector('[aria-busy=true]');
    const headers = [...root.querySelectorAll('h3, dt, .metaSection .metaLabel')];
    const paired = h => h.nextElementSibling?.matches(h.matches('.metaLabel') ? 'div' : 'p, dd');
    // 单独的标题可能先于元数据出现。没有 Due 时也要确认已有成对的元数据栏。
    if (!headers.some(h => h.textContent.trim() && paired(h))) return null;
    const due = headers.filter(h => /^\s*(due\s*date|截止日期|截止时间|到期日)\s*[:：]?\s*$/i.test(h.textContent));
    const values = due.filter(paired).map(h => h.nextElementSibling.textContent.trim().replace(/\s+/g, ' '));
    return busy || values.length !== due.length ? {partial: values} : values;
}"""
_DUE = re.compile(r"^(?:due\b(?:\s+date)?|截止(?:时间|日期)?|到期日)\s*[:：]?\s*", re.I)
_NO_DATE = re.compile(r"(?:no due date|none|n/a|无截止日期|无|--|-)", re.I)


def _check_id(value: str) -> None:
    if not re.fullmatch(r"_\d+_1", value):
        raise UsageError("课程或作业 ID 不合法，无法读取截止时间")


def _check_location(page: Page, url: str) -> None:
    """导航及异步渲染期间都要核对课程、作业与只读模式。"""
    if "adfs" in page.url.lower() or "/webapps/login" in page.url.lower():
        raise AuthError("读取截止时间时登录已失效")
    expected = urlsplit(url)
    try:
        actual = urlsplit(page.url)
    except ValueError:
        raise NetworkError("截止时间页面地址格式异常") from None
    # 经典版 My Grades 的旧入口会转至同站点的课程成绩流。
    query = parse_qs(expected.query, keep_blank_values=True)
    if (
        expected.path == status.GRADEBOOK_PATH
        and actual.path == "/webapps/bb-mygrades-BBLEARN/myGrades"
    ):
        expected = expected._replace(path=actual.path)
        query.update(stream_name=["mygrades"], is_stream=["false"])
    if actual[:3] != expected[:3] or parse_qs(actual.query, keep_blank_values=True) != query:
        raise NetworkError("截止时间页面跳转到了其他地址")


def _visit(page: Page, url: str, selector: str) -> bool:
    response = page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_MS)
    _check_location(page, url)
    if response and response.status >= 400:
        raise http_error(response.status)
    return wait_for_content(page, selector, _DEADLINE_READY_MS, settle_ms=0)


def _evidence(source: str, text: str, url: str) -> DeadlineEvidence:
    """仅接受能确定年份的日期。无法解析时保留原文供人工核对。"""
    day = parse_due_date(text)
    return DeadlineEvidence(source=source, day=day, text=text, time=extract_time(text), url=url)


def _deadline_keys(
    text: str, title: str = "", *, duplicate: bool = False
) -> Iterator[tuple[str, str]]:
    """只记录证据的完整程度。唯一标题可以改期，同名多行还要区分日期。"""
    if not text or _NO_DATE.fullmatch(text):
        return
    yield title, "value"
    day = parse_due_date(text)
    if day:
        yield title, "day"
        if duplicate:
            yield title, day.isoformat()
    clocks = extract_times(text)
    if clocks:
        yield title, "clock"
        if any(len(t) > 5 for t in clocks):
            yield title, "seconds"
        if day and duplicate:
            yield title, day.isoformat() + " clock"


def read_grade_deadlines(page: Page, course: Course) -> list[tuple[str, DeadlineEvidence]]:
    """只读 My Grades 作业名与 Due 栏，等候分批渲染完成，保留重名条目。"""
    _check_id(course.bb_id)
    url = f"{BASE}{status.GRADEBOOK_PATH}?course_id={course.bb_id}"
    settled = _visit(page, url, ".sortable_item_row .cell.gradable, #contentPanel .noItems")
    coverage = read_coverage()

    def read() -> list[tuple[str, str, bool]] | None:
        rows = page.evaluate(_GRADES)
        _check_location(page, url)
        if rows is None:
            return None
        ready = not isinstance(rows, dict)
        if not ready:
            rows = rows.get("partial")
        rows = checked_text_pairs(rows, "My Grades 截止栏")
        # 未设 Due 的同名行也会影响归属。刷新时新行不能顶替消失的同名候选。
        names = [grade_title_keys(course, title) for title, _ in rows]
        counts = Counter(name for aliases in names for name in aliases)
        keys = [("", "row")] * len(rows) if ready else []
        snapshot = []
        for (title, text), aliases in zip(rows, names, strict=True):
            duplicates = [name for name in aliases if counts[name] > 1]
            duplicate = bool(duplicates)
            snapshot.append((title, text, duplicate))
            keys.extend((name, "duplicate") for name in duplicates)
            label = _DUE.match(text)
            if not title or (label and not text[label.end() :]):
                ready = False
            elif label:
                keys.extend(_deadline_keys(text[label.end() :], title, duplicate=duplicate))
        # 不完整帧中其他行已经显示的期限也须保留到重试结束。
        return snapshot if coverage.covers(keys) and ready else None

    results = []
    for title, text, duplicate in stable_view(
        page, read, settled, attempts=_GRADE_SNAPSHOT_ATTEMPTS
    ):
        label = _DUE.match(text)
        if not label or _NO_DATE.fullmatch(text[label.end() :]):
            continue
        record = _evidence("grades", text, url)
        if duplicate:
            record = replace(record, grade_title_ambiguous=True)
        results.append((title, record))
    return results


def read_detail_deadline(page: Page, course: Course, content_id: str) -> DeadlineEvidence | None:
    """只访问本站该作业的 mode=view，详情结构正常但未设截止时间时返回 None。"""
    _check_id(course.bb_id)
    _check_id(content_id)
    url = submitter.AssignmentTarget(course.bb_id, content_id).upload_url

    # 只读详情文档。阻止表单写入及嵌入的文件预览，读完立即移除本次路由。
    def guard(route: Route) -> None:
        request = route.request
        if request.method not in {"GET", "HEAD", "OPTIONS"} or (
            request.is_navigation_request() and request.url != url
        ):
            route.abort()
        else:
            route.continue_()

    coverage = read_coverage()

    def read() -> list[str] | None:
        values = page.evaluate(_DETAIL)
        _check_location(page, url)
        if values is None:
            return None
        partial = isinstance(values, dict)
        if partial:
            values = values.get("partial")
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise NetworkError("作业详情截止栏格式异常")
        # 详情只对应一个入口。重复字段不增加计数，互相矛盾的值不能直接采用。
        if not coverage.covers({key for text in values for key in _deadline_keys(text)}):
            return None
        if partial or len(set(values)) > 1 or (values and not values[0]):
            return None
        return values

    page.route("**/*", guard)
    try:
        settled = _visit(
            page,
            url,
            "#assignmentInfo h3, #assignmentInformation h3, #assignmentInfo dt, "
            "#assignmentInformation dt, #stepcontent1 #metadata .metaLabel",
        )
        values = stable_view(page, read, settled)
    finally:
        page.unroute("**/*", guard)
    if not values or _NO_DATE.fullmatch(values[0]):
        return None
    return _evidence("detail", values[0], url)
