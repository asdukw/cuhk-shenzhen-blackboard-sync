"""SIS 服务层：编排隔离浏览器生命周期与 SIS 课程查询、购物车操作。

本层负责 ``browser_session`` / ``sync_playwright`` / ``connect`` 生命周期管理，
使 ``commands/sis.py`` 保持为纯薄 Typer CLI 适配层。
"""

from __future__ import annotations

from collections.abc import Sequence

from playwright.sync_api import sync_playwright

from bb_sync.browser.launcher import browser_session, connect
from bb_sync.core.errors import UsageError
from bb_sync.core.output import Console
from bb_sync.sis.client import SisClient
from bb_sync.sis.models import Cart, CartChange, LookupResult
from bb_sync.sis.parsing import CourseCode


def lookup_courses(
    codes: Sequence[CourseCode],
    *,
    term: str,
    career: str,
    console: Console,
    headed: bool,
    keep_open: bool,
) -> LookupResult:
    """启动隔离浏览器并按课程代码查询 SIS 课程详情。"""
    with (
        browser_session(console, headed=headed, keep_open=keep_open) as session,
        sync_playwright() as p,
        connect(p, session) as (_browser, _context, page),
    ):
        client = SisClient(page, console, headed=headed)
        return client.lookup(codes, term=term, career=career)


def cart_action(
    *,
    action: str,
    class_number: str | None,
    console: Console,
    headed: bool,
    keep_open: bool,
) -> Cart | CartChange:
    """启动隔离浏览器并执行 SIS 购物车读取或变更（cart / add / remove）。"""
    if action not in {"cart", "add", "remove"}:
        raise UsageError(f"不支持的购物车操作：{action}")
    if action != "cart" and class_number is None:
        raise UsageError("缺少 class number", "示例：bb-sync sis add 1124")
    with (
        browser_session(console, headed=headed, keep_open=keep_open) as session,
        sync_playwright() as p,
        connect(p, session) as (_browser, _context, page),
    ):
        client = SisClient(page, console, headed=headed)
        if action == "cart":
            return client.cart()
        assert class_number is not None
        if action == "add":
            return client.add(class_number)
        return client.remove(class_number)


__all__ = ["cart_action", "lookup_courses"]
