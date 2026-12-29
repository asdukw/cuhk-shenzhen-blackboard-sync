"""只读抓取 Blackboard My Grades 的成绩与总评。

数据源与 ``status`` 完全一致：复用已登录会话打开
``/webapps/gradebook/do/student/viewGrades`` 页面，读取表格 DOM，不额外获取凭据，
也不调用需要单独 token 的内部接口。

当前 ``status`` 只保留条目名、状态、截止、最后活动、得分与满分，并把
``Total`` / ``Weighted Total`` 行当成噪声丢弃；本模块补上这些总评行，并在页面
存在对应单元格时一并读取权重、类别、公布标记与教师反馈。整个流程只做 ``goto``
与 DOM 读取，不点击提交、不上传、不修改任何站点内容。
"""

from __future__ import annotations

import contextlib

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard import deadlines, gradebook, grades_parsing
from bb_sync.blackboard.models import Course, CourseGrades
from bb_sync.blackboard.retry import ReadCoverage, http_error, stable_view
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.output import Console


def scrape_course_grades(
    page: Page,
    course: Course,
    console: Console,
    *,
    include_stale: bool = False,
) -> CourseGrades:
    """读取一门课的 My Grades 成绩项与总评；默认隐藏旧学期遗留 upcoming 行。"""
    url = gradebook.course_url(course)
    resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
    gradebook.check_location(page, url)
    if resp and resp.status >= 400:
        raise http_error(resp.status)

    with contextlib.suppress(PWTimeout):
        page.wait_for_selector(
            ".sortable_item_row, .gradeTableNew, #contentPanel .noItems", timeout=8000
        )
    gradebook.check_location(page, url)
    # 站点可能记住上次的 Graded / Upcoming 过滤；先切回 All，再等表格分批渲染完。
    try:
        page.evaluate(
            "() => { if (window.mygrades && mygrades.filter) mygrades.filter('A', true); }"
        )
    except Exception as exc:
        if is_target_closed(exc):
            raise
    page.wait_for_timeout(1200)
    coverage = ReadCoverage()

    def read() -> tuple[list[dict[str, object]], list[dict[str, object]]] | None:
        # 明细和总评取自同一帧。切回 All 后仍有筛选、忙碌或错课时不能落盘。
        frame = page.evaluate(gradebook.GRADES_VIEW)
        gradebook.check_location(page, url)
        if frame is None:
            return None
        rows, totals = frame["rows"], frame["totals"]
        keys = []
        for group, entries in (("row", rows), ("total", totals)):
            for entry in entries:
                title = entry["title"]
                if not title:
                    continue
                keys.append((group, title, "item"))
                for field in ("grade", "points_possible"):
                    if not grades_parsing.is_blank_score(entry.get(field, "")):
                        keys.append((group, title, field))
                for field in ("due_text", "feedback", "weight", "category"):
                    if entry.get(field):
                        keys.append((group, title, field))
                # 和待办共用日期、时刻与秒级精度判定，允许改期但不能丢掉已见信息。
                if due := entry.get("due_text"):
                    value = grades_parsing.DUE_LABEL.sub("", due)
                    keys.extend((group, title, key) for _, key in deadlines._deadline_keys(value))
        if not coverage.covers(keys) or frame["partial"]:
            return None
        return rows, totals

    raw_rows, total_elements = stable_view(page, read, settled=False, attempts=12)
    gradebook.check_location(page, url)
    result = grades_parsing.parse_gradebook(
        raw_rows,
        total_elements,
        course,
        include_stale=include_stale,
    )
    console.debug(
        f"[grades] {course.code or course.title}: "
        f"{len(result.items)} 个评分项，总评 {'有' if result.total else '无'}"
        f"，隐藏旧学期遗留 {result.hidden_stale} 条"
    )
    return result


__all__ = ["scrape_course_grades"]
