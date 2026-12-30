"""从门户的 My Courses 模块识别课程、核对加载完整性并生成目录名。"""

from __future__ import annotations

import re
import time
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard.models import BASE, PORTAL_COURSES, PORTAL_HOME, Course
from bb_sync.blackboard.page_state import list_snapshot
from bb_sync.blackboard.retry import (
    LIST_SNAPSHOT_ATTEMPTS,
    TransientReadError,
    http_error,
    read_coverage,
    stable_view,
)
from bb_sync.core.errors import NetworkError
from bb_sync.core.output import Console
from bb_sync.core.timeouts import NAVIGATION_MS

# 首屏观察受总时间和次数双重限制，单次等待不超过剩余时间。
_PORTAL_SETTLE_S = 3.5
_PORTAL_POLL_MS = 250
_PORTAL_POLL_ATTEMPTS = 14

_STOP_WORDS = {
    "THE",
    "AND",
    "FOR",
    "OF",
    "IN",
    "WITH",
    "FROM",
    "INTO",
    "USING",
    "TO",
    "THEIR",
    "SEMESTER",
    "FALL",
    "SPRING",
    "SUMMER",
    "SECTION",
    "TERM",
    "PART",
}


def make_slug(course: Course) -> str:
    """课程代码 + 标题里的英文关键词，如 ``CSC5010_Artificial_Intelligence``。

    最多取 3 个非停用词、总长 ≤40，避免把 "Deep Learning Applications" 截成 "Deep"。
    """
    if not course.code:
        safe = re.sub(r"[^\w\u4e00-\u9fff]+", "_", course.title).strip("_")
        return safe[:40]
    rest = course.title.upper().replace(course.code.upper(), "", 1)
    words = re.findall(r"[A-Za-z][A-Za-z-]{2,}", rest)
    keys: list[str] = []
    total = 0
    for w in words:
        if w.upper() in _STOP_WORDS:
            continue
        if total + len(w) + 1 > 40:
            break
        keys.append(w.strip("-").capitalize())
        total += len(w) + 1
        if len(keys) >= 3:
            break
    key = "_".join(keys)
    return f"{course.code}_{key}" if key else course.code


# ---------------------------------------------------------------- 页面抓取


_COURSE_LINK = "a[href*='launcher?']"
_COURSE_SNAPSHOT = list_snapshot(r"""els => {
    // 侧栏课程链接可能先出现。加载标志既可在课程模块上，也可在标题旁的列表内。
    const title = /^(?:My\s+Courses|我的课程|我的課程)$/i;
    const inCourses = node => {
        for (let p = node; p && p !== document.body; p = p.parentElement) {
            if (/^(?:courses|myCourses|courseList)$/i.test(p.id) ||
                title.test(p.getAttribute('aria-label')?.trim())) return true;
            const heading = p.querySelector(':scope > :is(h1,h2,h3,h4,h5,h6,[role=heading])');
            if (heading && visibleHint(heading) && title.test(heading.innerText.trim())) return true;
            // 嵌入的旁栏和导航自成模块，不继承外层的标题。
            if (p.matches('aside,nav,[role=complementary],[role=navigation]')) break;
        }
        return false;
    };
    // display:contents 容器自身没有布局框，仍可能显示课程链接或加载提示。
    const busy = [...document.querySelectorAll('[aria-busy=true]')].filter(node =>
        visibleHint(node) || (getComputedStyle(node).display === 'contents' &&
            [...node.querySelectorAll('*')].some(visibleHint)));
    const loading = [], links = [];
    for (const a of els) {
        const owner = a.closest('[aria-busy=true]');
        // 隐藏模板中的链接不能覆盖真实课程的标题或加载状态。普通折叠学期仍读全文。
        if (owner && !busy.includes(owner) && !visibleHint(a)) continue;
        if (owner) loading.push(a.href);
        links.push([a.href, (a.innerText || a.textContent || '').trim()]);
    }
    return {busy: initial || busy.some(inCourses), loading, links};
}""")


