"""SIS 会话管理：SSL VPN 登录、ADFS SSO 与页面导航/轮询基元。

本模块将登录态建立与底层 Playwright 交互集中封装，并确保所有容错边界在遇到
浏览器断线（``TargetClosedError``）时立即向上传播，不空转、不被包装成业务异常。
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Callable, Sequence
from typing import TypeVar

from playwright.sync_api import Error as PWError
from playwright.sync_api import Frame, Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import AuthError, BbSyncError, NetworkError
from bb_sync.core.output import Console
from bb_sync.creds import Credentials, load_credentials
from bb_sync.sis.models import Option
from bb_sync.sis.parsing import clean_text

VPN_HOME = "https://vpn.cuhk.edu.cn"
VPN_PORTAL_RE = re.compile(r".*\+CSCOE\+/portal\.html.*")
SIS_HOME = (
    "https://vpn.cuhk.edu.cn/"
    "+CSCO+0075676763663A2F2F6676662E706875782E7271682E7061++"
    "/psp/csprd/EMPLOYEE/HRMS/h/?tab=STUDENT_HOMEPAGE"
)

#: ADFS 页面元素选择器（局部定义以切断 sis → blackboard 耦合；待 Wave 2 切换到 bb_sync.browser.adfs）
ADFS_USER = "input[name='userNameInput'], #userNameInput"
ADFS_PASS = "input[name='PasswordInput'], #passwordInput"
ADFS_NEXT = "#nextButton:visible, #submitButton:visible"
ADFS_SUBMIT = "#submitButton:visible, #nextButton:visible, span.submit:visible"

_T = TypeVar("_T")


class SisError(BbSyncError):
    """SIS 页面交互或结构不符合预期。"""


def read_options(target: Page | Frame, selector: str) -> list[Option]:
    """读取指定 ``<select>`` 元素的全部选项。"""
    raw = target.eval_on_selector_all(
        f"{selector} option",
        """
        els => els.map(e => ({
          value: (e.value || '').trim(),
          label: (e.textContent || '').trim()
        }))
        """,
    )
    return [
        Option(
            value=str(item.get("value", "")).strip(),
            label=clean_text(str(item.get("label", ""))),
        )
        for item in raw
        if isinstance(item, dict)
    ]


def _fill_adfs_form(page: Page, *, student_id: str, password: str) -> None:
    """在当前页面填写并提交港中深 ADFS 凭据。

    本函数将 ADFS 选择器与填表逻辑隔离在单点，待 Wave 2 切换至共享的
    ``bb_sync.browser.adfs``。
    """
    page.fill(ADFS_USER, student_id)
    password_input = page.locator(ADFS_PASS).first
    if not password_input.is_visible():
        nxt = page.locator(ADFS_NEXT)
        if nxt.count():
            nxt.first.click()
        else:
            page.press(ADFS_USER, "Enter")
        password_input.wait_for(state="visible", timeout=12000)
    page.fill(ADFS_PASS, password)
    submit = page.locator(ADFS_SUBMIT)
    if submit.count():
        submit.first.click()
    else:
        page.press(ADFS_PASS, "Enter")


class SisSession:
    """管理 SIS 所需的 VPN / ADFS 登录态及页面导航与轮询基元。"""

    def __init__(
        self,
        page: Page,
        console: Console,
        *,
        credentials: Credentials | None = None,
        headed: bool = False,
    ) -> None:
        self._page = page
        self._console = console
        self._credentials = credentials
        self._headed = headed
        self._opened = False

    @property
    def page(self) -> Page:
        return self._page

    @property
    def console(self) -> Console:
        return self._console

    @property
    def headed(self) -> bool:
        return self._headed

    @property
    def opened(self) -> bool:
        return self._opened

    def get_credentials(self) -> Credentials:
        """读取并校验已保存的港中深凭据。"""
        if self._credentials is None:
            self._credentials = load_credentials()
        if not self._credentials.ok:
            raise AuthError(
                "缺少已保存的港中深登录凭据",
                "先运行 bb-sync auth login 录入学号和密码（密码不回显）",
            )
        return self._credentials

    def frame(self, name: str = "TargetContent") -> Frame | None:
        """获取 PeopleSoft 主内容 iframe（默认为 ``TargetContent``）。"""
        return self._page.frame(name=name)

    def goto(self, url: str, label: str, *, timeout: int = 60000) -> None:
        """导航到目标页面；断线异常直接传播，其余失败包装为 :class:`NetworkError`。"""
        try:
            self._page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        except (PWTimeout, PWError) as exc:
            if is_target_closed(exc):
                raise
            raise NetworkError(
                f"无法打开{label}",
                "检查本机网络 / 代理后重试；需要观察页面时加 --headed --keep-open",
            ) from exc

    def has(self, selector: str) -> bool:
        """判断当前页面是否存在匹配选择器的元素。"""
        try:
            return self._page.locator(selector).count() > 0
        except (PWTimeout, PWError) as exc:
            if is_target_closed(exc):
                raise
            return False

    def find_href(self, needle: str, *, include_frames: bool = False) -> str | None:
        """在顶层页面（及可选的全部 iframe）中查找包含指定片段的链接。"""
        targets: Sequence[Page | Frame] = (
            (self._page, *self._page.frames) if include_frames else (self._page,)
        )
        expr = f"els => els.map(e => e.href || '').find(h => h.includes({json.dumps(needle)}))"
        for target in targets:
            try:
                href = target.eval_on_selector_all("a", expr)
            except (PWTimeout, PWError) as exc:
                if is_target_closed(exc):
                    raise
                continue
            if isinstance(href, str) and href:
                return href
        return None

    def poll(
        self,
        probe: Callable[[], _T | None],
        *,
        timeout_ms: int,
        timeout_error: BbSyncError,
        interval_ms: int = 300,
    ) -> _T:
        """轮询直到 ``probe()`` 返回非空结果，超时抛 ``timeout_error``，断线立即传播。"""
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            try:
                value = probe()
                if value is not None:
                    return value
            except (PWTimeout, PWError) as exc:
                if is_target_closed(exc):
                    raise
            self._page.wait_for_timeout(interval_ms)
        raise timeout_error

    def login_vpn(self) -> None:
        """打开 ``vpn.cuhk.edu.cn`` 并在未登录时自动完成 SSL VPN 登录。"""
        self._console.step("[sis] 登录学校 VPN ...")
        self.goto(VPN_HOME, "学校 VPN")
        with contextlib.suppress(PWTimeout):
            self._page.wait_for_selector("#username, #unicorn_form_url", timeout=15000)
        if not self._page.locator("#username").count():
            if self._page.locator("#unicorn_form_url").count() or (
                "+CSCOE+/portal.html" in self._page.url
            ):
                return
            raise NetworkError(
                "学校 VPN 页面没有正常加载",
                "检查网络 / 代理后重试；需要观察页面时加 --headed --keep-open",
            )
        creds = self.get_credentials()
        groups = read_options(self._page, "#group_list")
        preferred = next((option for option in groups if option.label == "CUHK(SZ)"), None)
        try:
            if preferred is not None:
                self._page.select_option("#group_list", preferred.value)
            self._page.fill("#username", creds.student_id)
            self._page.fill("#password_input", creds.password)
            self._page.click("input[name='Login']")
            self._page.wait_for_url(VPN_PORTAL_RE, timeout=120000 if self._headed else 20000)
        except (PWTimeout, PWError) as exc:
            if is_target_closed(exc):
                raise
            raise AuthError(
                "VPN 登录失败（账号或密码可能不正确）",
                "运行 bb-sync auth status 检查凭据，或用 --headed --keep-open 观察 VPN 页面",
            ) from exc

    def class_search_href(self) -> str | None:
        """在 SIS 顶层文档中查找 Class Search 链接。"""
        return self.find_href("CLASS_SEARCH.GBL", include_frames=False)

    def wait_for_class_search_href(self, timeout_s: float) -> str | None:
        """轮询等待 Class Search 入口出现（用于有头模式下等待手工登录 / MFA）。"""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            href = self.class_search_href()
            if href:
                return href
            self._page.wait_for_timeout(300)
        return None

    def login_adfs(self) -> None:
        """使用已保存的港中深凭据提交 SIS 侧 ADFS 登录表单。"""
        creds = self.get_credentials()
        try:
            _fill_adfs_form(self._page, student_id=creds.student_id, password=creds.password)
        except (PWTimeout, PWError) as exc:
            if is_target_closed(exc):
                raise
            raise AuthError(
                "SIS 的 ADFS 登录没有完成",
                "运行 bb-sync auth status 检查凭据，或用 --headed --keep-open 观察登录页",
            ) from exc

    def open_class_search(self, *, on_ready: Callable[[], object] | None = None) -> None:
        """进入 SIS、必要时完成 ADFS 登录并导航到 Class Search。"""
        self._console.step("[sis] 进入 SIS ...")
        self.goto(SIS_HOME, "SIS")

        deadline = time.monotonic() + 20
        clicked_english = False
        login_attempted = False
        href: str | None = None
        while time.monotonic() < deadline:
            href = self.class_search_href()
            if href:
                break
            if not clicked_english and self.has("a:has-text('English')"):
                clicked_english = True
                try:
                    self._page.locator("a:has-text('English')").first.click(timeout=5000)
                except (PWTimeout, PWError) as exc:
                    if is_target_closed(exc):
                        raise
                deadline = time.monotonic() + 20
                self._page.wait_for_timeout(800)
                continue
            if not login_attempted and self.has(ADFS_USER):
                login_attempted = True
                try:
                    self.login_adfs()
                except AuthError:
                    if not self._headed:
                        raise
                    self._console.step(
                        "[sis] 请在弹出的浏览器中完成 SIS / MFA 登录（最多 120 秒）..."
                    )
                    href = self.wait_for_class_search_href(120)
                    break
                if self._headed:
                    self._console.step("[sis] 等待 SIS 登录完成（最多 120 秒）...")
                    href = self.wait_for_class_search_href(120)
                    break
                deadline = time.monotonic() + 30
                self._page.wait_for_timeout(800)
                continue
            self._page.wait_for_timeout(300)

        if not href:
            if self.has(ADFS_USER) or self.has(ADFS_PASS):
                raise AuthError(
                    "ADFS 已填写凭据，但没有回到 SIS",
                    "确认学号 / 密码正确；仍失败时加 --headed --keep-open 查看页面",
                )
            raise SisError(
                "SIS 登录后没有找到 Class Search 入口",
                "SIS 页面可能改版；先加 --headed --keep-open 观察，再反馈给维护者",
            )

        self.goto(href, "SIS Class Search")
        if on_ready is not None:
            on_ready()

    def open(self, *, on_ready: Callable[[], object] | None = None) -> None:
        """登录 VPN 与 SIS，并停在 Class Search 页面。"""
        if self._opened:
            return
        self.login_vpn()
        self.open_class_search(on_ready=on_ready)
        self._opened = True


__all__ = [
    "ADFS_NEXT",
    "ADFS_PASS",
    "ADFS_SUBMIT",
    "ADFS_USER",
    "SIS_HOME",
    "VPN_HOME",
    "VPN_PORTAL_RE",
    "SisError",
    "SisSession",
    "read_options",
]
