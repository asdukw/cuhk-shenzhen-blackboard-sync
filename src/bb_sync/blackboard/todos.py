"""读取课程主页 To Do 列表，逐组核对计数和折叠状态，保留未完整加载时的预览。"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Hashable
from contextlib import ExitStack
from dataclasses import replace
from typing import NotRequired, TypedDict

from playwright.sync_api import Error as PWError
from playwright.sync_api import Page

from bb_sync.blackboard.content_text import parse_due_date
from bb_sync.blackboard.models import BASE, Course, DeadlineEvidence, DueItem
from bb_sync.blackboard.page_state import check_module_location, snapshot_script, wait_for_content
from bb_sync.blackboard.retry import TransientReadError, http_error, read_coverage, stable_view
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.deadline_time import extract_times, has_unparsed_clock, resolve_deadline
from bb_sync.core.output import Console
from bb_sync.core.timeouts import NAVIGATION_MS

_TODO_READY_MS = 1_200
_GROUP_ACTION_MS = 500
_HOVER_SETTLE_MS = 100
_TODO_SNAPSHOT_ATTEMPTS = 16
# 共用主页时，To Do 还要覆盖菜单的异步刷新。
_SHARED_HOME_SNAPSHOT_ATTEMPTS = 21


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
    check_module_location(page, course)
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
                check_module_location(page, course)
                attempted.add(target)
                button.hover(timeout=_GROUP_ACTION_MS)
                # 仅候选按钮等待悬停触发的异步重绘。真正的保护在点击当帧的同步复核。
                page.wait_for_timeout(_HOVER_SETTLE_MS)
                button.wait_for_element_state("stable", timeout=_GROUP_ACTION_MS)
                check_module_location(page, course)
                expanded = page.evaluate(_COLLAPSED_GROUP, [*args, original])
                # 变更后的目标也不能在下一帧作为新按钮重试。
                if not expanded and (changed := button.get_attribute("aria-controls")):
                    attempted.add(changed)
    except PWError as exc:
        if is_target_closed(exc):
            raise
        # 遮罩、重绘或按钮失效均不强点，交给后续快照确认是否已自行补全。
    check_module_location(page, course)


def scrape_due_items(
    page: Page, course: Course, console: Console, observe_menu: Callable[[], None] | None = None
) -> list[DueItem]:
    """抓取课程主页 To Do 模块中的逾期与待办项目。"""
    tracker = read_coverage()
    if observe_menu is not None or tracker.attempted_expansions:
        # 复查旧待办时保留已经展开的组。刷新会让它重新折叠，又不能重复点击。
        check_module_location(page, course)
    else:
        home_url = f"{BASE}/webapps/blackboard/execute/launcher?type=Course&id={course.bb_id}"
        resp = page.goto(home_url, wait_until="domcontentloaded", timeout=NAVIGATION_MS)
        check_module_location(page, course)
        if resp and resp.status >= 400:
            raise http_error(resp.status)
    # 共用主页时从 DOMContentLoaded 开始取样，不先盲等网络空闲。多确认一帧。
    settled = observe_menu is None and wait_for_content(
        page, "#pastDueView li, #dueView li", _TODO_READY_MS, settle_ms=0
    )

    # 同一次 DOM 取样读取分组计数与叶子行。已折叠但加载齐全的行也可直接读。
    # 经典版页面可能覆盖 Array.from，忽略映射函数。先展开节点，再逐个读取。
    script = snapshot_script("todo_snapshot.js")
    preview: list[DueItem] = []
    previous: list[dict[str, str]] | None = None
    parsed: list[DueItem] = []
    problem = ""

    def read(*, sample_menu: bool = True) -> list[_DueView] | None:
        nonlocal preview, previous, parsed, problem
        views: list[_DueView] = page.eval_on_selector_all("#pastDueView, #dueView", script)
        check_module_location(page, course)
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
            page,
            read,
            settled,
            attempts=_SHARED_HOME_SNAPSHOT_ATTEMPTS if observe_menu else _TODO_SNAPSHOT_ATTEMPTS,
        )
    except TransientReadError as exc:
        raise IncompleteDueError(problem or exc.message, preview) from exc
    console.debug(f"[due] {course.code or course.title}: {len(parsed)} 项")
    return parsed
