"""通过学校 VPN 登录 SIS 并执行课程查询与选课购物车操作。

登录复用 bb-sync 的系统钥匙串凭据与隔离浏览器 profile：

1. 打开 ``vpn.cuhk.edu.cn``，如遇登录页则用已保存的学号 / 密码登录 SSL VPN；
2. 通过 VPN 打开 SIS，完成 ADFS SSO；
3. 在 Class Search 中按课程代码、学期和 career 搜索，逐教学班打开 Class Detail，
   读取学分、Grading basis、简介、上课安排、容量与选课限制；
4. 在 Shopping Cart 中读取购物车或按 class number 加入 / 移出教学班（仅修改购物车，
   绝不点击最终 Enroll，不影响已正式选上的课程），并在被拒时查询 Enrollment Dates。

本模块是组合 :mod:`~bb_sync.sis.session`、:mod:`~bb_sync.sis.search` 与
:mod:`~bb_sync.sis.cart` 的门面层，保持对外的稳定接口与导出。
"""

from __future__ import annotations

from collections.abc import Sequence

from playwright.sync_api import Page

from bb_sync.core.output import Console
from bb_sync.creds import Credentials
from bb_sync.sis.cart import SisCart
from bb_sync.sis.models import Cart, CartChange, LookupResult, OutlineLookupResult
from bb_sync.sis.outline import SisOutline
from bb_sync.sis.parsing import CourseCode
from bb_sync.sis.search import SisSearch
from bb_sync.sis.session import SisError, SisSession


class SisClient:
    """在已启动的浏览器页面上操作 SIS 课程查询与选课购物车。"""

    def __init__(
        self,
        page: Page,
        console: Console,
        *,
        credentials: Credentials | None = None,
        headed: bool = False,
    ) -> None:
        self._session = SisSession(page, console, credentials=credentials, headed=headed)
        self._search = SisSearch(self._session)
        self._cart = SisCart(self._session, on_open_class_search=self._search.wait_for_form)
        self._outline = SisOutline(self._session)

    @property
    def session(self) -> SisSession:
        """底层 SIS 会话（VPN / ADFS 与导航等待基元）。"""
        return self._session

    @property
    def search_client(self) -> SisSearch:
        """Class Search 检索组件。"""
        return self._search

    @property
    def cart_client(self) -> SisCart:
        """Shopping Cart 与选课窗口组件。"""
        return self._cart

    @property
    def outline_client(self) -> SisOutline:
        """Browse Catalog 与 Course Outline 只读抓取组件。"""
        return self._outline

    def open(self) -> None:
        """登录 VPN 与 SIS，并停在 Class Search 表单。"""
        self._session.open(on_ready=self._search.wait_for_form)

    def open_cart(self) -> None:
        """登录并停在购物车页面。"""
        self._cart.open_cart()

    def enrollment_window(self) -> str:
        """读取当前选课窗口，格式化成 ``2026-09-04 09:00 - 17:00``。"""
        return self._cart.enrollment_window()

    def lookup(
        self,
        codes: Sequence[CourseCode],
        *,
        term: str = "current",
        career: str = "TPG",
    ) -> LookupResult:
        """按课程代码查询 SIS，返回学期、层次和每门课的详情。"""
        return self._search.lookup(codes, term=term, career=career)

    def outline(
        self,
        codes: Sequence[CourseCode],
        *,
        career: str = "",
    ) -> OutlineLookupResult:
        """按课程代码查询 SIS Browse Catalog 中的官方 Course Outline（只读）。"""
        return self._outline.lookup(codes, career=career)

    def cart(self) -> Cart:
        """读取购物车当前内容（只读）。"""
        return self._cart.cart()

    def add(self, class_number: str) -> CartChange:
        """把指定 class number 加入购物车。"""
        return self._cart.add(class_number)

    def remove(self, class_number: str) -> CartChange:
        """从购物车移除指定 class number。"""
        return self._cart.remove(class_number)


__all__ = ["SisClient", "SisError"]
