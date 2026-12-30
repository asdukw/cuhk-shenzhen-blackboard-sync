"""内容区抓取：课程列表、左菜单内容区、附件链接、公告。

Blackboard 经典版的几个关键事实（实测结论，勿轻易改动）:

- 课程列表从门户的 My Courses 模块取，解析 DOM 中的 launcher 链接参数，
  避免受参数顺序和 HTML 实体编码影响
- 课程首页 launcher 会跳到 ``modulepage/view``，左菜单里 ``listContent.jsp`` 才是
  真实内容区；``launchLink.jsp`` 是讨论区/工具，不抓
- 附件一律是 ``bbcswebdav`` 链接
- 公告一次抓「我的公告」全局页（``method=search&context=mybb&viewChoice=3``），
  每条带 ``Posted to:`` 课程信息，再按课程分发；不再逐门访问 ``viewChoice=2``
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Callable, Hashable, Iterator
from contextlib import ExitStack
from dataclasses import replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import NotRequired, TypedDict
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PWError
from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard import events
from bb_sync.blackboard.models import (
    _PORTAL_COURSES,
    _PORTAL_HOME,
    BASE,
    PAST_EVENT_RETENTION_DAYS,
    Course,
    DeadlineEvidence,
    DueItem,
    EventChange,
    FileItem,
)
from bb_sync.blackboard.retry import TransientReadError, http_error, read_coverage, stable_view
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.deadline_time import (
    content_day,
    extract_times,
    has_unparsed_clock,
    resolve_deadline,
)
from bb_sync.core.errors import NetworkError
from bb_sync.core.output import Console
from bb_sync.core.project import PROJECT_STAGE, project_stage
from bb_sync.core.submission import (
    ACTION,
    CLAUSE_BREAK,
    EXAMPLE,
    EXTENSION,
    NEGATED,
    RESULT_RELEASE,
    SUBMIT,
    different_copy,
    independent_requirement,
    is_student_request,
)

# ---------------------------------------------------------------- 文本工具


@lru_cache(maxsize=512)
def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    """编译单个关键词的匹配规则。

    英文关键词按「词」匹配（允许复数 ``-s`` / ``-es``，紧跟数字如 ``hw1``，以及
    CamelCase 拼接如 ``PropLogicHomeWork2026``），避免 ``lab`` 命中 ``Syllabus``、
    ``collaborate`` 这类单词内部子串；中文关键词仍按包含匹配。
    """
    escaped = re.escape(keyword)
    if re.search(r"[A-Za-z]", keyword):
        # 词边界之外也认 CamelCase 拼接（PropLogicHomeWork2026 里的 HomeWork），
        # 但前一个字符是小写、当前字符是小写时不算边界（Syllabus 里的 lab）。
        body = rf"(?i:{escaped}(?:e?s)?)"
        return re.compile(rf"(?:(?<![A-Za-z])|(?<=[a-z])(?=[A-Z])){body}(?![A-Za-z])")
    return re.compile(escaped, re.IGNORECASE)


def match_category(text: str, keywords: dict) -> str | None:
    """命中关键词返回分类，未命中返回 None（由调用方决定默认值）。"""
    t = text or ""
    for cat in ("assignments", "tutorials"):  # 优先级高的先匹配
        for kw in keywords.get(cat, []):
            if kw and _keyword_pattern(kw.casefold()).search(t):
                return cat
    for kw in keywords.get("lectures", []):
        if kw and _keyword_pattern(kw.casefold()).search(t):
            return "lectures"
    return None


def categorize(text: str, keywords: dict) -> str:
    """分类兜底：未命中任何关键词归 lectures。"""
    return match_category(text, keywords) or "lectures"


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


#: Blackboard 内容区 URL 里的 content_id，形如 ``_691169_1``
_CONTENT_ID_RE = re.compile(r"content_id=(_\d+_1)")


def content_id(href: str) -> str | None:
    """从 ``listContent.jsp`` 链接提取 Blackboard content_id；提取不到返回 None。"""
    match = _CONTENT_ID_RE.search(href or "")
    return match.group(1) if match else None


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


def _wait_for_content(page: Page, selector: str, timeout_ms: int, *, settle_ms: int = 300) -> bool:
    """等待关键内容渲染，最多不超过原来的固定等待时间。

    原实现用固定 ``wait_for_timeout`` 盲等：快页面浪费时间，慢页面又可能不够。
    改为等目标选择器出现，再等网络空闲以排除「只渲染了一半」的窗口；选择器未出现（空列表等）
    时等满 ``timeout_ms`` 后继续。返回 False 表示未确认网络空闲，需要更谨慎地核对快照。
    """
    deadline = time.monotonic() + timeout_ms / 1000
    try:
        page.wait_for_selector(selector, timeout=timeout_ms, state="attached")
    except PWTimeout:
        return False
    remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
    if not remaining_ms:
        return False
    try:
        page.wait_for_load_state("networkidle", timeout=remaining_ms)
    except PWTimeout:
        return False
    remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
    if remaining_ms and settle_ms:
        page.wait_for_timeout(min(settle_ms, remaining_ms))
    return bool(remaining_ms)


# 列表可以在网络空闲后由定时器分批生成。以当前文档的 DOMContentLoaded 为起点，
# 首两秒内继续记录已见内容，随后仍需连续一致的快照。只用于 BB 列表，不拖慢详情页。
_LIST_STATE = """
    const nav = performance.getEntriesByType('navigation')[0];
    const initial = performance.now() - (nav?.domContentLoadedEventStart || 0) < 2000;
    const visibleHint = node => {
        if (node.closest('[hidden], [aria-hidden="true"]')) return false;
        return node.getClientRects().length > 0 && getComputedStyle(node).visibility === 'visible' &&
            (!node.checkVisibility || node.checkVisibility({checkOpacity: true}));
    };
