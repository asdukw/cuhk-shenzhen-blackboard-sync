"""SIS 服务层：编排隔离浏览器生命周期与 SIS 课程查询、购物车操作。

本层通过 :func:`bb_sync.browser.launcher.open_page` 管理浏览器与标签页生命周期，
使 ``commands/sis.py`` 保持为纯薄 Typer CLI 适配层。
"""

from __future__ import annotations

from collections.abc import Sequence

from bb_sync.browser import launcher
from bb_sync.core.errors import UsageError
from bb_sync.core.output import Console
from bb_sync.sis.client import SisClient
from bb_sync.sis.models import Cart, CartChange, LookupResult, OutlineLookupResult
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
    with launcher.open_page(console, headed=headed, keep_open=keep_open) as page:
        client = SisClient(page, console, headed=headed)
        return client.lookup(codes, term=term, career=career)


def lookup_outlines(
    codes: Sequence[CourseCode],
    *,
    career: str,
    console: Console,
    headed: bool,
    keep_open: bool,
) -> OutlineLookupResult:
    """启动隔离浏览器并按课程代码查询 SIS 官方 Course Outline（只读）。"""
    with launcher.open_page(console, headed=headed, keep_open=keep_open) as page:
        client = SisClient(page, console, headed=headed)
        return client.outline(codes, career=career)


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
    with launcher.open_page(console, headed=headed, keep_open=keep_open) as page:
        client = SisClient(page, console, headed=headed)
        if action == "cart":
            return client.cart()
        assert class_number is not None
        if action == "add":
            return client.add(class_number)
        return client.remove(class_number)


__all__ = ["cart_action", "lookup_courses", "lookup_outlines"]
