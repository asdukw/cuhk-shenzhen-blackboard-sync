"""内容区抓取：课程列表、左菜单内容区、附件链接、公告。

Blackboard 经典版的几个关键事实（实测结论，勿轻易改动）:

- 课程列表从门户的 My Courses 模块取，解析 DOM 中的 launcher 链接参数，
  避免受参数顺序和 HTML 实体编码影响
- 课程首页 launcher 会跳到 ``modulepage/view``，左菜单里 ``listContent.jsp`` 才是
  真实内容区；``launchLink.jsp`` 是讨论区/工具，不抓
- 附件一律是 ``bbcswebdav`` 链接
- 公告一次抓「我的公告」全局页（``method=search&context=mybb&viewChoice=3``），
  每条带 ``Posted to:`` 课程信息，再按课程分发；不再逐门访问 ``viewChoice=2``
- 公告解析、分发与 Markdown 渲染见 :mod:`bb_sync.blackboard.announcements`。
  本模块保留原入口，供现有脚本继续使用。
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Callable, Hashable
from contextlib import ExitStack
from dataclasses import replace
from functools import lru_cache
from typing import NotRequired, TypedDict
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PWError
from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard.announcements import (
    announcement_evidence,
    announcement_keys,
    announcement_target,
    body_evidence,
    build_announcements_markdown,
    group_announcement_entries,
    parse_announcement_date,
    parse_announcement_due_items,
    parse_due_date,
    write_announcements,
)
from bb_sync.blackboard.models import (
    _PORTAL_COURSES,
    _PORTAL_HOME,
    BASE,
    Course,
    DeadlineEvidence,
    DueItem,
    FileItem,
)
from bb_sync.blackboard.retry import TransientReadError, http_error, read_coverage, stable_view
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.deadline_time import (
    extract_times,
    has_unparsed_clock,
    resolve_deadline,
)
from bb_sync.core.errors import AuthError, NetworkError
from bb_sync.core.output import Console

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
_CONTENT_ID_RE = re.compile(r"content_id=(_[0-9A-Za-z]+_1)")

#: 提取 ``listContent.jsp`` 子文件夹链接的页面脚本
_LIST_CONTENT_JS = (
    "els => els.map(e => [e.href || '', (e.innerText || e.textContent || '').trim()])"
)


def content_id(href: str) -> str | None:
    """从 ``listContent.jsp`` / ``uploadAssignment`` 链接提取 Blackboard content_id。"""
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


def _unpack_sub_link(entry: object) -> tuple[str, str]:
    """兼容 ``[href, name]`` 元组/列表与 ``{"href": ..., "text": ...}`` 字典两种子链接形态。"""
    if isinstance(entry, dict):
        href = str(entry.get("href") or "")
        name = str(entry.get("text") or entry.get("title") or "").strip()
        return href, name
    if isinstance(entry, (list, tuple)) and len(entry) >= 2:
        return str(entry[0] or ""), str(entry[1] or "").strip()
    return "", ""


def walk_content_tree(
    page: Page,
    url: str,
    area_name: str,
    depth: int,
    max_depth: int,
    visited: set[str],
    on_page: Callable[[Page, str], None],
    *,
    menu_ids: set[str] | None = None,
    check_page: Callable[[Page], None] | None = None,
    wait_page: Callable[[Page], bool | None] | None = None,
    ignore_goto_errors: bool = False,
) -> None:
    """递归遍历 Blackboard 内容区（``listContent.jsp``）并防环。

    供附件抓取（:func:`find_files`）与提交入口收集（``status._collect_area_links``）共用：

    - 深度超过 ``max_depth``、URL 已访问或 ``content_id`` 已访问时立即停止，防止子文件夹成环；
    - 展开 ``listContent.jsp`` 子文件夹时自动排除 ``menu_ids``（课程左侧顶层菜单），
      避免第一个内容区提前吞掉其它顶层区并耗尽 ``max_depth``；
    - ``AuthError`` 与 Playwright 断线（:func:`is_target_closed`）始终向上传播。
    """
    visited_ids = {cid for seen_url in visited if (cid := content_id(seen_url))}

    def _walk(current_url: str, current_area: str, current_depth: int) -> None:
        current_cid = content_id(current_url)
        if current_depth > max_depth or current_url in visited:
            return
        if current_cid is not None and current_cid in visited_ids:
            return
        visited.add(current_url)
        if current_cid is not None:
            visited_ids.add(current_cid)

        try:
            resp = page.goto(current_url, wait_until="domcontentloaded", timeout=30000)
            if check_page is not None:
                check_page(page)
            if resp and resp.status >= 400:
                return
            if wait_page is not None:
                wait_page(page)
        except AuthError:
            raise
        except PWTimeout:
            return
        except Exception as exc:
            if is_target_closed(exc) or not ignore_goto_errors:
                raise
            return

        on_page(page, current_area)

        if current_depth >= max_depth:
            return
        subs = page.eval_on_selector_all("a[href*='listContent.jsp']", _LIST_CONTENT_JS)
        seen_sub: set[str] = set()
        for entry in subs:
            href, sub_name = _unpack_sub_link(entry)
            if not href:
                continue
            cid = content_id(href)
            if not cid or cid in seen_sub:
                continue
            if menu_ids and cid in menu_ids:
                continue
            seen_sub.add(cid)
            label = sub_name or cid
            child_area = (
                current_area if not label or label == current_area else f"{current_area} / {label}"
            )
            _walk(href, child_area, current_depth + 1)

    _walk(url, area_name, depth)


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
    items: list[FileItem] = []

    def _collect(current_page: Page, current_area: str) -> None:
        # 附件：优先级「文件名关键词 > 内容区路径关键词」
        files = current_page.eval_on_selector_all(
            "a[href*='bbcswebdav']", "els => els.map(e => [e.href, (e.innerText || '').trim()])"
        )
        for href, name in files:
            cat = (
                match_category(name, keywords)
                or match_category(current_area, keywords)
                or "lectures"
            )
            items.append(
                FileItem(
                    name=sanitize_filename(name) if name else None,
                    url=href,
                    category=cat,
                    folder_hint=current_area,
                )
            )

    walk_content_tree(
        page,
        url,
        area_name,
        depth,
        max_depth,
        visited,
        _collect,
        menu_ids=menu_ids,
        wait_page=lambda p: _wait_for_content(p, "a[href*='bbcswebdav']", 1000),
    )
    return items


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


# ---------------------------------------------------------------- 全局公告抓取

_ANNOUNCEMENT_URL = (
    f"{BASE}/webapps/blackboard/execute/announcement?method=search&context=mybb&viewChoice=3"
)


class _PendingAnnouncements(TypedDict):
    entries: list[dict[str, str]]
    expected: int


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

    # 仅在同一次公告读取内缓存，不让旧正文影响下一轮同步。
    evidence_for = lru_cache(maxsize=256)(announcement_evidence)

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
        if any(not announcement_target(e) for e in entries):
            problem = "公告缺少投递目标，无法核对所属课程"
            return None
        problem = ""
        return entries

    try:
        return stable_view(page, read, settled, attempts=12)
    except TransientReadError as exc:
        raise TransientReadError(problem or "公告内容持续变化，无法确认读取完整") from exc


__all__ = [
    "announcement_keys",
    "body_evidence",
    "build_announcements_markdown",
    "categorize",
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
    "walk_content_tree",
    "write_announcements",
]
