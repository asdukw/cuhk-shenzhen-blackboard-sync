"""只读遍历 Blackboard 课程内容区，同时提取作业正文和可选的附件清单。"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable
from functools import lru_cache
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard.content_text import (
    body_evidence,
    content_id,
    match_category,
    sanitize_filename,
)
from bb_sync.blackboard.models import BASE, ContentEntry, ContentScan, Course, FileItem
from bb_sync.blackboard.page_state import (
    check_module_location,
    checked_text_pairs,
    list_snapshot,
    wait_for_content,
)
from bb_sync.blackboard.retry import (
    LIST_SNAPSHOT_ATTEMPTS,
    PAGE_READ_ERRORS,
    PageReader,
    http_error,
    is_transient,
    read_coverage,
    stable_view,
)
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import BbSyncError, NetworkError
from bb_sync.core.timeouts import NAVIGATION_MS

_DIRECTORY_READY_MS = 3_000
_MENU_READY_MS = 2_500
_FILE_LINK_READY_MS = 1_000

_LIST = "/webapps/blackboard/content/listContent.jsp"
_ENTRY_ID = re.compile(r"contentListItem:(_\d+_1)")
_MENU = "#courseMenuPalette_contents, #courseMenu, .courseMenu"
_READY = "#content_listContainer > li[id^='contentListItem:'], #contentPanel .noItems, #content_listContainer > .noItems"
_LINKS = """els => els.map(e => [e.href, (e.innerText || '').trim()])"""
_MENU_SNAPSHOT = list_snapshot("""selector => {
    const root = document.querySelector(selector);
    if (!root) return null;
    const folders = [...root.querySelectorAll("a[href*='listContent.jsp']")]
        .map(a => [a.href, a.innerText.trim()]);
    if (initial || root.closest('[aria-busy=true]') || root.querySelector('[aria-busy=true]'))
        return {busy: true, folders};
    return folders;
}""")

# 一个条目中的要求、选题和附录常有多个 h3。只有条目本身的标题与图标标识入口。
# 经典版会覆盖 Array.from 的映射行为，使用展开语法。
_SNAPSHOT = list_snapshot(r"""() => {
    const list = document.querySelector('#content_listContainer');
    const root = list || document.querySelector('#contentPanel');
    const empty = [...(root?.querySelectorAll(':scope > .noItems') || [])].some(visibleHint);
    // 空提示可能只是首屏占位。空页等满目录的三秒加载窗口，再核对连续快照。
    const busy = initial || (empty && performance.now() - (nav?.domContentLoadedEventStart || 0) < 3000) ||
        !!(root?.closest('[aria-busy=true]') || root?.querySelector('[aria-busy=true]'));
    const rows = [...(list?.children || [])].filter(e => e.matches('li:not(.noItems)'));

    function render(node, heading) {
        if (node === heading) return '';
        if (node.nodeType === Node.TEXT_NODE) return node.textContent.replace(/\s+/g, ' ');
        if (node.nodeType !== Node.ELEMENT_NODE ||
            node.matches('style,script,form,button,.contextMenuContainer,.contextMenu')) return '';
        if (node.tagName === 'BR') return '\n';
        let value = [...node.childNodes].map(n => render(n, heading)).join('');
        if (node.tagName === 'LI' && node.parentElement.tagName === 'OL') {
            const n = node.parentElement.start + [...node.parentElement.children].indexOf(node);
            value = n + '. ' + value;
        }
        if (node.matches('td,th')) return value + '\t';
        if (node.matches('p,div,li,tr,h1,h2,h3,h4,h5,h6')) return '\n' + value.trim() + '\n';
        return value;
    }

    const entries = rows.map(row => {
        const heading = row.querySelector('h3');
        const link = heading?.querySelector('a[href]');
        const icon = row.querySelector('img.item_icon, .item_icon img') ||
            [...row.querySelectorAll('img[alt]')].find(img => !img.closest('.details'));
        return {
            id: row.id, title: (heading?.innerText || heading?.textContent || '').trim(),
            href: link?.href || '', icon_alt: icon?.alt || '',
            body_text: render(row.querySelector('.details') || row, heading)
                .replace(/[ \t]*\n[ \t\n]*/g, '\n').trim(),
        };
    });
    const folders = [...(list?.querySelectorAll('a[href]') || [])]
        .filter(a => a.pathname?.endsWith('/listContent.jsp'))
        .map(a => [a.href, (a.innerText || '').trim()]);
    return {busy, empty, entries, folders};
}""")


def _local_path(url: str) -> str:
    """只保留站内页面路径，避免保存工具参数或跟随外站链接。"""
    return urlsplit(url).path if url.startswith(BASE + "/") else ""


def _folder_url(href: str, course_id: str, errors: list[str] | None = None) -> str | None:
    """同一课程和目录只用一个规范地址，丢弃附加参数。"""
    if _local_path(href) != _LIST:
        return None
    params = parse_qs(urlsplit(href).query, keep_blank_values=True)
    if params.get("course_id", [course_id]) != [course_id]:
        return None
    ids = params.get("content_id", [])
    if len(ids) != 1 or not re.fullmatch(r"_\d+_1", ids[0]):
        if errors is not None:
            errors.append("内容区链接缺少有效目录 ID")
        return None
    return f"{BASE}{_LIST}?course_id={course_id}&content_id={ids[0]}"


def _folder_keys(folders: list[tuple[str, str]], course_id: str) -> list[tuple[str, str]]:
    """只比较本课可访问的目录，标签和附加参数可能随加载改变。"""
    return [("folder", url) for href, _ in folders if (url := _folder_url(href, course_id))]


def _check_location(page: Page, url: str, course_id: str) -> None:
    """异步跳转可能发生在导航成功之后。提取附件前也要核对课程和目录。"""
    path = _local_path(page.url)
    params = parse_qs(urlsplit(page.url).query, keep_blank_values=True)
    if not path.startswith("/webapps/") or "login" in path.lower():
        raise NetworkError("页面离开课程，需检查登录状态")
    expected = content_id(url)
    courses = params.get("course_id")
    if path == "/webapps/blackboard/execute/launcher":
        courses = params.get("id")
    if (expected or path == _LIST or courses is not None) and courses != [course_id]:
        raise NetworkError("页面跳转到了其他课程")
    if not expected and path == _LIST and not _folder_url(page.url, course_id):
        raise NetworkError("内容区链接缺少有效目录 ID")
    if expected and (path != _LIST or params.get("content_id") != [expected]):
        raise NetworkError("内容区跳转到了其他目录")


def _visit(page: Page, url: str, course_id: str | None) -> None:
    response = page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_MS)
    if response and response.status >= 400:
        if page.url != url:
            raise NetworkError(f"HTTP {response.status}")
        raise http_error(response.status)
    if course_id is not None:
        _check_location(page, url, course_id)


def _problem(exc: Exception) -> str:
    if is_target_closed(exc):
        raise exc
    if isinstance(exc, (PWTimeout, TimeoutError)):
        return "加载超时"
    if isinstance(exc, BbSyncError):
        return exc.message
    return "无法读取页面"


def _read_entries(
    page: Page, scan: ContentScan, course_id: str, url: str, folder: str
) -> list[tuple[str, str]]:
    """正文和子目录必须在同一帧读取并一起稳定，避免重绘时漏掉标题或正文里的链接。"""
    coverage = read_coverage()
    evidence_for = lru_cache(maxsize=256)(body_evidence)

    def read() -> tuple[list[dict[str, str]], list[tuple[str, str]]] | None:
        snapshot = page.evaluate(_SNAPSHOT)
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("entries"), list):
            raise NetworkError("课程内容列表格式异常")
        if not all(isinstance(snapshot.get(k), bool) for k in ("busy", "empty")):
            raise NetworkError("课程内容加载状态异常")
        folders = checked_text_pairs(snapshot.get("folders"), "目录链接")
        # 加载中已经能辨认的条目也不能在后续帧丢失。正文允许补全或改写。
        keys = _folder_keys(folders, course_id)
        for row in snapshot["entries"]:
            if not isinstance(row, dict) or not all(
                isinstance(row.get(k), str)
                for k in ("id", "href", "icon_alt", "title", "body_text")
            ):
                raise NetworkError("课程内容条目格式异常")
            if _ENTRY_ID.fullmatch(row["id"]):
                keys.append(("entry", row["id"]))
                # 入口路径忽略查询参数。普通资料也可用 contentWrapper，须有 VeriGuide 迹象。
                path = _local_path(row["href"])
                if path == "/webapps/assignment/uploadAssignment":
                    keys.append(("native", row["id"]))
                icon = bool(re.search(r"\bveriguide\s+assignment\b", row["icon_alt"], re.I))
                if icon:
                    keys.append(("veriguide-icon", row["id"]))
                if path == "/webapps/blackboard/content/contentWrapper.jsp" and (
                    icon or "veriguide" in row["title"].lower()
                ):
                    keys.append(("veriguide-link", row["id"]))
                if row["body_text"].strip():
                    keys.append(("body", row["id"]))
                    keys.extend((signal, row["id"]) for signal in evidence_for(row["body_text"]))
        if not coverage.covers(keys):
            return None
        # 只有明确空态和非空列表两者恰有一个出现时，才接受这一帧。
        if snapshot["busy"] or bool(snapshot["entries"]) == bool(snapshot["empty"]):
            return None
        return snapshot["entries"], folders

    settled = wait_for_content(page, _READY, _DIRECTORY_READY_MS, settle_ms=0)
    rows, folders = stable_view(page, read, settled, attempts=LIST_SNAPSHOT_ATTEMPTS)
    for row in rows:
        match = _ENTRY_ID.fullmatch(row["id"])
        if not match or not row["title"]:
            scan.errors.append(f"{folder} 有条目缺少标题或 ID")
            continue
        path = _local_path(row["href"])
        if path == "/webapps/assignment/uploadAssignment":
            params = parse_qs(urlsplit(row["href"]).query, keep_blank_values=True)
            if params.get("course_id", [course_id]) != [course_id] or params.get(
                "content_id", [match[1]]
            ) != [match[1]]:
                scan.errors.append(f"{folder} 作业链接与课程或内容 ID 不一致")
                path = ""
        scan.entries.append(
            ContentEntry(
                course_id=course_id,
                content_id=match[1],
                title=row["title"],
                body_text=row["body_text"],
                source_url=url,
                folder=folder,
                href=BASE + path if path else "",
                icon_alt=row["icon_alt"],
            )
        )
    return folders


def _read_folder(
    page: Page,
    retry: bool,
    url: str,
    course_id: str | None,
    folder: str,
    collect_files: bool,
    keywords: dict,
) -> tuple[ContentScan, list[tuple[str, str]]]:
    # 暂存这一页的全部数据。重试不能留下首次读取的条目、附件或子目录。
    scan = ContentScan()
    _visit(page, url, course_id)
    subs = None
    if course_id:
        # 正文提取失败使待办不完整，仍应继续查找附件和下级目录。
        try:
            subs = _read_entries(page, scan, course_id, url, folder)
        except PAGE_READ_ERRORS as exc:
            if is_transient(exc):
                if not retry:
                    raise
            elif isinstance(exc, NetworkError):
                raise
            scan.errors.append(f"{folder} 正文{_problem(exc)}")
        _check_location(page, url, course_id)
    else:
        wait_for_content(page, "a[href*='bbcswebdav']", _FILE_LINK_READY_MS)
    if collect_files:
        files = checked_text_pairs(
            page.eval_on_selector_all("a[href*='bbcswebdav']", _LINKS), "课程链接"
        )
        for href, name in files:
            if course_id and "bbcswebdav" not in _local_path(href).split("/"):
                continue
            category = (
                match_category(name, keywords) or match_category(folder, keywords) or "lectures"
            )
            scan.files.append(
                FileItem(
                    sanitize_filename(name) if name else None,
                    href,
                    category,
                    folder,
                )
            )

    # 只有正文失败或旧附件接口没有快照时才单查子目录。稳定的空链接列表也要保留。
    if subs is None:
        scope = "#content_listContainer " if course_id else ""
        subs = checked_text_pairs(
            page.eval_on_selector_all(scope + "a[href*='listContent.jsp']", _LINKS), "子目录链接"
        )
    if course_id:
        _check_location(page, url, course_id)
    return scan, subs


def _walk(
    page: Page,
    roots: list[tuple[str, str]],
    *,
    course_id: str | None,
    max_depth: int,
    keywords: dict,
    collect_files: bool,
    visited: set[str],
    menu_ids: set[str],
    depth: int = 1,
) -> ContentScan:
    """按层遍历，先处理顶层菜单，避免同一目录因从深层首次遇见而被截断。"""
    scan = ContentScan()
    reader = PageReader(page)
    pending = deque((url, folder, depth) for url, folder in roots)
    limited: set[str] = set()
    while pending:
        url, folder, level = pending.popleft()
        if url in visited or level > max_depth:
            continue
        visited.add(url)
        try:
            current, subs = reader.read_attempt(
                _read_folder, url, course_id, folder, collect_files, keywords
            )
            scan.pages += 1
            scan.entries.extend(current.entries)
            scan.files.extend(current.files)
            scan.errors.extend(current.errors)
            for href, name in subs:
                child = _folder_url(href, course_id, scan.errors) if course_id else href
                if not child or child in visited:
                    continue
                cid = content_id(child)
                if not cid or cid in menu_ids:
                    continue
                if level >= max_depth:
                    limited.add(child)
                    continue
                label = name or cid
                child_folder = folder if label == folder else f"{folder} / {label}"
                pending.append((child, child_folder, level + 1))
        except PAGE_READ_ERRORS as exc:
            scan.errors.append(f"{folder} {_problem(exc)}")
    scan.retries = reader.retries
    if skipped := len(limited - visited):
        scan.errors.append(f"达到 max_depth={max_depth}，还有 {skipped} 个目录未扫描")
    return scan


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


def collect_menu_links(page: Page, course: Course) -> list[tuple[str, str]]:
    """获取课程左侧菜单中的内容区链接，返回 ``[(url, 菜单名), ...]``。"""
    page.goto(
        f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id={course.bb_id}",
        wait_until="domcontentloaded",
        timeout=NAVIGATION_MS,
    )
    wait_for_content(page, "a[href*='listContent.jsp']", _MENU_READY_MS)
    pairs = checked_text_pairs(
        page.eval_on_selector_all("a[href*='listContent.jsp']", _LINKS), "课程链接"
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


# 首读返回是否可继续使用本页，以及菜单轮询时的 To Do 复核函数。
HomeCheck = Callable[[], bool]
HomeReader = Callable[[Page, Course, Callable[[], None]], tuple[bool, HomeCheck | None]]


def _read_menu(
    page: Page, course: Course, on_home: HomeReader | None = None
) -> list[tuple[str, str]]:
    url = f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id={course.bb_id}"
    _visit(page, url, course.bb_id)
    coverage = read_coverage()

    def check_menu_location() -> None:
        # 课程可将目录设为首页。共享页面只接受原主页或本课已确认的目录。
        if on_home is not None and _local_path(page.url) != _LIST:
            check_module_location(page, course)
        else:
            _check_location(page, url, course.bb_id)

    def read() -> list[tuple[str, str]] | None:
        snapshot = page.evaluate(_MENU_SNAPSHOT, _MENU)
        if snapshot is None:
            return None
        if isinstance(snapshot, dict) and not isinstance(snapshot.get("busy"), bool):
            raise NetworkError("课程菜单加载状态异常")
        menu = checked_text_pairs(
            snapshot.get("folders") if isinstance(snapshot, dict) else snapshot, "课程菜单"
        )
        if not coverage.covers(_folder_keys(menu, course.bb_id)):
            return None
        if isinstance(snapshot, dict) and snapshot["busy"]:
            return None
        return menu or None

    confirm: HomeCheck | None = None
    if on_home is not None:

        def observe() -> None:
            # 只记已出现过的目录，最终结果仍须独立稳定。菜单暂时不可读不能打断 To Do。
            try:
                read()
            except PAGE_READ_ERRORS as exc:
                if is_target_closed(exc):
                    raise

        usable, confirm = on_home(page, course, observe)
        if not usable:
            # To Do 经复查仍未成功，不能继续信任其停留页面。
            _visit(page, url, course.bb_id)
        check_menu_location()

    def sample() -> list[tuple[str, str]] | None:
        menu = read()
        # To Do 若有变化，复核期间菜单也可能重绘，不能沿用之前的菜单帧。
        if confirm is not None and not confirm():
            return None
        return menu

    settled = wait_for_content(page, "a[href*='listContent.jsp']", _MENU_READY_MS, settle_ms=0)
    menu = stable_view(page, sample, settled, attempts=LIST_SNAPSHOT_ATTEMPTS)
    check_menu_location()
    return menu


def scan_content_tree(
    page: Page,
    course: Course,
    *,
    max_depth: int,
    keywords: dict,
    collect_files: bool,
    on_home: HomeReader | None = None,
) -> ContentScan:
    """提取本课程内容，入口和附件只读链接，绝不导航到提交页。"""
    reader = PageReader(page)
    try:
        menu = reader.read(_read_menu, course, on_home)
        errors: list[str] = []
        roots = [
            (url, name or "Content")
            for href, name in menu
            if (url := _folder_url(href, course.bb_id, errors))
        ]
        if not roots:
            raise NetworkError("未找到本课程内容区入口")
    except PAGE_READ_ERRORS as exc:
        return ContentScan(errors=[f"课程菜单 {_problem(exc)}"], retries=reader.retries)
    folders = _walk(
        page,
        roots,
        course_id=course.bb_id,
        max_depth=max_depth,
        keywords=keywords,
        collect_files=collect_files,
        visited=set(),
        menu_ids=set(),
    )
    folders.errors.extend(errors)
    folders.retries += reader.retries
    return folders
