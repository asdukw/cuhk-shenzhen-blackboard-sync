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

from bb_sync.blackboard import grades_parsing
from bb_sync.blackboard.models import BASE, Course, CourseGrades
from bb_sync.blackboard.status import GRADEBOOK_PATH
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import AuthError
from bb_sync.core.output import Console

_GRADE_ROW_JS = """
els => els.map(row => {
  const pick = (...selectors) => {
    for (const sel of selectors) {
      const el = row.querySelector(sel);
      if (!el) continue;
      const value = (el.innerText || el.textContent || "").trim();
      if (value) return value;
    }
    return "";
  };
  const attr = (...names) => {
    for (const name of names) {
      const value = (row.getAttribute(name) || "").trim();
      if (value) return value;
    }
    return "";
  };
  const titleEl = row.querySelector(
    ".cell.gradable span[id^='_'], .cell.gradable a, .cell.gradable .itemName, .cell.item a"
  );
  const statusImg = row.querySelector(".cell.gradeStatus img, .cell.grade img[alt]");
  return {
    title: (titleEl?.innerText || "").trim(),
    due_text: pick(".cell.gradable .activityType", ".cell.gradable .dueDate", ".dueDate"),
    last_activity: pick(".cell.activity .lastActivityDate"),
    status_text: pick(".cell.activity .activityType"),
    status_alt: (statusImg?.getAttribute("alt") || "").trim(),
    grade: pick(".cell.grade .grade", ".cell.grade .gradeValue", ".cell.grade span.grade"),
    points_possible: pick(".cell.grade .pointsPossible", ".cell.grade .points"),
    weight: pick(".cell.weight", ".cell.grade .weight", ".weight")
      || attr("data-weight"),
    category: pick(".cell.category", ".cell.gradable .category", ".category")
      || attr("data-category"),
    feedback: pick(".cell.feedback", ".cell.grade .feedback", ".feedback", ".instructorFeedback"),
    published: pick(".cell.grade .published", ".published", ".cell.grade .gradePublished")
      || attr("data-published", "data-is-published"),
    row_class: row.className || ""
  };
}).filter(x => x.title)
"""

#: 总评可能作为表格行出现（由 ``_GRADE_ROW_JS`` 捕获），也可能是页面底部的独立元素。
_TOTAL_SELECTOR = ", ".join(
    (
        "#finalGrade",
        "#weightedTotal",
        ".finalGrade",
        ".weightedTotal",
        ".gradeTotal",
        ".gradeTotalRow",
        ".totalGrade",
        ".gradeSum",
    )
)

_TOTAL_JS = """
els => els.map(el => {
  const pick = (...selectors) => {
    for (const sel of selectors) {
      const child = el.querySelector(sel);
      if (!child) continue;
      const value = (child.innerText || child.textContent || "").trim();
      if (value) return value;
    }
    return "";
  };
  const className = typeof el.className === "string" ? el.className : "";
  return {
    title: el.getAttribute("data-title") || el.getAttribute("aria-label") || el.id || className,
    grade: pick(".grade", ".gradeValue", ".totalGrade", ".finalGrade", ".points"),
    points_possible: pick(".pointsPossible", ".points", ".totalPoints"),
    weight: pick(".weight", ".weightValue")
  };
}).filter(x => x.grade || x.points_possible)
"""


def _check_login(page: Page) -> None:
    """命令跑到一半登录态失效时，给出可操作的错误。"""
    url = page.url.lower()
    if "adfs" in url or "/webapps/login" in url:
        raise AuthError(
            "读取成绩时被退回登录页",
            "登录态已失效；重跑一次让 bb-sync 重新登录（必要时加 --headed）",
        )


def _wait_for_rows(page: Page) -> None:
    """等表格分批渲染稳定，尽量拿到完整行数，而不是只读到第一批。"""
    last_count = -1
    stable = 0
    for _ in range(12):
        count = page.locator(".sortable_item_row").count()
        stable = stable + 1 if count == last_count else 0
        last_count = count
        if count and stable >= 2:
            break
        page.wait_for_timeout(300)


def scrape_course_grades(
    page: Page,
    course: Course,
    console: Console,
    *,
    include_stale: bool = False,
) -> CourseGrades:
    """读取一门课的 My Grades 成绩项与总评；默认隐藏旧学期遗留 upcoming 行。"""
    url = f"{BASE}{GRADEBOOK_PATH}?course_id={course.bb_id}"
    resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
    _check_login(page)
    if resp and resp.status >= 400:
        raise RuntimeError(f"My Grades 返回 HTTP {resp.status}")

    with contextlib.suppress(PWTimeout):
        page.wait_for_selector(".sortable_item_row, .gradeTableNew", timeout=8000)
    # 站点可能记住上次的 Graded / Upcoming 过滤；先切回 All，再等表格分批渲染完。
    try:
        page.evaluate(
            "() => { if (window.mygrades && mygrades.filter) mygrades.filter('A', true); }"
        )
    except Exception as exc:
        if is_target_closed(exc):
            raise
    page.wait_for_timeout(1200)
    _wait_for_rows(page)

    raw_rows = page.eval_on_selector_all(".sortable_item_row", _GRADE_ROW_JS)
    total_elements: list[dict[str, object]] = []
    try:
        total_elements = page.eval_on_selector_all(_TOTAL_SELECTOR, _TOTAL_JS)
    except Exception as exc:
        if is_target_closed(exc):
            raise
        console.debug(f"[grades] {course.code or course.title}: 读取总评元素失败: {exc}")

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
