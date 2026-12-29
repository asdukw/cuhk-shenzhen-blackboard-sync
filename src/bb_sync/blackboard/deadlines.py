"""从 My Grades 和原生作业详情读取截止时间，不输出分数或回执。"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, Route

from bb_sync.blackboard import gradebook, grades_parsing, scraper, status, submitter
from bb_sync.blackboard.models import Course, DeadlineEvidence
from bb_sync.blackboard.retry import http_error, read_coverage, stable_view
from bb_sync.blackboard.status_parsing import normalize_status
from bb_sync.core.deadline_time import clock_coverage, extract_time, extract_times
from bb_sync.core.due import grade_title_keys
from bb_sync.core.errors import AuthError, NetworkError, UsageError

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
_NO_DATE = re.compile(r"(?:no due date|none|n/a|无截止日期|无|--|-)", re.I)


def _check_id(value: str) -> None:
    if not re.fullmatch(r"_\d+_1", value):
        raise UsageError("课程或作业 ID 不合法，无法读取截止时间")


def _check_location(page: Page, url: str) -> None:
    """导航及异步渲染期间都要核对课程、作业与只读模式。"""
    expected = urlsplit(url)
    if expected.path == status.GRADEBOOK_PATH:
        gradebook.check_location(page, url)
        return
    if "adfs" in page.url.lower() or "/webapps/login" in page.url.lower():
        raise AuthError("读取截止时间时登录已失效")
    actual = urlsplit(page.url)
    query = parse_qs(expected.query, keep_blank_values=True)
    if actual[:3] != expected[:3] or parse_qs(actual.query, keep_blank_values=True) != query:
        raise NetworkError("截止时间页面跳转到了其他地址")


def _visit(page: Page, url: str, selector: str) -> bool:
    response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
    _check_location(page, url)
    if response and response.status >= 400:
        raise http_error(response.status)
    return scraper._wait_for_content(page, selector, 5000, settle_ms=0)


def _evidence(source: str, text: str, url: str) -> DeadlineEvidence:
    """仅接受能确定年份的日期。无法解析时保留原文供人工核对。"""
    day = scraper.parse_due_date(text)
    return DeadlineEvidence(source=source, day=day, text=text, time=extract_time(text), url=url)


def _deadline_keys(
    text: str, title: str = "", *, duplicate: bool = False
) -> Iterator[tuple[str, str]]:
    """只记录证据的完整程度。唯一标题可以改期，同名多行还要区分日期。"""
    if not text or _NO_DATE.fullmatch(text):
        return
    yield title, "value"
    day = scraper.parse_due_date(text)
    if day:
        yield title, "day"
        if duplicate:
            yield title, day.isoformat()
    # 同一截止栏可能列出多个候选，复读只剩一个时不能再据此跳过详情。
    clocks, precise = clock_coverage(extract_times(text))
    for _ in range(clocks):
        yield title, "clock"
        if day and duplicate:
            yield title, day.isoformat() + " clock"
    for _ in range(precise):
        yield title, "seconds"


class GradeDeadlines(list[tuple[str, DeadlineEvidence]]):
    """只有有效日期参与合并与计数。已核实的旧学期行仅供迁移旧清单。"""

    excluded: tuple[tuple[str, DeadlineEvidence], ...] = ()


def read_grade_deadlines(page: Page, course: Course) -> GradeDeadlines:
    """只读 My Grades 作业名与 Due 栏，等候分批渲染完成，保留重名条目。"""
    url = gradebook.course_url(course)
    term_start = grades_parsing.parse_term_start(course.title)
    script = gradebook.deadline_script(check_term=term_start is not None)
    settled = _visit(
        page, url, ".sortable_item_row, #contentPanel .noItems, .gradeTableNew .noItems"
    )
    coverage = read_coverage()

    def read() -> tuple[list[tuple[str, str, bool]], list[tuple[str, str]]] | None:
        rows = page.evaluate(script)
        _check_location(page, url)
        if rows is None:
            return None
        ready = not isinstance(rows, dict)
        if not ready:
            rows = rows["partial"]
        # 先排除明确的旧学期行，再统计重名。已提交、已评分、日期不明的行保留。
        current: list[tuple[str, str]] = []
        excluded: list[tuple[str, str]] = []
        for title, text, *context in rows:
            meta = context[0] if context else {}
            label = grades_parsing.DUE_LABEL.match(text)
            value = text[label.end() :] if label else text
            if not title or (label and not value):
                ready = False
            if not label and not meta.get("explicit"):
                text = ""
            if (
                term_start
                and text
                and grades_parsing.stale_deadline(
                    value,
                    term_start,
                    status=normalize_status(
                        meta.get("status_text", ""),
                        meta.get("status_alt", ""),
                        meta.get("row_class", ""),
                    ),
                    published=grades_parsing.parse_published_flag(meta.get("published")) is True,
                    has_grade=meta.get("has_grade", True),
                )
            ):
                excluded.append((title, text))
                continue
            current.append((title, text))
        # 未设 Due 的同名行也会影响归属。刷新时新行不能顶替消失的同名候选。
        names = [grade_title_keys(course, title) for title, _ in current]
        counts = Counter(name for aliases in names for name in aliases)
        keys = [("", "row")] * len(rows) if ready else []
        snapshot = []
        for (title, text), aliases in zip(current, names, strict=True):
            duplicates = [name for name in aliases if counts[name] > 1]
            duplicate = bool(duplicates)
            snapshot.append((title, text, duplicate))
            keys.extend((name, "duplicate") for name in duplicates)
            keys.extend(
                _deadline_keys(grades_parsing.DUE_LABEL.sub("", text), title, duplicate=duplicate)
            )
        # 不完整帧中其他行已经显示的期限也须保留到重试结束。
        return (snapshot, excluded) if coverage.covers(keys) and ready else None

    snapshot, excluded = stable_view(page, read, settled, attempts=10)
    results = GradeDeadlines()
    if excluded:
        # 迁移时整张表必须唯一，包括无日期的行。旧行仍不影响本学期的标题匹配。
        counts = Counter(
            key for title, *_ in snapshot + excluded for key in grade_title_keys(course, title)
        )
        candidates = []
        for title, text in excluded:
            aliases = grade_title_keys(course, title)
            ambiguous = not aliases or any(counts[k] > 1 for k in aliases)
            record = _evidence("grades", text, url)
            candidates.append((title, replace(record, grade_title_ambiguous=ambiguous)))
        results.excluded = tuple(candidates)
    for title, text, duplicate in snapshot:
        if not text or _NO_DATE.fullmatch(grades_parsing.DUE_LABEL.sub("", text)):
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
            values = values["partial"]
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
