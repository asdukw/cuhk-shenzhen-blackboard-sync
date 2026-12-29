"""My Grades 的课程校验与页面快照。待办路径不切换筛选，不返回分数和反馈。"""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page

from bb_sync.blackboard import grades_parsing
from bb_sync.blackboard.models import BASE, Course
from bb_sync.blackboard.status import GRADEBOOK_PATH
from bb_sync.core.errors import AuthError, NetworkError, UsageError


def course_url(course: Course) -> str:
    if not re.fullmatch(r"_\d+_1", course.bb_id):
        raise UsageError("课程 ID 不合法，无法读取 My Grades")
    return f"{BASE}{GRADEBOOK_PATH}?course_id={course.bb_id}"


def check_location(page: Page, url: str) -> None:
    """只接受请求课程的旧入口和 Blackboard 本站的同课成绩流。"""
    actual = urlsplit(page.url)
    if "adfs" in page.url.lower() or "/webapps/login" in page.url.lower():
        raise AuthError("读取 My Grades 时被退回登录页", "请重新登录后再试（必要时加 --headed）")
    expected = urlsplit(url)
    query = parse_qs(expected.query, keep_blank_values=True)
    if actual.path == "/webapps/bb-mygrades-BBLEARN/myGrades":
        expected = expected._replace(path=actual.path)
        query.update(stream_name=["mygrades"], is_stream=["false"])
    if actual[:3] != expected[:3] or parse_qs(actual.query, keep_blank_values=True) != query:
        raise NetworkError("My Grades 页面跳转到了其他课程或地址")


# 同一帧中读取筛选状态、行数、标题和日期。最后活动时间及反馈不参与截止栏选择。
_VIEW = r"""() => {
    const panel = document.querySelector('#contentPanel') || document.querySelector('.gradeTableNew');
    if (!panel) return null;
    for (const el of document.querySelectorAll("[onclick*='mygrades.filter'], [href*='mygrades.filter']")) {
        const active = '[aria-selected=true], [aria-pressed=true], [aria-current=page], .active, .selected';
        if (!el.matches(active) && !el.closest('li')?.matches(active)) continue;
        const action = (el.getAttribute('onclick') || '') + ' ' + (el.getAttribute('href') || '');
        const code = action.match(/\bmygrades\.filter\(\s*['"]([A-Z])['"]/i)?.[1];
        if (code && code.toUpperCase() !== 'A') return null;
    }
    const rows = [...panel.querySelectorAll('.sortable_item_row')];
    const visible = el => !el.closest('[hidden], [aria-hidden=true]') &&
        el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const message = el => !el.closest('aside, [role=complementary], .sortable_item_row') && visible(el);
    // 旧布局仍可按行读取。无行时，旁栏或其他区域的空提示不能证明成绩表为空。
    const empty = [...panel.querySelectorAll('.gradeTableNew .noItems')].some(el =>
        message(el) && el.textContent.trim() && !/loading|please wait|加载中|请稍候/i.test(el.textContent));
    // 分批加载可能只有一行普通提示文字。跳过成绩行内的标题和反馈。
    const loadingText = () => {
        const loading = /^(?:loading(?:\s+more)?|please\s+wait|正在加载(?:更多)?|加载中|请稍候)[\s.…。]*$/i;
        const nodes = document.createTreeWalker(panel, NodeFilter.SHOW_TEXT);
        for (let node = nodes.nextNode(); node; node = nodes.nextNode()) {
            if (loading.test(node.nodeValue.trim()) && message(node.parentElement)) return true;
        }
        return false;
    };
    const busy = panel.closest('[aria-busy=true]') || panel.querySelector('[aria-busy=true]') ||
        [...panel.querySelectorAll('[role=progressbar], .loading')].some(visible) || loadingText();
    if (!rows.length && (!empty || busy)) return null;
    let partial = !!busy || (empty && rows.length > 0);
    // 标题和日期取 DOM 原文。innerText 会受站点的 text-transform 影响，触发无谓重写。
    const text = n => (n?.textContent || '').trim().replace(/\s+/g, ' ');
    const display = n => (n?.innerText || n?.textContent || '').trim().replace(/\s+/g, ' ');
    const label = /__LABEL__/i;
    const data = rows.map((row, i) => {
        const cells = row.querySelectorAll('.cell.gradable, .cell.item');
        if (cells.length !== 1 ||
            (row.hasAttribute('aria-setsize') && Number(row.getAttribute('aria-setsize')) !== rows.length) ||
            (row.hasAttribute('aria-posinset') && Number(row.getAttribute('aria-posinset')) !== i + 1))
            partial = true;
        const cell = cells[0];
        const pick = (...selectors) => {
            for (const sel of selectors) {
                const value = display(row.querySelector(sel));
                if (value) return value;
            }
            return "";
        };
        const lastActivity = /^(?:last\s+activity|最后活动|最近活动)/i;
        const activity = [...(cell?.querySelectorAll('.activityType') || [])];
        const labeled = activity.filter(el => label.test(text(el)));
        // 一个字段可能由带截止标签的父节点和只含日期的子节点组成，时刻在父节点。
        const dates = [...row.querySelectorAll('.dueDate')].filter(el =>
            !el.closest('.lastActivityDate, .feedback, .instructorFeedback') &&
            !lastActivity.test(text(el)) && !labeled.some(parent => parent.contains(el)));
        const candidates = [...labeled, ...dates].map(text);
        // 普通活动栏没有 Due 标签时不能把裸日期当作已确认截止，也不能静默漏掉它。
        if (!candidates.length && activity.map(text).some(s => !lastActivity.test(s) &&
            /(?:\b\d{1,4}[\/-]\d{1,2}[\/-]\d{1,4}\b|\d月\s*\d|\b[a-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}\b|\b\d{1,2}\s+[a-z]{3,9}\s+\d{4}\b)/i.test(s)))
            partial = true;
        const values = candidates.map(s => s.replace(label, '')).filter(Boolean);
        if (candidates.length && new Set(values).size !== 1) partial = true;
        const due_text = candidates.find(s => s.replace(label, '')) || '';
        const title = text(cell?.querySelector("span[id^='_'], a, .itemName")) ||
            (!activity.length && !dates.length ? text(cell) : '');
        if (!title) partial = true;
        /*ROW*/
    });
    /*RESULT*/
}""".replace("__LABEL__", grades_parsing.DUE_LABEL.pattern)