"""


def list_snapshot(script: str) -> str:
    """在同一次 DOM 取样中判断首屏和空提示，避免跨帧拼接。"""
    return "arg => {" + _LIST_STATE + "return (" + script + ")(arg);}"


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
        deadline = time.monotonic() + 3.5
        for _ in range(14):
            read()
            timeout = min(250, int((deadline - time.monotonic()) * 1000))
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

    for portal in (_PORTAL_COURSES, _PORTAL_HOME):
        try:
            resp = page.goto(portal, wait_until="domcontentloaded", timeout=30000)
        except PWTimeout as exc:
            raise TransientReadError("课程列表门户加载超时") from exc
        _check_portal_location(page, portal)
        if resp is None:
            raise TransientReadError("课程列表未收到门户响应")
        if resp.status != 200:
            raise http_error(resp.status)
        try:
            titles = stable_view(page, read, settle(), attempts=12)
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


def collect_menu_links(page: Page, course: Course) -> list[tuple[str, str]]:
    """获取课程左侧菜单中的内容区链接，返回 ``[(url, 菜单名), ...]``。"""
    page.goto(
        f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id={course.bb_id}",
        wait_until="domcontentloaded",
        timeout=30000,
    )
    _wait_for_content(page, "a[href*='listContent.jsp']", 2500)
    pairs = page.eval_on_selector_all(
        "a[href*='listContent.jsp']", "els => els.map(e => [e.href, (e.innerText || '').trim()])"
    )
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for href, name in pairs:
        cid = content_id(href)
        if not cid:
            continue
        if cid in seen:
            continue
        seen.add(cid)
        out.append((href, name or cid))
    return out


def sanitize_filename(name: str) -> str:
    """把标题转成合法文件名（去非法字符、截断到 150 字符）。"""
    import unicodedata

    name = unicodedata.normalize("NFKC", name).strip()
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)
    return name[:150] or "untitled"


_DUE_DATE_RE = re.compile(r"(?<!\d)(\d{1,2}/\d{1,2}/(?:\d{4}|\d{2}))(?!\d)")


def parse_due_date(text: str) -> date | None:
    """系统截止栏只接受一个明确日期。缺年或出现不同日期时留给用户核对。"""
    dates = _find_dated_parts(text or "", date.today())
    days = {day for _, day, _ in dates}
    if len(days) != 1 or any(inferred for _, _, inferred in dates):
        return None
    return dates[0][1]


def _slash_date(raw: str) -> date | None:
    for fmt in ("%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def parse_due_entries(entries: list[dict[str, str]], course: Course) -> list[DueItem]:
    """把浏览器提取的原始 Due 行整理成领域对象，并去掉跨区块重复项。"""
    items: dict[tuple[str, str], DueItem] = {}
    clocks: dict[tuple[str, str], dict[tuple[str, str], DeadlineEvidence]] = {}
    for entry in entries:
        title = re.sub(r"\s+", " ", str(entry.get("title") or "")).strip()
        due_text = re.sub(r"\s+", " ", str(entry.get("due_text") or "")).strip()
        if not title:
            continue
        due_date = parse_due_date(due_text)
        key = (title, due_date.isoformat() if due_date else due_text)
        if key not in items:
            items[key] = DueItem(
                course_id=course.bb_id,
                course_code=course.code,
                course_title=course.title,
                title=title,
                due_date=due_date,
                due_text=due_text,
                sources=("todo",),
            )
        # 未识别的截止栏同样保留原文，防止合并其他来源时丢失核对依据。
        stamps = clocks.setdefault(key, {})
        uncertain = has_unparsed_clock(due_text)
        for clock in extract_times(due_text) or ("",):
            # 异常行要单独保留，避免被分组中另一条相同时刻的记录消掉。
            identity = (clock, due_text if uncertain else "")
            stamps.setdefault(identity, DeadlineEvidence("todo", due_date, due_text, clock))
    for key, stamps in clocks.items():
        if len(stamps) > 1:
            stamps.pop(("", ""), None)
        items[key] = resolve_deadline(replace(items[key], deadline_evidence=tuple(stamps.values())))
    return list(items.values())


def find_files(
    page: Page,
    url: str,
    area_name: str,
    depth: int,
    max_depth: int,
    keywords: dict,
    visited: set[str],
    *,
    menu_ids: set[str] | None = None,
) -> list[FileItem]:
    """递归抓取内容页中的附件（bbcswebdav）与子文件夹。

    ``area_name`` 可能是内容区路径（如 ``Assignments and Exams / Homework Solutions``）：
    分类时标题优先，其次从最具体到最上层逐段匹配内容区名，子文件夹不会再丢掉父级语义。
    ``menu_ids`` 是课程左侧顶层菜单的 content_id——每个内容页上都能看到这些链接，
    递归时必须排除，否则第一个内容区会提前吞掉其它顶层区并耗尽 ``max_depth``。
    """
    # 兼容旧的附件接口。run / due 使用一次完整的 scan_content_tree。
    from bb_sync.blackboard.content import _walk

    return _walk(
        page,
        [(url, area_name)],
        course_id=None,
        max_depth=max_depth,
        keywords=keywords,
        collect_files=True,
        visited=visited,
        menu_ids=menu_ids or set(),
        depth=depth,
    ).files


class _DueView(TypedDict):
    id: str
    busy: bool
    empty: bool
    collapsed: NotRequired[bool]
    group_ids: NotRequired[list[str]]
    counts: list[tuple[int | None, int]]
    dates: int
    entries: list[dict[str, str]]


class IncompleteDueError(TransientReadError):
    """模块不完整时保留能辨认的条目，仅供本次预览。"""

    def __init__(self, reason: str, items: list[DueItem]) -> None:
        super().__init__(reason)
        self.items = items


def _due_keys(views: list[_DueView]) -> Counter[Hashable]:
    """分区分别核对。折叠组即使还没渲染出任何叶子行，也已声明应有的数量。"""
    keys: Counter[Hashable] = Counter()
    for view in views:
        section = view["id"]
        # 分组可重排或继续增长。按大小降序核对下限，不能用别组多出来的行填补缺组。
        sizes = [
            max(pair[0] or 0, pair[1])
            for pair in view["counts"]
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        ]
        for index, size in enumerate(sorted(sizes, reverse=True)):
            keys[section, "group", index] = size
        keys[section, "rows"] = max(view["dates"], len(view["entries"]))
        for row in view["entries"]:
            if title := " ".join(row["title"].split()):
                keys[section, "title", title] += 1
                if parse_due_date(row["due_text"]):
                    keys[section, "dated", title] += 1
    return keys


def _missing_groups(views: list[_DueView], pending: set[tuple[str, str]]) -> bool:
    """无计数组没有行数下限。跟踪受控面板，防止它消失后被其他组抵消。"""
    present = set()
    for view in views:
        ids = view.get("group_ids", [])
        for i, pair in enumerate(view["counts"]):
            slot = view["id"], f"#{i}"
            key = (view["id"], ids[i]) if i < len(ids) and ids[i] else slot
            # 骨架可能先出现，面板 ID 随后才补齐。已有真实 ID 的组不能按位置替换。
            if key != slot:
                pending.discard(slot)
            present.add(key)
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                if pair[0] is None:
                    pending.add(key)
                elif pair[0] == pair[1]:
                    pending.discard(key)
    return not pending <= present


def _due_view_problem(view: _DueView) -> str | None:
    """逐组核对原始行数，避免跨组重复项被去重后误报，或不同组的差额互相抵消。"""
    if view["busy"]:
        return "模块仍在加载"
    if view["empty"] and view["dates"]:
        return "分区同时出现待办和空列表提示"
    for pair in view["counts"]:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return "无法识别分组计数格式"
        expected, found = pair
        if expected is None:
            return "无法识别分组数量"
        if expected != found:
            return f"分组标有 {expected} 项，实际读到 {found} 项"
    if view["counts"] and sum(n for _, n in view["counts"]) != view["dates"]:
        return "分组行数之和与分区内截止日期数量不符"
    if not view["dates"] and not (view["empty"] or view["counts"]):
        return "未找到待办行或明确的空列表提示"
    if view["dates"] != len(view["entries"]):
        return "有截止日期无法对应到待办行"
    if any(not row["title"] or not row["due_text"] for row in view["entries"]):
        return "待办行缺少标题或日期文本"
    return None


def _check_module_location(page: Page, course: Course | None = None) -> None:
    """课程主页允许从 launcher 跳到本课模块页。公告只接受「我的公告」全局页。"""
    actual = urlsplit(page.url)
    params = parse_qs(actual.query, keep_blank_values=True)
    if course is None:
        expected = urlsplit(_ANNOUNCEMENT_URL)
        if actual[:3] != expected[:3] or params != parse_qs(expected.query):
            raise NetworkError("页面离开了全局公告列表")
        return
    if actual[:2] == urlsplit(BASE)[:2]:
        if actual.path == "/webapps/blackboard/execute/launcher":
            if params.get("type") == ["Course"] and params.get("id") == [course.bb_id]:
                return
        elif actual.path == "/webapps/blackboard/execute/modulepage/view" and params.get(
            "course_id"
        ) == [course.bb_id]:
            return
    raise NetworkError("To Do 页面离开了当前课程主页")


# 仅接受时间分组标题，悬停后在原节点上复核同一组。不要仅凭 aria-controls 推断动作。
_COLLAPSED_GROUP = r"""([url, section, attempted, original]) => {
    const root = document.getElementById(section);
    const modal = [...document.querySelectorAll('dialog[open], [aria-modal=true]')].some(node =>
        node.matches(':modal') || (node.getClientRects().length &&
            getComputedStyle(node).visibility === 'visible'));
    if (location.href !== url || !root || modal ||
        root.closest('[aria-busy=true]') || root.querySelector('[aria-busy=true]')) return false;
    const headings = new Set(['Today', 'Tomorrow', 'This Week', 'Next Week', 'Future',
                              '今天', '明天', '本周', '下周', '未来']);
    const clean = s => s.trim().replace(/\s+/g, ' ');
    for (const group of root.querySelectorAll('ul.blockGroups > li.blockGroup')) {
        const markers = group.querySelectorAll('.newItemCount');
        if (markers.length !== 1 || group.querySelector('.due')) continue;
        const marker = markers[0];
        const count = marker.textContent.trim();
        if (!/^(?:\d+|\(\d+\))$/.test(count) || !/[1-9]/.test(count)) continue;
        const button = marker.closest('button[type=button][aria-expanded=false][aria-controls]');
        if (!button || button.form || !button.parentElement.matches('h2,h3,h4,h5,h6') ||
            button.parentElement.parentElement !== group ||
            button.closest('a,label,form,[onclick],[href],[inert],[hidden],[aria-hidden=true],[aria-disabled=true]') ||
            button.matches(':disabled,[form],[formaction],[popovertarget],[commandfor],[aria-haspopup]') ||
            button.matches('[aria-labelledby],[aria-describedby],[aria-description],[data-action],[role]:not([role=button])') ||
            button.labels.length || button.childElementCount !== 1 || marker.parentElement !== button ||
            !marker.matches('span') || marker.childElementCount ||
            marker.matches('[onclick],[href],[role],[aria-label],[aria-labelledby],[title],[data-action]')) continue;
        const heading = clean([...button.childNodes].filter(n => n.nodeType === Node.TEXT_NODE)
            .map(n => n.textContent).join(' '));
        if (!headings.has(heading) || ['aria-label', 'title'].some(attr =>
            button.hasAttribute(attr) &&
            ![heading, clean(button.textContent)].includes(clean(button.getAttribute(attr))))) continue;
        const id = button.getAttribute('aria-controls');
        if (!id || /\s/.test(id) || attempted.includes(id)) continue;
        const selector = CSS.escape(id);
        const lists = document.querySelectorAll('#' + selector);
        if (lists.length !== 1 || document.querySelectorAll('[aria-controls~="' + selector + '"]').length !== 1)
            continue;
        const list = lists[0];
        if (list.parentElement !== group || !list.matches('ul') || list.children.length ||
            list.textContent.trim() || getComputedStyle(list).display !== 'none') continue;
        // 保留节点和属性的初值，避免重绘后的同名按钮或同 ID 列表冒充原对象。
        if (!original) return {button, list, id, caption: button.textContent, handler: button.onclick};
        if (button !== original.button || list !== original.list || id !== original.id ||
            button.textContent !== original.caption || button.onclick !== original.handler) return false;

        // 在同一个同步调用内复核遮挡并触发展开。两者之间不能再等待浏览器的操作条件。
        if (!button.matches(':hover') || !button.checkVisibility?.({checkOpacity: true, checkVisibilityCSS: true}))
            return false;
        const rect = button.getBoundingClientRect();
        const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
        if (!button.contains(hit)) return false;
        HTMLElement.prototype.click.call(button);
        return true;
    }
    return false;
}"""


def _expand_due_group(page: Page, course: Course, section: str, attempted: set[str]) -> None:
    """只对同一课、同一按钮和空列表尝试一次展开。未通过复核时保留缺项。"""
    _check_module_location(page, course)
    try:
        args = [page.url, section, list(attempted)]
        with ExitStack() as stack:
            original = page.evaluate_handle(_COLLAPSED_GROUP, args)
            stack.callback(original.dispose)
            handle = original.get_property("button")
            stack.callback(handle.dispose)
            button = handle.as_element()
            if (
                button
                and (target := button.get_attribute("aria-controls"))
                and target not in attempted
            ):
                _check_module_location(page, course)
                attempted.add(target)
                button.hover(timeout=500)
                # 仅候选按钮等待悬停触发的异步重绘。真正的保护在点击当帧的同步复核。
                page.wait_for_timeout(100)
                button.wait_for_element_state("stable", timeout=500)
                _check_module_location(page, course)
                expanded = page.evaluate(_COLLAPSED_GROUP, [*args, original])
                # 变更后的目标也不能在下一帧作为新按钮重试。
                if not expanded and (changed := button.get_attribute("aria-controls")):
                    attempted.add(changed)
    except PWError as exc:
        if is_target_closed(exc):
            raise
        # 遮罩、重绘或按钮失效均不强点，交给后续快照确认是否已自行补全。
    _check_module_location(page, course)


def scrape_due_items(
    page: Page, course: Course, console: Console, observe_menu: Callable[[], None] | None = None
) -> list[DueItem]:
    """抓取课程主页 To Do 模块中的逾期与待办项目。"""
    tracker = read_coverage()
    if observe_menu is not None or tracker.attempted_expansions:
        # 复查旧待办时保留已经展开的组。刷新会让它重新折叠，又不能重复点击。
        _check_module_location(page, course)
    else:
        home_url = f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id={course.bb_id}"
        resp = page.goto(home_url, wait_until="domcontentloaded", timeout=30000)
        _check_module_location(page, course)
        if resp and resp.status >= 400:
            raise http_error(resp.status)
    # 共用主页时从 DOMContentLoaded 开始取样，不先盲等网络空闲。多确认一帧。
    settled = observe_menu is None and _wait_for_content(
        page, "#pastDueView li, #dueView li", 1200, settle_ms=0
    )

    # 同一次 DOM 取样读取分组计数与叶子行。已折叠但加载齐全的行也可直接读。
    # 经典版页面可能覆盖 Array.from，忽略映射函数。先展开节点，再逐个读取。
    script = r"""roots => roots.map(root => {
        // 按组遍历。只遍历计数标记会跳过尚无标记、也没有叶子行的整个折叠组。
        const groups = [...root.querySelectorAll('ul.blockGroups > li')].filter(group =>
            group.matches('.blockGroup') ||
            group.querySelector('.newItemCount, [aria-expanded], [aria-controls], ul, .due'));
        const group_ids = [];
        const counts = groups.map(group => {
            const found = group.querySelectorAll('.due').length;
            const markers = group.querySelectorAll('.newItemCount');
            const numbers = markers[0]?.textContent.match(/\d+/g);
            const control = group.querySelector('[aria-expanded][aria-controls]');
            group_ids.push(control?.getAttribute('aria-controls') || group.querySelector('ul')?.id || '');
            const labels = [control?.getAttribute('aria-label'), control?.textContent];
            let expected = null;
            if (markers.length === 1 && numbers?.length === 1) {
                expected = Number(numbers[0]);
            } else if (!markers.length) {
                // 隐藏行也能直接读取。无标记的空面板只有可见的组内空提示才可确认。
                if (found || [...group.querySelectorAll('.noItems')].some(visibleHint))
                    expected = found;
            }
            // 标题可暴露行数缺口，但不能单凭标题确认空组或授权点击。
            for (const label of labels) {
                const hint = label?.match(/\((\d+)\)\s*$/);
                if (hint && Number(hint[1]) !== expected) expected = null;
            }
            return [expected, found];
        });
        if ([...root.querySelectorAll('.newItemCount')].some(n => !n.closest('ul.blockGroups > li')))
            counts.push([null, 0]);
        return {
            id: root.id,
            // 两个分区都只显示空提示时再观察一小段时间，避免把刚出现的空壳写成零任务。
            busy: initial || (!document.querySelector('#pastDueView .due, #dueView .due') &&
                performance.now() - (nav?.domContentLoadedEventStart || 0) < 3200) ||
                !!(root.closest('[aria-busy=true]') || root.querySelector('[aria-busy=true]')),
            collapsed: !!root.querySelector('button[aria-expanded=false][aria-controls]'),
            // 零项分组有自己的空提示，不能据此判定整个分区为空。
            empty: [...root.querySelectorAll('.noItems')].some(node => {
                if (!visibleHint(node)) return false;
                const group = node.closest('ul.blockGroups > li');
                return !groups.includes(group) || !!group.querySelector('.due');
            }),
            counts,
            group_ids,
            dates: root.querySelectorAll('.due').length,
            entries: [...root.querySelectorAll('li')]
                .filter(e => e.querySelector('.due') && !e.querySelector('li'))
                .map(e => {
                    const text = node => (node?.innerText || node?.textContent || '').trim();
                    return {
                        title: text(e.querySelector('a:not(.cmimg)')),
                        due_text: text(e.querySelector('.due')),
                    };
                }),
        };
    })"""
    script = list_snapshot(script)
    preview: list[DueItem] = []
    previous: list[dict[str, str]] | None = None
    parsed: list[DueItem] = []
    problem = ""

    def read(*, sample_menu: bool = True) -> list[_DueView] | None:
        nonlocal preview, previous, parsed, problem
        views: list[_DueView] = page.eval_on_selector_all("#pastDueView, #dueView", script)
        _check_module_location(page, course)
        if sample_menu and observe_menu is not None:
            observe_menu()
        entries = [row for view in views for row in view["entries"]]
        if entries != previous:
            previous = entries
            parsed = parse_due_entries(entries, course)
        lost = tracker.missing_todos(parsed)
        if not preview or (not lost and len(parsed) >= len(preview)):
            preview = parsed
        missing_groups = _missing_groups(views, tracker.pending_groups)
        if not tracker.covers(_due_keys(views)) or missing_groups:
            problem = "刷新时部分待办行、日期或分组消失"
            return None
        if lost:
            problem = f"刷新时部分 To Do 任务或截止时刻缺失（{'、'.join(lost)}）"
            return None
        if len(views) != 2 or {v["id"] for v in views} != {"pastDueView", "dueView"}:
            problem = "未读全 To Do 的逾期和待办两个分区"
            return None
        for view in views:
            if reason := _due_view_problem(view):
                problem = reason
                if view.get("collapsed") and not view["busy"]:
                    _expand_due_group(page, course, view["id"], tracker.attempted_expansions)
                return None
        problem = ""
        return views

    # 共用主页时原先等选择器的 1.2 秒也用于取样，另留一帧核对非空闲网络。
    try:
        # 等待课程菜单时沿用已稳定的快照。变化首帧也必须进入覆盖检查，避免
        # 新增项在下一帧消失后仍把旧列表当成完整结果。
        if (
            observe_menu is not None
            and tracker.todo_snapshot is not None
            and read(sample_menu=False) == tracker.todo_snapshot
        ):
            return parsed
        tracker.todo_snapshot = stable_view(
            page, read, settled, attempts=21 if observe_menu else 16
        )
    except TransientReadError as exc:
        raise IncompleteDueError(problem or exc.message, preview) from exc
    console.debug(f"[due] {course.code or course.title}: {len(parsed)} 项")
    return parsed


# ---------------------------------------------------------------- 公告待办解析

#: 月份前三字母 → 月号；容忍 Octorber 这类拼写错误与 Sept 这类缩写。
_MONTH_BY_PREFIX = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

# 星期可能夹在月日和年份之间，如 December 18 (Friday), 2026。
_EN_YEAR = (
    r"(?:\s*(?:[,，]?\s*[(（]\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\.?\s*[)）])?"
    r"\s*[,，]?\s*(?P<year>\d{4})(?!\d))?"
)
#: 英文日期两种语序；分隔允许空格或点（Oct.13 / Oct 13 / 13 November 2026）。
_MONTH_DAY_RE = re.compile(
    r"\b(?P<month>[A-Za-z]{3,12})\.?[ \t]*(?P<day>\d{1,2})(?:st|nd|rd|th)?(?!\d)" + _EN_YEAR,
    re.IGNORECASE,
)
_DAY_MONTH_RE = re.compile(
    # 12:15 December 27 的 15 是分钟，不能再作为日期。
    r"(?<![\d][:：])\b(?P<day>\d{1,2})(?:st|nd|rd|th)?(?!\d)\s+(?P<month>[A-Za-z]{3,12})\.?"
    + _EN_YEAR,
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
_CN_DATE_RE = re.compile(
    r"(?:(?P<year>\d{4})\s*年\s*)?(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*日"
)

#: 公告里的作业 / 项目名（带编号）：HW4、Assignment 2、Problem Set 3。
_ASSIGNMENT_NUMBERED_RE = re.compile(
    r"\b(?:homework|hw|assignment|project|lab|problem\s+set|pset)"
    r"\s*(?:assignment\s*)?#?\s*\d{1,2}(?:[ \t]*[-–—][ \t]*\d{1,2})?\b",
    re.IGNORECASE,
)

# 仅在明确的编号边界处截断，“作业一般……”中的“一”不是编号。
_TASK_NUMBER = re.compile(
    rf"{PROJECT_STAGE.pattern}|{_ASSIGNMENT_NUMBERED_RE.pattern}"
    + r"|作业[ \t]*(?:[一二三四五六七八九十]{1,3}|\d{1,2})(?=$|[\s,，、。:：和与及截须需])",
    re.I,
)
_ADMIN_DEADLINE_RE = events.ADMIN_DEADLINE
_WORK_OBJECT_RE = re.compile(
    r"\b(?:assignment|homework|hw|lab|problem set|project|pset|report|paper|slides?|code|zip|"
    r"submission deadline|files?|deliverables?)\d*\b"
    r"|作业|论文|报告|代码",
    re.I,
)
_EVALUATION_RE = re.compile(r"\b(?:CTE|teaching evaluation)\b|评教", re.I)

#: 不带编号的作业名（Homework on Probabilistic Reasoning、Lab on sorting）。
#: 编号不再是硬性要求：教务也会用主题式命名，强制编号会把这类截止整条漏掉。
#: 主题必须显式跟在 on / about 后面——只出现一个 ``project`` 的裸词（如
#: ``Final project report``）分不清是不是截止，宁可不收。
_ASSIGNMENT_TOPIC_RE = re.compile(
    r"\b(?:homework|hw|assignment|project|lab|problem\s+set|pset)\b"
    r"\s+(?:on|about)\s+[A-Za-z][A-Za-z0-9'\u2019\- \t]{2,60}",
    re.IGNORECASE,
)

#: 主题式名字后面常跟着谓语（「… is assigned.」「… is due」），截掉保持标签可读。
_ASSIGNMENT_TAIL_RE = re.compile(
    r"\s+(?:is|are|was|were|has|have|had|will|would|shall|should|can|could|may|might"
    r"|due|deadline|submission|submit)\b.*$",
    re.IGNORECASE,
)

# 独立的论文或报告标题可以充当作业名。仅有通用提交要求时另列候选。
_PAPER_RE = re.compile(
    r"\b(?:final|term|midterm|research|course|project|lab|group|individual)\s+"
    r"(?:project\s+)?(?:paper|essay|report)\b"
    r"|(?:期末|期中|课程|学期|小组|个人|研究|实验|项目)(?:课程)?(?:论文|报告)",
    re.I,
)
_ASSIGNMENT_LINK = re.compile(
    r"(?:\b(?:under|via|to|in) (?:the )?assignment(?: (?:named|called))?|作业入口|作业名为)"
    r"\s*[:：]?\s*[“\"「]([^”\"」\n]{1,150})[”\"」]",
    re.I,
)
_PROJECT_SCOPE = re.compile(
    r"\b(?:final|course|group|capstone|term|midterm) project\b(?!\s*(?:#?\d|part\b))", re.I
)
_PROJECT_VIDEO = re.compile(
    r"\b(?:(?:introduct(?:ion|ory)|demo|presentation|project) )?video(?: demo)?\b|(?:项目)?视频",
    re.I,
)
_PROJECT_REPORT = re.compile(_PAPER_RE.pattern + r"|\breport\b|报告", re.I)
# 并列的不同作业或交付物有各自的日期时，后半句可省略前半句的提交动作。
_SHARED_TASK = re.compile(
    rf"\s*and\s+(?:(?:the|your)\s+)?(?:{_TASK_NUMBER.pattern}|{_PROJECT_VIDEO.pattern}|"
    rf"{_PROJECT_REPORT.pattern})\s+(?:by|on|before)\s+",
    re.I,
)
_VIDEO_NOTE = "公告未给出视频对应的作业入口，请核对视频要求及提交状态"
_UNNAMED_WORK = re.compile(
    _WORK_OBJECT_RE.pattern
    + r"|\b(?:work|essay|document|pdf|veriguide|answers?|hard copy|soft copy)\b"
    r"|电子版|纸质版|幻灯片|文档|附件|答卷|视频|\bvideo\b",
    re.I,
)
# 区分“参考解答已发布”和“参考示例，提交自己的作业”。
_REFERENCE_TITLE = re.compile(
    r"\b(?:examples?|templates?|solutions?|answer key|sample answers?)\b"
    r"|示例|样例|参考(?:答案|解答)|习题解答|答案发布|上传教程",
    re.I,
)
_REFERENCE_NOTICE = re.compile(
    r"^(?:the )?(?:sample|reference) (?:answers?|solutions?)\b"
    r"|\b(?:for example|how to (?:upload|submit)|solutions? (?:to|for)|"
    r"(?:assignment|homework|hw|lab)\s*\d+ solutions?)\b"
    r"|^(?:答案发布|习题解答|参考解答|参考答案)|(?:例如|示例|样例)\s*[:：]",
    re.I,
)
_TEACHER_UPLOAD = re.compile(
    r"\b(?:I|we|instructors?|teachers?|TAs?)\s+(?:(?:will|shall|can|may|plan to)\s+)?"
    r"(?:upload|(?:post|share|release|publish|send)\b.{0,45}\b(?:link|portal|solutions?|answers?|templates?))\b"
    r"|\b(?:submission|upload) (?:link|portal|template)\s+(?:(?:that|which)\s+)?(?:(?:is|was|will be|has been)\s+)?"
    r"(?:posted|shared|released|available|published|uploaded)\b"
    r"|\bdownload\s+(?:the |a )?(?:submission |upload )?templates?\b|下载(?:提交)?模板"
    r"|(?:教师|老师|助教|我们).{0,32}(?:上传|发布|提供|发送).{0,12}(?:讲义|课件|资料|答案|解答|链接|入口|模板)"
    r"|(?:上传|提交)(?:链接|入口).{0,18}(?:发布|提供|发送)",
    re.I,
)
# 拒绝或尚在考虑中的改期不能覆盖原期限，也不能单凭 deadline 另生成一项。
_CHANGE_VERB = r"(?:extended|postponed|moved|changed|revised)"
_CHANGE_CN = r"(?:延期|延长|推迟|更改|调整|改)[至为到]"
_OTHER_TIMING = re.compile(
    # “will not be extended” 与 “will not extend the deadline”。
    rf"(?:\b(?:not|never|may|might|could)|n['’]t)\s+(?:(?:be|been|further)\s+){{0,2}}"
    rf"(?:{_CHANGE_VERB}|extend|postpone|move|change|revise)\b"
    rf"|(?:不|未|没有|可能)(?:会|再|予|被|将|进一步){{0,2}}(?:作业截止(?:时间|日期)?)?{_CHANGE_CN}"
    # 同句中改期的是教学活动，和作业无关。
    r"|\b(?:lecture|class|tutorial|session|office hours)\s+"
    rf"(?:(?:is|was|being|has|have|been|now|will|be)\s+){{0,4}}{_CHANGE_VERB}\b"
    rf"|(?:讲座|课堂|上课|答疑)(?:时间)?(?:现已|已|将)?{_CHANGE_CN}"
    # “Feedback on your submission” 的主语是反馈。要求学生提交互评仍是交付动作。
    r"|\b(?:feedback|grades?|scores?|marks?|results?)\s+(?:on|for|of)\s+"
    r"(?:(?:your|the|this)\s+)?submissions?\s+(?:will be|are|is|was|were|have been|has been)\s+"
    r"(?:available|published|posted|released|given|returned)\b"
    r"|\b(?:release|publish|post|return)\s+(?:the )?feedback (?:on|for) (?:your |the )?submission\b"
    r"|提交(?:的)?(?:反馈|成绩|评分结果)(?:将|已|于|会)",
    re.I,
)
# 申请延期的期限不代表教师已给出新的交付日期。
_NON_DELIVERY = re.compile(
    _TEACHER_UPLOAD.pattern
    + r"|\b(?:requests?(?: for)?|apply for|application for|registration|denied)\s+"
    r"(?:an? |the )?(?:submission )?deadline extensions?\b"
    r"|\b(?:submission )?deadline extensions?\s+(?:requests?|applications?)\b",
    re.I,
)
_OWN_SOLUTION = re.compile(
    r"\b(?:submit|upload|hand in|turn in)\s+(?:your|their)\s+(?:own\s+)?"
    r"(?:(?:assignment|homework|hw|lab)\s*\d+\s+)?(?:solutions?|answers?)\b"
    r"|(?:提交|上传)(?:自己|个人)的?(?:答案|解答)",
    re.I,
)
_DATE_CHANGE_RE = re.compile(
    EXTENSION
    + "|"
    + rf"\b{_CHANGE_VERB}\b[^;；。\n]{{0,80}}?\b(?:to|until)\b"
    + r"|\bnow\s+due\b|"
    + _CHANGE_CN,
    re.I,
)
_CLOSING_RE = re.compile(
    EXTENSION
    + "|"
    + r"\b(?:closes?|closing|ends?|deadline(?!\s+extensions?\b)|due(?!\s+to\b))\b|截止|关闭",
    re.I,
)
_OPENING_RE = re.compile(r"\b(?:opens?|opening|starts?|begins?)\b|开放|开始", re.I)
# 只有省略主语、指回前句或明确指截止日期时，后句才能改写前一句的日期。
_CHANGE_PREFIX_RE = re.compile(
    r"(?:(?:the\s+)?(?:due date|(?:submission )?deadline)|it|this)?\s*"
    r"(?:(?:is|was|has (?:now )?been|will be)\s*)?(?:now\s*)?"
    r"|(?:作业)?(?:提交)?(?:截止(?:时间|日期)?)?(?:现已|现|已|将)?",
    re.I,
)
# “Lecture on Assignment 1” 的主语是讲座，不能因宾语中出现作业名就更改交付日期。
_CLASS_SUBJECT_RE = re.compile(
    r"^(?:the )?(?:lecture|tutorial|class|office hours|session)\b|^(?:讲座|课堂|课程|答疑|上课)(?:时间)?",
    re.I,
)
_DELIVERY_SUBJECT_RE = re.compile(
    _ASSIGNMENT_NUMBERED_RE.pattern
    + r"|\b(?:report|paper|slides?|code|(?:soft|hard) copy)\b|报告|论文|幻灯片|代码|电子版|纸质版",
    re.I,
)
_UNSCHEDULED_RE = re.compile(
    r"\s*(?:TBD\b|TBA\b|to be (?:determined|announced)\b|待定|另行通知)", re.I
)
_DATE_LIST_RE = re.compile(r"\b(?:or|and)\b|或", re.I)
_CLOSE_FOLLOW_RE = re.compile(
    r"(?:(?:the )?submission(?: (?:window|portal|link))? |it )?(?:will )?(?:closes?|ends?)\b"
    r"|(?:提交)?(?:截止|关闭)|(?:将?于)?[\d年月日号时分秒上下午早中晚凌晨间傍点整半钟一三刻 :：-]{1,42}(?:截止|关闭)",
    re.I,
)
_DEADLINE_HEADING_RE = re.compile(
    r"(?:\bdeadline(?: extension)?|\bdue(?: date)?|截止(?:日期|时间)?)\s*[:：]?$", re.I
)
_CLAUSE_BOUNDARY_RE = re.compile(
    r"(?:[;；。]|(?<=\.)\s+(?!\d)|[,，](?!\s*\d{4}\b))\s*(?:(?:and|but|while)\s+)?"
    r"|\s+(?:and|but|while|even though|although|because)\s+|$",
    re.I,
)
_TIME_BOUNDARY_RE = re.compile(
    r"[;；。]|(?<=\.)\s+(?!\d)|\b(?:opens?|starts?|begins?|released|available)\b|开放|开始"
    r"|[,，]\s*(?:and\s+)?(?:lecture|office hours|class|tutorial|上课|答疑|讲座)"
    + "|"
    + RESULT_RELEASE.pattern,
    re.I,
)


def _month_number(word: str) -> int | None:
    """按前三字母识别月份，返回月号；不是月份返回 None。"""
    return _MONTH_BY_PREFIX.get(word[:3].lower())


def _make_date(year: int | None, month: int, day: int, reference: date) -> date | None:
    """组装并校验日期，无效返回 None。

    缺年份时用 reference 的年份；若推断结果早于 reference，且处于「12 月公告提到
    次年 1/2 月」这类学期跨年场景，则顺延一年。显式写了年份的日期不做推断。
    """
    if year is None:
        try:
            value = date(reference.year, month, day)
        except ValueError:
            return None
        if value < reference and reference.month >= 9 and value.month <= 2:
            try:
                value = date(reference.year + 1, month, day)
            except ValueError:
                return None
        return value
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _find_dated_parts(text: str, reference: date) -> list[tuple[int, date, bool]]:
    """返回位置、日期及年份是否由参考日推断，供正文和公告共用。"""
    found: dict[int, tuple[date, bool]] = {}

    def add(pos: int, value: date | None, inferred: bool = False) -> None:
        if value is not None and pos not in found:
            found[pos] = value, inferred

    for iso in _ISO_DATE_RE.finditer(text):
        add(iso.start(), _make_date(int(iso[1]), int(iso[2]), int(iso[3]), reference))
    for match in _DUE_DATE_RE.finditer(text):
        add(match.start(), _slash_date(match[1]))
    for match in _CN_DATE_RE.finditer(text):
        raw_year = match.group("year")
        add(
            match.start(),
            _make_date(
                int(raw_year) if raw_year else None,
                int(match.group("month")),
                int(match.group("day")),
                reference,
            ),
            not raw_year,
        )
    for pattern in (_MONTH_DAY_RE, _DAY_MONTH_RE):
        for match in pattern.finditer(text):
            month = _month_number(match.group("month"))
            if month is None:
                continue
            raw_year = match.group("year")
            add(
                match.start(),
                _make_date(
                    int(raw_year) if raw_year else None,
                    month,
                    int(match.group("day")),
                    reference,
                ),
                not raw_year,
            )
    return [(pos, day, inferred) for pos, (day, inferred) in sorted(found.items())]


def _find_dates(text: str, reference: date) -> list[tuple[int, date]]:
    """按出现位置返回有效日期。"""
    return [(pos, day) for pos, day, _ in _find_dated_parts(text, reference)]


def parse_announcement_date(text: str, *, reference: date | None = None) -> date | None:
    """解析公告文本里的第一个日期；缺年份时用 reference（默认今天）补全。"""
    if not text:
        return None
    dates = _find_dates(text, reference or date.today())
    return dates[0][1] if dates else None


def _event_dates(text: str, reference: date) -> Iterator[tuple[int, int, date]]:
    """给事件分句提供完整日期边界，避免在 Dec. 27 或年份前的逗号处断句。"""
    dates = _find_dates(text, reference)
    for i, (pos, day) in enumerate(dates):
        if (
            i + 1 < len(dates)
            and (overlap := _DAY_MONTH_RE.match(text, pos))
            and overlap.start("month") == dates[i + 1][0]
        ):
            # Quiz 1 December 27 中的 1 是编号。
            continue
        for pattern in (_ISO_DATE_RE, _DUE_DATE_RE, _CN_DATE_RE, _MONTH_DAY_RE, _DAY_MONTH_RE):
            if match := pattern.match(text, pos):
                yield pos, match.end(), day
                break


def _project_references(items: list[DueItem]) -> list[DueItem]:
    """公告明确写出组合入口时，将同项目同日的报告简称作为补充依据。

    只在本课程公告内部比对。入口名、项目名和交付物都必须匹配，候选不唯一
    时保留各行，不把同日的视频或其他项目并入报告。
    """
    result = list(items)
    linked: set[int] = set()
    for index, item in enumerate(items):
        if item.kind != "assignment" or not item.due_date:
            continue
        scope, sep, name = item.title.partition(" · ")
        if not sep or not _PROJECT_SCOPE.fullmatch(scope) or not _PAPER_RE.fullmatch(name):
            continue
        destination = re.compile(
            rf"{re.escape(scope)}\s*[-–—:：]\s*{re.escape(name)}(?:\s+(?:and|&)\s+.+)?", re.I
        )
        candidates = [
            n
            for n, other in enumerate(items)
            if other.kind == "assignment"
            and other.due_date == item.due_date
            and destination.fullmatch(other.title)
        ]
        if len(candidates) == 1:
            n = candidates[0]
            target = result[n]
            result[n] = replace(
                target,
                evidence=tuple(dict.fromkeys((*target.evidence, *item.evidence))),
                deadline_evidence=tuple(
                    dict.fromkeys((*target.deadline_evidence, *item.deadline_evidence))
                ),
            )
            linked.add(index)
    return [item for i, item in enumerate(result) if i not in linked]


def parse_announcement_due_items(
    entries: list[dict[str, str]],
    course: Course,
    *,
    today: date | None = None,
    changes: list[EventChange] | None = None,
) -> list[DueItem]:
    """把公告里可预期的日期整理成待办条目。

    两类来源：

    - **测验 / 考试**：先逐场匹配编号和日期，再分别过滤过期事件；
    - **作业截止**：识别作业编号、项目阶段、论文或报告名。只有提交动作、
      交付对象和期限而缺少可靠名称时，保留原文并标为待核对。

    七天回看限制仅适用于测验和考试，已过期的明确作业日期仍用于核对历史记录。
    """
    day = today or date.today()
    oldest = day - timedelta(days=PAST_EVENT_RETENTION_DAYS)
    schedule = events.Schedule()
    items: list[DueItem] = []
    seen: dict[tuple[str, date | None, str], int] = {}
    for entry in entries:
        title = _clean_announcement_text(str(entry.get("title") or "")).replace("\n", " ").strip()
        body = _clean_announcement_text(str(entry.get("body_markdown") or entry.get("body") or ""))
        if not title and not body:
            continue
        posting = _find_dated_parts(str(entry.get("posted_on") or ""), day)
        posted = posting[0][1] if posting else None

        if not _EVALUATION_RE.search(title):
            schedule.read(
                _announcement_text(title),
                _announcement_text(body),
                posted,
                lambda text, reference=posted or day: _event_dates(text, reference),
                len(items),
            )

        # 同一公告里的同名交付物先收齐日期再去重，以免不同日期的同一时刻互相覆盖。
        assignments: dict[tuple[str, bool], list[DeadlineEvidence]] = {}
        for label, deadline in _extract_assignment_deadlines(title, body, posted or day):
            due_date = deadline.day
            if due_date and deadline.year_inferred:
                if posting and not posting[0][2]:
                    deadline = replace(deadline, year_inferred=False)
                else:
                    due_date = content_day(course.title, day, due_date)
                    deadline = replace(deadline, day=due_date)
            # 相同的 Reminder 标题可能对应不同交付物，不可仅按公告标题合并勾选。
            name = label or f"未命名提交 · {deadline.text}"
            assignments.setdefault((name, label is None), []).append(deadline)
        for (label, uncertain), stamps in assignments.items():
            days = {stamp.day for stamp in stamps}
            due_date = stamps[0].day if len(days) == 1 else None
            for stamp in stamps:
                _append_announcement_item(
                    items,
                    seen,
                    course,
                    label,
                    due_date,
                    "assignment",
                    stamp,
                    title,
                    uncertain=uncertain,
                )
    # 在去重和回看过滤之前先处理改期。较早的场次过期不应影响后面的编号与日期。
    for position, event in reversed(schedule.resolve(oldest, changes)):
        items.insert(
            position,
            DueItem(
                course.bb_id,
                course.code,
                course.title,
                event.title,
                event.day,
                kind=event.kind,
                sources=("announcement",),
            ),
        )
    return [resolve_deadline(item) for item in _project_references(items)]


def _append_announcement_item(
    items: list[DueItem],
    seen: dict[tuple[str, date | None, str], int],
    course: Course,
    label: str,
    due_date: date | None,
    kind: str,
    deadline: DeadlineEvidence | None = None,
    title: str = "",
    *,
    uncertain: bool = False,
) -> None:
    """同日同名作业只列一次，但保留不同公告的时间依据，避免漏掉时刻冲突。"""
    key = (kind, due_date, label.casefold())
    evidence = (_announcement_text(title)[:240],) if title else ()
    video = label.endswith(" · 视频提交")
    if key in seen:
        index = seen[key]
        item = items[index]
        if deadline and (video or " · " in label and _PROJECT_SCOPE.match(label)):
            # 同一项目可能有多条不同交付说明，不按时间去重原文。
            items[index] = replace(
                item,
                evidence=tuple(dict.fromkeys((*item.evidence, *evidence))),
                deadline_evidence=tuple(dict.fromkeys((*item.deadline_evidence, deadline))),
            )
            return
        # 标题常只有日期，正文才有时刻。同日同名的重复说明优先保留含时刻的原句。
        by_time = {
            (stamp.day, stamp.time, stamp.clock_unparsed): stamp for stamp in item.deadline_evidence
        }
        if deadline:
            when = deadline.day, deadline.time, deadline.clock_unparsed
            prior = by_time.get(when)
            if not prior or (prior.year_inferred and not deadline.year_inferred):
                by_time[when] = deadline
            if any(day == deadline.day and clock for day, clock, _ in by_time):
                by_time.pop((deadline.day, "", False), None)
        items[index] = replace(
            item,
            evidence=tuple(dict.fromkeys((*item.evidence, *evidence))),
            deadline_evidence=tuple(by_time.values()),
        )
        return
    seen[key] = len(items)
    reasons = ("公告未明确作业名称，请核对交付要求",) if uncertain else ()
    if video:
        reasons = (_VIDEO_NOTE,)
    items.append(
        DueItem(
            course_id=course.bb_id,
            course_code=course.code,
            course_title=course.title,
            title=label,
            due_date=due_date,
            kind=kind,
            sources=("announcement",),
            evidence=evidence,
            deadline_evidence=(deadline,) if deadline else (),
            review_reasons=reasons,
        )
    )


def _clean_assignment_label(text: str) -> str:
    """把抽到的作业名压成一行，并截掉后面的谓语与标点。"""
    label = re.sub(r"\s+", " ", text).strip(" -—:：*。.,;")
    label = _ASSIGNMENT_TAIL_RE.sub("", label)
    return label.strip(" -—:：*。.,;")


def _numbered_tasks(text: str) -> list[str]:
    """仅紧邻的并列编号共享日期。提交动作前的背景示例和动作后的参考材料不参与。"""
    matches = list(_TASK_NUMBER.finditer(text))
    if not matches:
        return []
    if action := SUBMIT.search(text):
        after = [m for m in matches if m.start() >= action.end()]
        if after:
            matches = after
    names = [matches[0][0]]
    for left, right in pairwise(matches):
        if not events.EVENT_JOIN.fullmatch(text[left.end() : right.start()]):
            break
        names.append(right[0])
    return [project_stage(name, full=True) or _clean_assignment_label(name) for name in names]


def _project_labels(scope: str, request: str) -> list[str]:
    """区分独立提交的报告与视频。打包提交时，压缩包内文件不单独建项。"""
    # “看完视频后交报告”只交报告，反过来亦然。被动句和中文把字句的交付物可在动作前。
    action = SUBMIT.search(request)
    separate = bool(
        re.search(r"\bseparately\b|另行|单独", request, re.I)
        or (action and SUBMIT.search(request, action.end()))
    )
    if action:
        after = request[action.end() :]
        if _PROJECT_VIDEO.search(after) or _PROJECT_REPORT.search(after):
            request = after
    video = _PROJECT_VIDEO.search(request)
    paper = _PROJECT_REPORT.search(request)
    # 单份视频可要求以压缩包格式提交，整包交付则保持项目入口。
    if (
        not separate
        and re.search(r"\b(?:zip|archive)\b|压缩包", request, re.I)
        and (
            (video and paper)
            or not re.search(r"\bas (?:a |an )?(?:zip|archive)\b|打包成", request, re.I)
        )
    ):
        return []
    if video and paper:
        first, second = sorted((video, paper), key=lambda m: m.start())
        middle = request[first.end() : second.start()]
        if not separate and not re.fullmatch(
            r"[\s,，、]*(?:and|&|和|与|及)\s*(?:(?:the|your)\s+)?", middle, re.I
        ):
            return [f"{scope} · 视频提交" if first is video else f"{scope} · {paper[0]}"]
    labels = []
    if video:
        labels.append(f"{scope} · 视频提交")
    if paper:
        labels.append(f"{scope} · {paper[0]}")
    return labels


def _assignment_labels(line: str, previous: str, title: str) -> list[str]:
    """同句的明确入口或编号优先。仅在本句缺少名称时才向前寻找小节或公告标题。"""
    if links := _ASSIGNMENT_LINK.findall(line):
        return [name.strip() for name in links]

    # 截止时间后的扣分说明可能再提到报告等名称，不能用它取代前一行的提交入口。
    lead = re.split(r"(?<=\.)\s+(?!\d)|[。；;]", line, maxsplit=1)[0]
    if _CLOSING_RE.search(lead):
        line = lead

    # “请提交视频”与“截止时间”可分行，但不可复用前一条已带日期的入口。
    request = line
    if not (
        SUBMIT.search(line)
        or _TASK_NUMBER.search(line)
        or _PROJECT_VIDEO.search(line)
        or _PROJECT_REPORT.search(line)
    ):
        if links := _ASSIGNMENT_LINK.findall(previous):
            return [name.strip() for name in links]
        request = previous
    elif _ASSIGNMENT_LINK.search(previous):
        previous = ""

    for source in dict.fromkeys((line, previous, title)):
        if not source or _ADMIN_DEADLINE_RE.search(source):
            continue
        if names := _numbered_tasks(source):
            result = []
            for name in names:
                parts = _project_labels(name, request) if "project" in name.casefold() else []
                result.extend(parts or [name])
            return result
        if (
            source == title
            and (scope := _PROJECT_SCOPE.search(title))
            and (not _PAPER_RE.search(title) or _PROJECT_VIDEO.search(request))
            and (labels := _project_labels(scope[0], request))
        ):
            return labels

    for source in (title, line, previous):
        if _ADMIN_DEADLINE_RE.search(source):
            continue
        if (match := _ASSIGNMENT_TOPIC_RE.search(source)) and (
            label := _clean_assignment_label(match.group(0))
        ):
            return [label]
        if match := _PAPER_RE.search(source):
            return [match[0]]
        if match := re.fullmatch(
            r"(论文|报告|paper|essay|report)(?:提交(?:通知|要求)?| submission)?", source, re.I
        ):
            return [match[1]]
    return []


def _announcement_text(text: str) -> str:
    """公告证据只保留可读文本，不传递链接里的临时参数。"""
    plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text).replace("**", "")
    plain = re.sub(r"(?:https?://|/webapps/|/bbcswebdav/)\S+", "", plain, flags=re.I)
    return plain.strip()


def _isolate_clauses(line: str, marker: re.Pattern[str], boundary: str) -> Iterator[str]:
    """只在命中标记的分句两侧切开，保留相邻的作业片段及其原始标点。"""
    if not marker.search(line):
        yield line
        return
    # before 和 after 指向上一个分隔符的两端，start 指向尚未输出的原文开头。
    start = before = after = 0
    for sep in re.finditer(boundary + r"|$", line, re.I):
        fragment = line[after : sep.start()]
        if marker.search(fragment):
            if clause := line[start:before].strip():
                yield clause
            yield fragment.strip()
            start = sep.end()
        before, after = sep.span()
    if clause := line[start:].strip():
        yield clause


# 学生经已发布的入口提交时，发布说明只是修饰语。它本身的日期不能成为交付时间。
_CHANNEL_NOTE = re.compile(
    r"\b(?:via|using|through|at|to)\s+(?:the\s+)?(?:submission|upload) (?:link|portal)\s+"
    r"(?:(?:that|which)\s+(?:is|was|has been)\s+)?(?:posted|shared|released|published|uploaded|available)\b"
    r".*?(?=\b(?:by|before|until|due|deadline|no later than)\b|[;；。]|(?<=\.)\s+(?!\d)|$)"
    r"|(?:通过|使用)(?:(?:老师|教师|助教|我们)(?:已)?(?:发布|提供|发送)的(?:提交|上传)(?:链接|入口)"
    r"|(?:已)?(?:发布|提供)的(?:提交|上传)(?:链接|入口))",
    re.I,
)


def _without_channel(text: str) -> str:
    """留下原文位置，便于后续从原句提取依据。"""
    if not _TEACHER_UPLOAD.search(text) or not is_student_request(text):
        return text
    return _CHANNEL_NOTE.sub(lambda m: " " * len(m[0]), text)


def _excluded_notice(text: str) -> bool:
    """排除免交、说明示例和教学资料发布。学生提交自己的答案仍是有效动作。"""
    if NEGATED.search(text) or EXAMPLE.search(text) or _NON_DELIVERY.search(_without_channel(text)):
        return True
    # “submit your solutions to ...” 中答案是交付物。反过来的“答案：请提交”可能是原题引用。
    reference = _REFERENCE_NOTICE.search(text)
    if not reference:
        return False
    own = _OWN_SOLUTION.search(text)
    return not (own and own.start() < reference.start() < own.end())


def _deadline_clauses(line: str, reference: date) -> Iterator[str]:
    """先隔离无关日期，避免它们承接前句的交付对象或单独生成截止日。"""
    if not _OTHER_TIMING.search(line):
        yield from _delivery_clauses(line)
        return
    # 逗号后另起一个完整日期时，后半句可能是独立交付。英文日期中的年份和时刻仍留在原句。
    boundary = (
        r"[;；。]|(?<=\.)\s+(?!\d)|[,，](?!\s*(?:\d|at\b|on\b))"
        rf"|[,，](?=\s*(?:{_CN_DATE_RE.pattern}|{_ISO_DATE_RE.pattern}|{_DUE_DATE_RE.pattern}))"
        r"|\s+(?:and|but|while|even though|although|because|despite|since)\s+"
    )
    for part in _isolate_clauses(line, _OTHER_TIMING, boundary):
        if other := _OTHER_TIMING.search(part):
            # 原日期有时和拒绝延期或讲座改期的说明连写，不能一起丢掉。
            part = part[: other.start()].strip()
            if not is_student_request(part) and not _find_dated_parts(part, reference):
                continue
        yield from _delivery_clauses(part)


def _delivery_clauses(line: str) -> Iterator[str]:
    """有多种要求时隔离各自的日期。其余通知保留原文，包括截止时间后的扣分说明。"""
    if not (
        _ADMIN_DEADLINE_RE.search(line) or _REFERENCE_NOTICE.search(line) or _excluded_notice(line)
    ):
        yield line
        return
    # 保留 Dec. 27, 2026, at 23:59 等日期，单独处理夹在作业要求间的事务通知。
    boundary = r"，|,(?!\s*(?:\d|at\b|on\b))|\s+(?:and|but|while)\s+"
    for sentence in re.split(r"[;；。]|(?<=\.)(?<!e\.g\.)\s+(?!\d)", line):
        for clause in _isolate_clauses(sentence, _ADMIN_DEADLINE_RE, boundary):
            # 教师发资料与学生提交可能用 and 连接，示例中的操作不能单独变成任务。
            if EXAMPLE.search(clause):
                yield clause
                continue
            for part in _isolate_clauses(clause, _NON_DELIVERY, boundary):
                pieces = [part]
                if _REFERENCE_NOTICE.search(part):
                    # 只在新的明确作业主语前切分，避免把答案中的操作示例变成新作业。
                    pieces = re.split(
                        r"\s+(?:and|but|while)\s+(?=(?:assignment|hw|homework|lab|project)\s*#?\d)",
                        part,
                        flags=re.I,
                    )
                for piece in pieces:
                    yield from _isolate_clauses(piece, NEGATED, CLAUSE_BREAK)


def _deadline_fragments(
    line: str, reference: date, *, split_tasks: bool = False
) -> Iterator[tuple[str, str]]:
    """只在另一份日期或改期说明前断开，避免拆散英文月日、年份和同日多个时刻。"""
    start = 0
    separator = " "
    for sep, following in pairwise(_CLAUSE_BOUNDARY_RE.finditer(line)):
        next_part = line[sep.end() : following.start()]
        shared = split_tasks and _SHARED_TASK.match(line, sep.start())
        # “submit the report by … and the slides by …” 的后半句共用提交动作。
        if (
            not shared
            and re.search(r"\band\b", sep[0], re.I)
            and _DELIVERY_SUBJECT_RE.search(next_part)
            and re.search(r"\b(?:by|before)\b", next_part, re.I)
            and not ACTION.search(next_part)
        ):
            continue
        # 关闭语句可能仅有时刻，或把日期放在星期后的逗号之后。
        # 迟交扣分条款也会提及 deadline，单凭这个词不能截断原文。
        previous = line[start : sep.start()]
        if not (
            _DATE_CHANGE_RE.search(next_part)
            or _find_dated_parts(next_part, reference)
            or (
                _CLOSING_RE.search(next_part)
                and (_OPENING_RE.search(previous) or extract_times(next_part))
            )
        ):
            continue
        if not _find_dated_parts(previous, reference):
            continue
        yield separator, previous.strip()
        # 保留连词作为可核对的原文，后句只承接动作，不承接日期、时刻或作业入口。
        separator = " " if shared else sep[0]
        start = sep.start() if shared else sep.end()
    yield separator, line[start:].strip()


# 只续接整行的时刻，防止把 “At 8 PM we meet ...” 或成绩发布时间归给上一行。
_CLOCK_LINE = re.compile(
    r"(?:at\s+)?(?:[0-9:：. \t]+(?:[ap]\.?\s*m\.?|noon)?|noon|midday|midnight|"
    r"[零〇一二两三四五六七八九十\d上下午早晨晚间傍凌正中午夜点时刻钟整半分秒 :：]+)"
    r"(?:\s*[(（]?(?:UTC|GMT|HKT|CST|Hong Kong time|北京时间)(?:[+-]\d{1,2}(?::\d\d)?)?[)）]?)?[。.，,]?",
    re.I,
)


def _continues_deadline(previous: str, text: str, reference: date) -> bool:
    """带有明确主语的改期说明只能接在同一交付物之后，不能借用上一句的作业名。"""
    if (
        _CLOCK_LINE.fullmatch(text)
        and (extract_times(text) or has_unparsed_clock(text))
        and not previous.endswith(("。", ".", ";", "；"))
        and (dates := _find_dates(previous, reference))
        and not _TIME_BOUNDARY_RE.search(previous, dates[-1][0])
        and not extract_times(previous[dates[-1][0] :])
        and not has_unparsed_clock(previous[dates[-1][0] :])
    ):
        return True
    if _OPENING_RE.search(previous) and _CLOSE_FOLLOW_RE.match(text):
        return True
    if change := _DATE_CHANGE_RE.search(text):
        prefix = text[: change.start()].strip()
        if _CLASS_SUBJECT_RE.match(prefix):
            return False
        if _CHANGE_PREFIX_RE.fullmatch(prefix):
            return True
        subjects = _DELIVERY_SUBJECT_RE.findall(prefix.casefold())
        return bool(subjects) and subjects == _DELIVERY_SUBJECT_RE.findall(previous.casefold())
    return bool(_DEADLINE_HEADING_RE.search(previous) and _find_dated_parts(text, reference))


def _deadline_groups(
    lines: list[str], reference: date, *, split_tasks: bool = False
) -> Iterator[str]:
    """公告和正文共用。只有明确承接的关闭或改期说明才和上一句一起解析。"""
    previous = ""
    for line in lines:
        for separator, text in _deadline_fragments(line, reference, split_tasks=split_tasks):
            if not text:
                continue
            if (
                previous
                and ACTION.search(previous)
                and not _ADMIN_DEADLINE_RE.search(previous)
                and _continues_deadline(previous, text, reference)
            ):
                previous += separator + text
                continue
            if previous:
                yield previous
            previous = text
    if previous:
        yield previous


# 项目截止清单的表头提供交付语境。只接受“交付物 — [星期] 日期”的紧邻结构，
# 不从资料发布日或后一句关于入口的通知推测截止日期。
_LIST_HEADING = re.compile(r"\b(?:submission )?deadlines?\b|提交截止", re.I)
_LIST_ITEM = re.compile(
    rf"^(?:[-*•]\s*)?(?:{_PAPER_RE.pattern}|{_PROJECT_VIDEO.pattern})\s*[-–—:：]\s*"
    r"(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?",
    re.I,
)


def _deadline_stamps(
    text: str,
    reference: date,
    *,
    source: str = "announcement",
    source_url: str = "",
    deadline_list: bool = False,
    shared: bool = False,
) -> Iterator[DeadlineEvidence]:
    """改期取新日期，开放与关闭并列时取关闭日期。时刻只从对应分句读取。"""
    original = text
    text = _without_channel(text)
    request = ACTION.search(text)
    if shared and not request:
        request = _SHARED_TASK.match(text)
    if deadline_list and not request and (listed := _LIST_ITEM.match(text)):
        parts = _find_dated_parts(text, reference)
        if parts and parts[0][0] == listed.end():
            request = listed
    changes = list(_DATE_CHANGE_RE.finditer(text))
    change = changes[-1] if changes else None
    if not request:
        if not change:
            return
        subject = text[: change.start()].strip()
        if _CLASS_SUBJECT_RE.match(subject) or not (
            _CHANGE_PREFIX_RE.fullmatch(subject) or _WORK_OBJECT_RE.search(subject)
        ):
            return
    opening = _OPENING_RE.search(text)
    marker = _CLOSING_RE.search(text, opening.end() if opening else 0)
    if not marker and opening:
        # 仅有开放日期不能生成截止日。
        marker = _CLOSING_RE.search(text) or re.search(r"\b(?:by|before|until)\b", text, re.I)
        if not marker:
            return
    marker = change or marker or request
    assert marker
    dates = _find_dated_parts(text, reference)
    # 原句中尚有旧日期和时刻时也必须明确作废。
    if change and (
        _UNSCHEDULED_RE.match(text[change.end() :])
        or (
            not any(pos >= change.end() for pos, _, _ in dates)
            and not extract_times(text[change.end() :])
        )
    ):
        yield DeadlineEvidence(
            source, None, original[max(0, change.start() - 120) :][:320], url=source_url
        )
        return
    if not dates:
        return
    # 英文通常先写截止词，中文也可能「于 12 月 27 日 23:59 前提交」。
    index = next((i for i, (pos, _, _) in enumerate(dates) if pos >= marker.end()), -1)
    if index == -1:
        index = len(dates) - 1
        if not (change or opening) and _DATE_LIST_RE.search(text, dates[0][0], dates[-1][0]):
            # “于 27 日或 28 日前提交”的动词在两个备选日期之后。
            index = 0
        if change or (not index and opening and opening.start() < marker.start()):
            # 共用同一天，开放时刻和改期前的时刻都不属于新的截止时间。
            start = marker.end()
            if not change and opening and marker[0] in ("截止", "关闭"):
                # “上午8点开放提交，晚上8点截止”里时刻在截止词前，限于最后一个分句。
                tail = text[opening.end() : marker.start()]
                if part := re.search(r"[,，。；;]\s*([^,，。；;]+)$", tail):
                    start = opening.end() + part.start(1)
        else:
            start = dates[index][0] if index else 0
    else:
        start = marker.end()
    for i in range(index, len(dates)):
        pos, due, inferred = dates[i]
        end = dates[i + 1][0] if i + 1 < len(dates) else len(text)
        if stop := _TIME_BOUNDARY_RE.search(text, max(start, pos), end):
            end = stop.start()
        # 摘录保留改期前后的完整上下文，不能再用整段摘录反推时刻。
        excerpt = original[max(0, pos - 220) :][:320]
        segment = text[start:end]
        uncertain = has_unparsed_clock(segment)
        for clock in extract_times(segment) or ("",):
            yield DeadlineEvidence(
                source,
                due,
                excerpt,
                clock,
                source_url,
                year_inferred=inferred,
                clock_unparsed=uncertain,
            )
        if stop or not _DATE_LIST_RE.search(text, pos, end):
            break
        start = end


def _notice_context(title: str) -> str | None:
    """资料标题不能把题面原有期限变为待办，也不能挡住另一份作业的发布。"""
    ref = _REFERENCE_TITLE.search(title)
    if not ref or (is_student_request(title) and _OWN_SOLUTION.search(title)):
        return title
    # 保留明确的交付小节。不要让第一份已发布答案的作业给下一份作业命名。
    if section := re.search(r"(?:\band\b|[&、，]|以及|及|与)\s*(.+)$", title[ref.end() :], re.I):
        subject = section[1]
        if _ASSIGNMENT_NUMBERED_RE.search(subject) or re.search(
            r"\bsubmission\b|提交(?:要求|方式|时间|说明)", subject, re.I
        ):
            return subject if _ASSIGNMENT_NUMBERED_RE.search(subject) else title
    if re.search(r"\bsubmission template\b|提交模板", title, re.I):
        return title
    return None


def _notice_clauses(title: str, lines: list[str], reference: date) -> list[str]:
    """免交和示例不提供日期。仅豁免特定副本时，保留前一句独立的必交要求。"""
    parts: list[str] = []
    waiver = ""
    for line in [title, *lines]:
        # 带引号的入口只约束本句。后一句若单写截止时间，仍可从上一句取回名称。
        sentences = (
            re.split(r"(?<=\.)\s+(?!\d)|(?<=[。；;])\s*", line)
            if _ASSIGNMENT_LINK.search(line)
            else [line]
        )
        for part in (
            part for sentence in sentences for part in _deadline_clauses(sentence, reference)
        ):
            if not _excluded_notice(part):
                if waiver and independent_requirement(part, waiver):
                    # 允许“免交纸质版。PDF due ...”，不允许将同一份免交件重新激活。
                    parts.pop()
                elif (
                    waiver
                    and SUBMIT.search(waiver)
                    and _CLOSING_RE.search(part)
                    and not is_student_request(part)
                    and not re.match(r"(?:is|are|will be)\s+(?:now\s+)?due\b", part, re.I)
                ):
                    # 即使复述完整标题，也不能靠同一免交件的日期重新生成待办。
                    waiver = ""
                    continue
                waiver = ""
                parts.append(part)
                continue
            waiver = part if NEGATED.search(part) else ""
            if (
                parts
                and waiver
                and different_copy(parts[-1], part)
                and is_student_request(parts[-1])
                and not _find_dates(parts[-1], reference)
                and not _ASSIGNMENT_NUMBERED_RE.search(part)
            ):
                waiver = ""
                continue
            parts.append("。")
    return parts


def _extract_assignment_deadlines(
    title: str, body: str, reference: date
) -> Iterator[tuple[str | None, DeadlineEvidence]]:
    """从正文或标题中抽取明确的作业截止时间和依据。"""
    previous = ""
    original = _announcement_text(title)
    heading = _notice_context(original)
    # 资料公告中可以另行发布新编号作业。即使存在新编号，也不复活原题引用的旧日期。
    source = _ASSIGNMENT_NUMBERED_RE.search(original) if heading != original else None
    if heading is None and not source:
        return
    title = heading or ""
    # 同一公告可逐句发布多份作业或交付要求，保留日期缩写。
    lines = re.split(
        r"\n+|(?<=[.;])\s+(?=(?:homework|hw|assignment|(?:final )?project|lab)\s*(?:#?\d|part\b))",
        _announcement_text(body),
        flags=re.I,
    )
    deadline_list = bool(_LIST_HEADING.search(title))
    excerpts: dict[str, str] = {}
    if deadline_list:
        for line in lines:
            if not _LIST_ITEM.match(line):
                continue
            # 无日期的后续入口说明仍留在原文中，但不得参与时间解析。
            parts = list(_deadline_clauses(line, reference))
            if (
                len(parts) == 2
                and _TEACHER_UPLOAD.search(parts[1])
                and not (_find_dates(parts[1], reference) or extract_times(parts[1]))
            ):
                excerpts[parts[0]] = line.strip()[:320]
    clauses = _notice_clauses(title, lines, reference)
    for text in _deadline_groups(clauses, reference, split_tasks=True):
        context, previous = previous, text
        if _ADMIN_DEADLINE_RE.search(text) or text == "。":
            continue
        if source:
            task = _ASSIGNMENT_NUMBERED_RE.search(text) or _ASSIGNMENT_NUMBERED_RE.search(context)
            if (not task and not title) or (task and task[0].casefold() == source[0].casefold()):
                continue
        if _ADMIN_DEADLINE_RE.search(context) and not _WORK_OBJECT_RE.search(text):
            continue
        if context == "。" and not (
            SUBMIT.search(text)
            or _ASSIGNMENT_NUMBERED_RE.search(text)
            or _PAPER_RE.search(text)
            or re.match(r"(?:is|are|will be)\s+(?:now\s+)?due\b", text, re.I)
        ):
            continue
        shared = bool(
            _SHARED_TASK.match(text) and ACTION.search(context) and _find_dates(context, reference)
        )
        for stamp in _deadline_stamps(text, reference, deadline_list=deadline_list, shared=shared):
            if text in excerpts:
                stamp = replace(stamp, text=excerpts[text])
            section = "" if _find_dates(context, reference) else context
            if labels := _assignment_labels(text, section, title):
                for label in labels:
                    yield label, stamp
                continue
            # “请上传代码”和“截止时间”可以分两行写。没有明确名称时，
            # 须有交付动作和对象，不能仅凭 Reminder 和一行日期产生待办。
            request = text
            if (
                not SUBMIT.search(text)
                and _CLOSING_RE.search(text)
                and not _find_dates(context, reference)
            ):
                request = f"{context} {text}".strip()
            if SUBMIT.search(request) and _UNNAMED_WORK.search(request):
                if request != text:
                    stamp = replace(stamp, text=f"{context[:100]} {stamp.text}")
                yield None, stamp


def _clean_announcement_text(value: str) -> str:
    """归一文本：压缩行尾空白，但保留段落和列表产生的换行。"""
    text = value.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def build_announcements_markdown(course_title: str, entries: list[dict[str, str]]) -> str:
    """把结构化公告条目渲染为 ``announcements.md`` 内容。"""
    lines = [f"# {course_title} — 公告", ""]
    for entry in entries:
        title = _clean_announcement_text(entry.get("title", "")).replace("\n", " ") or "(无标题)"
        posted_on = _clean_announcement_text(entry.get("posted_on", "")).replace("\n", " ")
        body = _clean_announcement_text(entry.get("body_markdown") or entry.get("body", ""))
        posted_by = _clean_announcement_text(entry.get("posted_by", ""))

        lines.extend([f"## {title}", ""])
        if posted_on:
            lines.extend([f"> {posted_on}", ""])
        if body:
            lines.extend([body, ""])
        if posted_by:
            lines.extend([f"> {posted_by.replace(chr(10), chr(10) + '> ')}", ""])
    return "\n".join(lines).rstrip() + "\n"


_ANNOUNCEMENT_URL = (
    f"{BASE}/webapps/blackboard/execute/announcement?method=search&context=mybb&viewChoice=3"
)
_ANNOUNCEMENT_COURSE_CODE_RE = re.compile(r"[A-Z]{3,4}\d{4}[A-Z]?")


class _PendingAnnouncements(TypedDict):
    entries: list[dict[str, str]]
    expected: int


# 重绘时只跟踪交付线索的类型，不记录具体日期、时刻或句子。允许正常补全、改写与改期。
_DELIVERY_SIGNALS = {
    "printed": re.compile(r"\b(?:hard|printed|paper) cop(?:y|ies)\b|纸质版|纸本", re.I),
    "digital": re.compile(r"\b(?:soft|digital|electronic) cop(?:y|ies)\b|电子版", re.I),
    "format": re.compile(r"\b(?:pdf|docx?|latex|zip)\b|\d+\s*(?:字|页|words?|pages?)", re.I),
    "report": _PROJECT_REPORT,
    "video": _PROJECT_VIDEO,
    "code": re.compile(r"\bsource code\b|源代码|源码", re.I),
}


def body_evidence(text: str) -> tuple[str, ...]:
    """保留同一条目正文中曾出现的交付、日期和钟点，避免非空残页通过检查。"""
    signals: list[str] = []
    if ACTION.search(text) or _DATE_CHANGE_RE.search(text):
        signals.append("action")
        signals.extend(key for key, pattern in _DELIVERY_SIGNALS.items() if pattern.search(text))
    if any(char.isdigit() for char in text):
        signals.extend("date" for _ in {day for _, day in _find_dates(text, date.today())})
    signals.extend("clock" for _ in extract_times(text))
    return tuple(signals)


def announcement_keys(
    entries: list[dict[str, str]], *, evidence_for: Callable[[str], tuple[str, ...]] | None = None
) -> Iterator[tuple[str, ...]]:
    """同名公告可重复。允许正文稍后出现或改期，已加载的正文不能再变空。"""
    for entry in entries:
        yield ("row",)
        target = _announcement_target_key(_posted_to(entry))
        if not target:
            continue
        title = " ".join((entry.get("title") or "").split())
        posted = " ".join((entry.get("posted_on") or "").split())
        body = (entry.get("body_markdown") or entry.get("body") or "").strip()
        identities: list[tuple[str, ...]] = [(target,)]
        if title:
            identities.append((target, title))
        if posted:
            identities.append((target, "posted", posted))
            if title:
                identities.append((target, "title", title, posted))
        # 只有同一次页面读取和局部重试共用这些线索。独立复查允许明确改期或取消。
        evidence = evidence_for(body) if evidence_for and body else ()
        for key in identities:
            yield ("notice", *key)
            if body:
                yield ("body", *key)
                for signal in evidence:
                    yield ("evidence", signal, *key)


def scrape_announcement_entries(page: Page) -> list[dict[str, str]]:
    """抓取「我的公告」全局页的结构化条目（不落盘；失败抛异常，由调用方处理）。"""
    resp = page.goto(_ANNOUNCEMENT_URL, wait_until="domcontentloaded", timeout=20000)
    _check_module_location(page)
    if resp and resp.status >= 400:
        raise http_error(resp.status)
    settled = _wait_for_content(page, "#announcementList > li", 1000, settle_ms=0)
    # 经典版公告页的 li 本身没有 announcement class；唯一可靠的容器是列表本身。
    script = """els => {
                const root = document.querySelector('#announcementList') ||
                    document.querySelector('#announcementForm');
                if (!root) return null;
                const rows = els.filter(li => !li.matches('.noItems'));
                const empty = [...root.querySelectorAll(':scope > .noItems')].some(visibleHint);
                const pending = initial || root.closest('[aria-busy=true]') || root.querySelector('[aria-busy=true]') ||
                    !!rows.length === empty ||
                    rows.some((li, i) =>
                        !li.querySelector('h3') || !li.querySelector('.details .vtbegenerated') ||
                        (li.hasAttribute('aria-setsize') && Number(li.getAttribute('aria-setsize')) !== rows.length) ||
                        (li.hasAttribute('aria-posinset') && Number(li.getAttribute('aria-posinset')) !== i + 1)
                    );
                const toMarkdown = root => {
                    const render = node => {
                        if (!node) return '';
                        if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
                        if (node.nodeType !== Node.ELEMENT_NODE) return '';
                        const tag = node.tagName.toLowerCase();
                        const content = Array.from(node.childNodes).map(render).join('');
                        if (tag === 'br') return '\\n';
                        if (tag === 'p') return content.trim() + '\\n\\n';
                        if (tag === 'a') {
                            const label = content.trim();
                            return node.href
                                ? '[' + (label || node.href) + '](' + node.href + ')'
                                : label;
                        }
                        if (tag === 'img') {
                            const alt = (node.getAttribute('alt') || '公告图片').trim();
                            return node.src ? '![' + alt + '](' + node.src + ')' : '';
                        }
                        if (tag === 'strong' || tag === 'b') return '**' + content.trim() + '**';
                        if (tag === 'em' || tag === 'i') return '*' + content.trim() + '*';
                        if (tag === 'code') return '`' + content.trim() + '`';
                        if (tag === 'ul' || tag === 'ol') {
                            const ordered = tag === 'ol';
                            const start = Number.parseInt(node.getAttribute('start') || '1', 10) || 1;
                            let index = 0;
                            return Array.from(node.children)
                                .filter(child => child.tagName && child.tagName.toLowerCase() === 'li')
                                .map(li => {
                                    const prefix = ordered ? (start + index++) + '. ' : '- ';
                                    const item = render(li).trim().replace(
                                        /\\n/g, '\\n' + ' '.repeat(prefix.length)
                                    );
                                    return prefix + item + '\\n';
                                }).join('') + '\\n';
                        }
                        if (tag === 'li') return content.trim() + '\\n';
                        if (tag === 'hr') return '\\n---\\n\\n';
                        return content;
                    };
                    return render(root)
                        .replace(/[ \\t]+\\n/g, '\\n')
                        .replace(/\\n{3,}/g, '\\n\\n')
                        .trim();
                };
                const entries = rows.map(li => {
                    const details = li.querySelector('.details');
                    const body = details?.querySelector('.vtbegenerated');
                    const info = li.querySelector('.announcementInfo');
                    const infoLines = Array.from(info?.querySelectorAll('p') || [])
                        .map(p => (p.innerText || '').trim()).filter(Boolean);
                    const postedToLine = infoLines.find(
                        line => line.toLowerCase().startsWith('posted to:')
                    ) || '';
                    const postedTo = postedToLine.includes(':')
                        ? postedToLine.slice(postedToLine.indexOf(':') + 1).trim()
                        : '';
                    return {
                        title: (li.querySelector('h3.item, h3')?.innerText || '').trim(),
                        posted_on: (details?.querySelector('p')?.innerText || '').trim(),
                        body_markdown: body ? toMarkdown(body) : '',
                        posted_by: infoLines.join('\\n'),
                        posted_to: postedTo,
                    };
                });
                if (!pending) return entries;
                // 加载占位、空态和模板行不能当作已见公告。
                let expected = 0;
                const known = entries.filter((entry, i) => {
                    if (!entry.posted_to || !(entry.title || entry.body_markdown)) return false;
                    expected = Math.max(expected, Number(rows[i].getAttribute('aria-setsize')) || 0,
                        Number(rows[i].getAttribute('aria-posinset')) || 0);
                    return true;
                });
                return {entries: known, expected};
            }"""
    script = list_snapshot(script)
    tracker = read_coverage()
    problem = ""

    @lru_cache(maxsize=256)
    def evidence_for(body: str) -> tuple[str, ...]:
        text = _announcement_text(body)
        signals = body_evidence(text)
        if "date" not in signals:
            return signals

        # 同日的课程和测验、并列作业都可能共用一个日期。按正文实际安排分类型计数，
        # 同一任务的重复提醒只算一次，跨帧不固定名称或日期，允许改写和改期。
        reference = date.today()
        schedule = events.Schedule()
        # 固定中性标题，避免同日无编号场次因提醒措辞不同而重复计数。
        schedule.read("公告", text, None, lambda part: _event_dates(part, reference), 0)
        kinds = [event.kind for _, event in schedule.resolve(date.min, None)]
        if "action" in signals:
            labels = {
                re.sub(r"[\s#]+", "", label.casefold())
                for label, _ in _extract_assignment_deadlines("", text, reference)
                if label
            }
            kinds.extend("assignment" for _ in labels)
        return (*signals, *kinds)

    def read() -> list[dict[str, str]] | None:
        nonlocal problem
        entries: list[dict[str, str]] | _PendingAnnouncements | None = page.eval_on_selector_all(
            "#announcementList > li", script
        )
        _check_module_location(page)
        if isinstance(entries, dict):
            keys = Counter(announcement_keys(entries["entries"], evidence_for=evidence_for))
            keys[("row",)] = max(keys[("row",)], entries["expected"])
            tracker.covers(keys)
            entries = None
        if entries is None:
            problem = "公告模块未就绪，无法确认公告列表是否完整"
            return None
        if not tracker.covers(announcement_keys(entries, evidence_for=evidence_for)):
            problem = "刷新时部分公告或正文消失"
            return None
        if any(not e["title"] and not e["body_markdown"] for e in entries):
            problem = "公告行缺少标题和正文"
            return None
        if any(not _posted_to(e) for e in entries):
            problem = "公告缺少投递目标，无法核对所属课程"
            return None
        problem = ""
        return entries

    try:
        return stable_view(page, read, settled, attempts=12)
    except TransientReadError as exc:
        raise TransientReadError(problem or "公告内容持续变化，无法确认读取完整") from exc


def _posted_to(entry: dict[str, str]) -> str:
    """取公告的投递目标：优先独立字段，旧形态则从 ``Posted to:`` 行兜底提取。"""
    value = str(entry.get("posted_to") or "").strip()
    if value:
        return value
    for line in str(entry.get("posted_by") or "").splitlines():
        text = line.strip()
        if text.casefold().startswith("posted to:"):
            return text.split(":", 1)[1].strip()
    return ""


def _announcement_target_key(text: str) -> str:
    """公告页与课程列表的标题比较键：折叠空白并忽略大小写。"""
    return re.sub(r"\s+", " ", text or "").strip().casefold()


def _posted_course_codes(posted_to: str) -> set[str]:
    """提取 ``Posted to:`` 冒号前缀里的课程代码（兼容交叉列出的多个代码）。"""
    prefix = posted_to.split(":", 1)[0].upper()
    return {match.group(0) for match in _ANNOUNCEMENT_COURSE_CODE_RE.finditer(prefix)}


def group_announcement_entries(
    entries: list[dict[str, str]],
    courses: list[Course],
    *,
    ambiguous: dict[str, list[str]] | None = None,
) -> dict[str, list[dict[str, str]]]:
    """把全局公告按 ``Posted to:`` 分发到课程，返回 ``{course.bb_id: entries}``。

    优先按规范化后的课程标题精确匹配；交叉列出课程在「我的课程」与公告页的标题
    不同（如只显示 MDS5122，而公告写 ``AIR5011/MDS5122:...``），再按 ``Posted to:``
    前缀里的课程代码兜底。只有唯一命中才分发。多门已选课同时命中时，按课程 ID
    将待核对的公告标题追加到 ``ambiguous``。机构公告和未选课程不影响扫描完整性。
    """
    groups: dict[str, list[dict[str, str]]] = {course.bb_id: [] for course in courses}
    by_title: dict[str, list[Course]] = {}
    for course in courses:
        key = _announcement_target_key(course.title)
        if key:
            by_title.setdefault(key, []).append(course)

    for entry in entries:
        posted_to = _posted_to(entry)
        if not posted_to:
            continue
        matches = by_title.get(_announcement_target_key(posted_to), [])
        if not matches:
            codes = _posted_course_codes(posted_to)
            matches = [course for course in courses if course.code and course.code.upper() in codes]
        if len(matches) == 1:
            groups[matches[0].bb_id].append(entry)
        elif matches and ambiguous is not None:
            # 诊断只保留单行标题，避免把临时链接、正文或发布人写入日志和 JSON。
            plain = _announcement_text(entry.get("title") or "")
            title = " ".join(re.sub(r"(?:\w*://|//|www\.)\S+", "", plain, flags=re.I).split())
            for course in matches:
                ambiguous.setdefault(course.bb_id, []).append(title[:120] or "(无标题)")
    return groups


def write_announcements(
    course: Course,
    course_dir: Path,
    entries: list[dict[str, str]],
    dry_run: bool,
    console: Console,
) -> int:
    """把已分发到该课程的公告写入 ``announcements.md``；返回条数（失败不阻塞主流程）。"""
    count = len(entries)
    if not count or dry_run:
        return count
    try:
        course_dir.mkdir(parents=True, exist_ok=True)
        path = course_dir / "announcements.md"
        text = build_announcements_markdown(course.title, entries)
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return count
        path.write_text(text, encoding="utf-8")
        console.log(f"    公告 x{count} → announcements.md")
    except Exception as exc:
        console.warn(f"公告写入失败（{course.code or course.title}）: {exc}")
        return 0
    return count


__all__ = [
    "announcement_keys",
    "categorize",
    "build_announcements_markdown",
    "collect_menu_links",
    "content_id",
    "find_files",
    "group_announcement_entries",
    "make_slug",
    "match_category",
    "parse_announcement_date",
    "parse_announcement_due_items",
    "parse_due_date",
    "parse_due_entries",
    "sanitize_filename",
    "scrape_announcement_entries",
    "scrape_courses",
    "scrape_due_items",
    "write_announcements",
]
