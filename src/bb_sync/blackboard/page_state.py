"""课程主页、公告、目录及详情页共用的等待、列表取样和位置核对。"""

from __future__ import annotations

import time
from functools import cache
from importlib.resources import files
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard.models import ANNOUNCEMENT_URL, BASE, Course
from bb_sync.core.errors import NetworkError

CONTENT_SETTLE_MS = 300


def wait_for_content(
    page: Page, selector: str, timeout_ms: int, *, settle_ms: int = CONTENT_SETTLE_MS
) -> bool:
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


@cache
def snapshot_script(name: Literal["todo_snapshot.js", "announcement_entries.js"]) -> str:
    """首次采集时才读随包分发的箭头函数，首屏与空提示仍在同一帧取样。"""
    resource = files("bb_sync.blackboard") / "js" / name
    return list_snapshot(resource.read_text(encoding="utf-8"))


def checked_text_pairs(rows: object, label: str) -> list[tuple[str, str]]:
    """在脚本返回时校验两列字符串，如链接与标题、作业名与成绩栏。"""
    if not isinstance(rows, list):
        raise NetworkError(f"{label}列表格式异常")
    result = []
    for pair in rows:
        if (
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or not all(isinstance(v, str) for v in pair)
        ):
            raise NetworkError(f"{label}格式异常")
        result.append((pair[0], pair[1]))
    return result


def check_module_location(page: Page, course: Course | None = None) -> None:
    """课程主页允许从 launcher 跳到本课模块页。公告只接受「我的公告」全局页。"""
    actual = urlsplit(page.url)
    params = parse_qs(actual.query, keep_blank_values=True)
    if course is None:
        expected = urlsplit(ANNOUNCEMENT_URL)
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