# 只有学期明确时才需判定旧学期行。分数是否为空在浏览器内判断，数值不传回待办。
_STATUS = """
        const grade = pick(".cell.grade .grade", ".cell.grade .gradeValue");
        const state = {
            status_text: pick(".cell.activity .activityType"),
            status_alt: row.querySelector(".cell.gradeStatus img, .cell.grade img[alt]")?.alt || "",
            row_class: row.className || "",
            published: pick(".cell.grade .published", ".published", ".cell.grade .gradePublished")
                || row.getAttribute("data-published") || row.getAttribute("data-is-published") || ""
        };
"""


def deadline_script(*, check_term: bool) -> str:
    row = "return [title, due_text, {explicit: dates.length > 0}];"
    if check_term:
        blanks = json.dumps(sorted(grades_parsing.BLANK_SCORES))
        row = (
            _STATUS
            + f"""
        const has_grade = !{blanks}.includes(grade.toLowerCase());
        return [title, due_text, {{explicit: dates.length > 0, ...state, has_grade}}];"""
        )
    return _VIEW.replace("/*ROW*/", row).replace(
        "/*RESULT*/", "return partial ? {partial: data} : data;"
    )


_GRADE = """
        return {
            title, due_text, grade, ...state,
            last_activity: pick(".cell.activity .lastActivityDate"),
            points_possible: pick(".cell.grade .pointsPossible", ".cell.grade .points"),
            weight: pick(".cell.weight", ".cell.grade .weight", ".weight")
                || row.getAttribute("data-weight") || "",
            category: pick(".cell.category", ".cell.gradable .category", ".category")
                || row.getAttribute("data-category") || "",
            feedback: pick(".cell.feedback", ".cell.grade .feedback", ".feedback", ".instructorFeedback")
        };
"""

_TOTALS = """
    const totals = [...document.querySelectorAll(
        "#finalGrade, #weightedTotal, .finalGrade, .weightedTotal, .gradeTotal, .gradeTotalRow, .totalGrade, .gradeSum"
    )].map(el => {
        const pick = (...selectors) => selectors.map(sel => display(el.querySelector(sel))).find(Boolean) || "";
        return {
            title: el.getAttribute("data-title") || el.getAttribute("aria-label") || el.id || el.className,
            grade: pick(".grade", ".gradeValue", ".totalGrade", ".finalGrade", ".points"),
            points_possible: pick(".pointsPossible", ".points", ".totalPoints"),
            weight: pick(".weight", ".weightValue")
        };
    }).filter(x => x.grade || x.points_possible);
    return {rows: data, totals, partial};
"""

GRADES_VIEW = _VIEW.replace("/*ROW*/", _STATUS + _GRADE).replace("/*RESULT*/", _TOTALS)
