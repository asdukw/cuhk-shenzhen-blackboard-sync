"""内容区抓取：课程列表、左菜单内容区、附件链接、公告。

Blackboard 经典版的几个关键事实（实测结论，勿轻易改动）:

- 课程列表从门户首页的 My Courses 模块取，DOM 查询 ``a[href*='launcher?type=Course']``
  比正则稳（链接里有 ``&amp;`` 编码坑）
- 课程首页 launcher 会跳到 ``modulepage/view``，左菜单里 ``listContent.jsp`` 才是
  真实内容区；``launchLink.jsp`` 是讨论区/工具，不抓
- 附件一律是 ``bbcswebdav`` 链接
- 公告一次抓「我的公告」全局页（``method=search&context=mybb&viewChoice=3``），
  每条带 ``Posted to:`` 课程信息，再按课程分发；不再逐门访问 ``viewChoice=2``
- 公告的纯文本日期提取、待办解析、分发与 Markdown 渲染拆分在
  :mod:`bb_sync.blackboard.announcements`（顶层零 Playwright 依赖），本模块保留
  向后兼容的 re-export
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from contextlib import suppress
from functools import lru_cache

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard.announcements import (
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
    DueItem,
    FileItem,
)
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import AuthError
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


def _wait_for_content(page: Page, selector: str, timeout_ms: int, *, settle_ms: int = 300) -> None:
    """等待关键内容渲染，最多不超过原来的固定等待时间。

    原实现用固定 ``wait_for_timeout`` 盲等：快页面浪费时间，慢页面又可能不够。
    改为等目标选择器出现，再等网络空闲以排除「只渲染了一半」的窗口；选择器未出现（空列表等）
    时等满 ``timeout_ms`` 后继续，与原来的固定等待等价，不会更慢。
    """
    deadline = time.monotonic() + timeout_ms / 1000
    try:
        page.wait_for_selector(selector, timeout=timeout_ms, state="attached")
    except PWTimeout:
        return
    remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
    if remaining_ms:
        with suppress(PWTimeout):
            page.wait_for_load_state("networkidle", timeout=remaining_ms)
    remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
    if remaining_ms:
        page.wait_for_timeout(min(settle_ms, remaining_ms))


def _course_links(page: Page, console: Console) -> list[tuple[str, str]]:
    """从「My Courses」取课程链接：优先 My Courses 标签页，再退回首标签页。"""
    for url in (_PORTAL_COURSES, _PORTAL_HOME):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            _wait_for_content(page, "a[href*='launcher?type=Course']", 3500)
            pairs = page.eval_on_selector_all(
                "a[href*='launcher?type=Course']",
                "els => els.map(e => [e.href, (e.innerText || '').trim()])",
            )
            if pairs:
                console.debug(f"[scan] 课程来源: {url}")
                return pairs
        except PWTimeout:
            continue
    return []


def scrape_courses(page: Page, include, console: Console) -> list[Course]:
    """抓取课程列表并按 ``include`` 过滤。"""
    console.step("[scan] 获取课程列表 ...")
    pairs = _course_links(page, console)

    courses: list[Course] = []
    seen: set[str] = set()
    for href, title in pairs:
        m = re.search(r"id=(_\d+_1)", href)
        if not m:
            continue
        bb_id = m.group(1)
        if bb_id in seen:
            continue
        seen.add(bb_id)
        courses.append(Course(bb_id=bb_id, title=title or bb_id))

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


#: Windows NTFS 保留设备名（忽略大小写与扩展名，主干尾部空格同样受限）。
_WINDOWS_RESERVED_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", re.IGNORECASE)


def sanitize_filename(name: str) -> str:
    """把标题转成合法文件名（去空字符与控制字符、截断到 150 字符并避开 Windows NTFS 限制）。"""
    import unicodedata

    name = unicodedata.normalize("NFKC", name).strip()
    name = re.sub(r'[\x00-\x1f\\/:*?"<>|]+', "_", name)
    name = name[:150].rstrip(" .")
    if not name:
        return "untitled"
    stem, dot, ext = name.partition(".")
    if _WINDOWS_RESERVED_RE.match(stem.rstrip(" ")):
        name = f"{stem}_{dot}{ext}"[:150].rstrip(" .")
    return name or "untitled"


def parse_due_entries(entries: list[dict[str, str]], course: Course) -> list[DueItem]:
    """把浏览器提取的原始 Due 行整理成领域对象，并去掉跨区块重复项。"""
    items: list[DueItem] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        title = re.sub(r"\s+", " ", str(entry.get("title") or "")).strip()
        due_text = re.sub(r"\s+", " ", str(entry.get("due_text") or "")).strip()
        if not title:
            continue
        due_date = parse_due_date(due_text)
        key = (title, due_date.isoformat() if due_date else due_text)
        if key in seen:
            continue
        seen.add(key)
        items.append(
            DueItem(
                course_id=course.bb_id,
                course_code=course.code,
                course_title=course.title,
                title=title,
                due_date=due_date,
                due_text=due_text,
            )
        )
    return items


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
    wait_page: Callable[[Page], None] | None = None,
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


def scrape_due_items(page: Page, course: Course, console: Console) -> list[DueItem]:
    """抓取课程主页 To Do 模块中的逾期与待办项目。"""
    home_url = f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id={course.bb_id}"
    resp = page.goto(home_url, wait_until="domcontentloaded", timeout=30000)
    _wait_for_content(page, "#pastDueView li, #dueView li", 1200)
    if resp and resp.status >= 400:
        raise RuntimeError(f"课程主页返回 HTTP {resp.status}")

    entries = page.eval_on_selector_all(
        "#pastDueView li, #dueView li",
        """els => els
            .filter(e => e.querySelector('.due') && !e.querySelector('li'))
            .map(e => ({
                title: (e.querySelector('a:not(.cmimg)')?.innerText || '').trim(),
                due_text: (e.querySelector('.due')?.innerText || '').trim(),
            }))""",
    )
    items = parse_due_entries(entries, course)
    console.debug(f"[due] {course.code or course.title}: {len(items)} 项")
    return items


# ---------------------------------------------------------------- 全局公告抓取

_ANNOUNCEMENT_URL = (
    f"{BASE}/webapps/blackboard/execute/announcement?method=search&context=mybb&viewChoice=3"
)


def scrape_announcement_entries(page: Page) -> list[dict[str, str]]:
    """抓取「我的公告」全局页的结构化条目（不落盘；失败抛异常，由调用方处理）。"""
    page.goto(_ANNOUNCEMENT_URL, wait_until="domcontentloaded", timeout=20000)
    _wait_for_content(page, "#announcementList > li", 1000)
    # 经典版公告页的 li 本身没有 announcement class；唯一可靠的容器是列表本身。
    entries: list[dict[str, str]] = page.eval_on_selector_all(
        "#announcementList > li",
        """els => {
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
                return els.map(li => {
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
            }""",
    )
    return entries


__all__ = [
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