def _check_portal_location(page: Page, portal: str) -> None:
    actual, expected = urlsplit(page.url), urlsplit(portal)
    tabs = parse_qs(actual.query, keep_blank_values=True).get("tab_tab_group_id")
    if actual[:3] != expected[:3] or tabs != parse_qs(expected.query)["tab_tab_group_id"]:
        raise NetworkError("课程列表已离开预期的门户标签页")


def _course_links(page: Page, console: Console) -> dict[str, str]:
    """首选 My Courses。已有课程时不退回首页，以免丢失已见课程。"""
    tracker = read_coverage()
    seen = False

    def read() -> dict[str, str] | None:
        nonlocal seen
        snapshot = page.eval_on_selector_all(_COURSE_LINK, _COURSE_SNAPSHOT)
        _check_portal_location(page, portal)
        loading = set(snapshot.get("loading", []))
        # 同一门课可以有空图标链接和文字链接。先按 ID 去重，再判断是否仍缺标题。
        titles: dict[str, str] = {}
        codes: dict[str, str] = {}
        invalid = False
        for url, title in snapshot["links"]:
            # 旁栏可能包含外站或其他模块的同名链接，其加载状态与课程列表无关。
            if not url.startswith(BASE + "/"):
                continue
            parsed = urlsplit(url)
            if parsed.path != "/webapps/blackboard/execute/launcher":
                continue
            query = parse_qs(parsed.query, keep_blank_values=True)
            if "Course" not in query.get("type", []):
                continue
            seen = True
            ids = query.get("id", [])
            if query["type"] != ["Course"] or len(ids) != 1 or not re.fullmatch(r"_\d+_1", ids[0]):
                invalid = True
                continue
            invalid |= url in loading
            cid = ids[0]
            code = Course(cid, title).code
            if not titles.get(cid) or (cid not in codes and code):
                titles[cid] = title.strip()
            if code:
                codes.setdefault(cid, code)
        # 已经读到课程代码时，后续不能只剩「打开课程」而导致 --course 过滤掉该课。
        if (
            not tracker.covers([*titles, *codes.items()])
            or (seen and not titles)
            or snapshot["busy"]
            or invalid
            or not all(titles.values())
        ):
            return None
        return titles

    def settle() -> bool:
        # 等网络空闲本身需要至少 500 毫秒。先记录首屏，再在原等待预算内分段观察。
        deadline = time.monotonic() + _PORTAL_SETTLE_S
        for _ in range(_PORTAL_POLL_ATTEMPTS):
            read()
            timeout = min(_PORTAL_POLL_MS, int((deadline - time.monotonic()) * 1000))
            if timeout <= 0:
                break
            if not seen:
                page.wait_for_timeout(timeout)
                continue
            try:
                page.wait_for_load_state("networkidle", timeout=timeout)
                return True
            except PWTimeout:
                continue
        return False

    for portal in (PORTAL_COURSES, PORTAL_HOME):
        try:
            resp = page.goto(portal, wait_until="domcontentloaded", timeout=NAVIGATION_MS)
        except PWTimeout as exc:
            raise TransientReadError("课程列表门户加载超时") from exc
        _check_portal_location(page, portal)
        if resp is None:
            raise TransientReadError("课程列表未收到门户响应")
        if resp.status != 200:
            raise http_error(resp.status)
        try:
            titles = stable_view(page, read, settle(), attempts=LIST_SNAPSHOT_ATTEMPTS)
        except (PWTimeout, TransientReadError) as exc:
            raise TransientReadError("课程列表加载不完整，无法确认扫描范围") from exc
        if titles:
            console.debug(f"[scan] 课程来源: {portal}")
            return titles
    return {}


def scrape_courses(page: Page, include, console: Console) -> list[Course]:
    """抓取课程列表并按 include 过滤。"""
    console.step("[scan] 获取课程列表 ...")
    courses = [
        Course(bb_id=cid, title=title) for cid, title in _course_links(page, console).items()
    ]

    if include and include != "all":
        wanted = {c.upper() for c in (include if isinstance(include, list) else [include])}
        courses = [c for c in courses if c.code and c.code.upper() in wanted]

    summary = ", ".join(c.code or c.title for c in courses) or "(无)"
    console.log(f"[scan] 发现 {len(courses)} 门课程: {summary}")
    return courses
