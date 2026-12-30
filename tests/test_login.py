"""Blackboard 登录态轮询、登录失败诊断与断线传播。"""

from __future__ import annotations

from pathlib import Path

import pytest

from browser_helpers import fake_target_closed as _fake_target_closed


class _NullNavigation:
    """``page.expect_navigation(...)`` 的上下文替身。"""

    def __enter__(self):
        return None

    def __exit__(self, *exc_info) -> bool:
        return False


class _FakeLoginPage:
    """登录流程的假 Page，只覆盖 ``do_login`` / ``is_logged_in`` 会触达的接口。

    默认模拟真实失败：登录页主按钮存在，点「登录」后跳到 ADFS，但账号输入框不出现。
    ``land_on="portal"`` 则模拟「其实已登录」——点登录后直接回到 BB 门户。
    """

    ADFS_URL = "https://adfs.cuhk.edu.cn/adfs/ls/"
    PORTAL_URL = (
        "https://bb.cuhk.edu.cn/webapps/portal/execute/tabs/tabAction?tab_tab_group_id=_1_1"
    )
    LOGIN_URL = "https://bb.cuhk.edu.cn/webapps/login/"

    def __init__(
        self,
        *,
        url: str = "https://bb.cuhk.edu.cn/webapps/login/",
        land_on: str = "adfs",
        goto_url: str | None = None,
    ) -> None:
        self.url = url
        self.goto_error: Exception | None = None
        self.screenshots: list[str] = []
        self.wait_calls: list[int] = []
        self._land_on = land_on
        self._goto_url = goto_url  # 非空则 goto 后停在指定页面（模拟被踢回登录页）

    def goto(self, url: str, **kwargs):
        if self.goto_error is not None:
            raise self.goto_error
        self.url = self._goto_url or url
        return None

    def wait_for_selector(self, selector: str, timeout=None, state=None):
        # 登录页主按钮存在；其余选择器（ADFS 账号/密码框）一律超时
        if "input[name='login']" in selector:
            return None
        from playwright.sync_api import TimeoutError as PWTimeout

        raise PWTimeout(f"waiting for {selector}")

    def wait_for_timeout(self, ms: int) -> None:
        self.wait_calls.append(ms)

    def expect_navigation(self, **kwargs) -> _NullNavigation:
        return _NullNavigation()

    def click(self, selector: str, **kwargs) -> None:
        self.url = self.ADFS_URL if self._land_on == "adfs" else self.PORTAL_URL

    def screenshot(self, path=None, full_page=False, timeout=None):
        if path:
            Path(path).write_bytes(b"PNG")
            self.screenshots.append(path)

    def content(self) -> str:
        return "<html><body>login page</body></html>"


def test_do_login_timeout_becomes_auth_error_with_artifacts(isolated_env: Path) -> None:
    """选择器超时必须转成退出码 3 的 AuthError，并落截图/HTML，而不是未预期错误。"""
    from bb_sync.blackboard.login import do_login
    from bb_sync.core.errors import AuthError

    page = _FakeLoginPage(url="https://adfs.cuhk.edu.cn/adfs/ls/")
    with pytest.raises(AuthError) as excinfo:
        do_login(page, "s123", "pw")  # type: ignore[arg-type]

    error = excinfo.value
    assert int(error.exit_code) == 3
    assert _FakeLoginPage.ADFS_URL in error.message
    home = isolated_env / ".bb-sync"
    assert (home / "debug_login.png").read_bytes() == b"PNG"
    assert "login page" in (home / "debug_login.html").read_text(encoding="utf-8")


def test_do_login_wraps_unexpected_error_and_dumps(isolated_env: Path) -> None:
    from bb_sync.blackboard.login import do_login
    from bb_sync.core.errors import AuthError

    page = _FakeLoginPage()
    page.goto_error = RuntimeError("连接被重置")
    with pytest.raises(AuthError) as excinfo:
        do_login(page, "s123", "pw")  # type: ignore[arg-type]

    assert "连接被重置" in excinfo.value.message
    assert (isolated_env / ".bb-sync" / "debug_login.html").exists()


def test_is_logged_in_true_when_portal_reached() -> None:
    """停在 BB 门户即视为已登录，不再按页面文案关键词误判。"""
    from bb_sync.blackboard.login import is_logged_in

    assert is_logged_in(_FakeLoginPage()) is True  # type: ignore[arg-type]


def test_is_logged_in_false_when_bounced_to_login() -> None:
    from bb_sync.blackboard.login import is_logged_in

    page = _FakeLoginPage(goto_url=_FakeLoginPage.LOGIN_URL)
    assert is_logged_in(page) is False  # type: ignore[arg-type]


def test_is_logged_in_short_polls_instead_of_fixed_2s_wait() -> None:
    """已登录时只做一次 100ms 确认窗口，不再固定盲等 2s。"""
    from bb_sync.blackboard.login import is_logged_in

    page = _FakeLoginPage(goto_url=_FakeLoginPage.PORTAL_URL)
    assert is_logged_in(page) is True  # type: ignore[arg-type]
    assert page.wait_calls == [100]


def test_is_logged_in_false_wait_is_bounded() -> None:
    from bb_sync.blackboard.login import is_logged_in

    page = _FakeLoginPage(goto_url=_FakeLoginPage.LOGIN_URL)
    assert is_logged_in(page) is False  # type: ignore[arg-type]
    assert page.wait_calls == [100] * 20
    assert sum(page.wait_calls) <= 2000


def test_is_logged_in_catches_delayed_portal_redirect() -> None:
    """短轮询期间 URL 从登录页回到门户也能识别，不靠一次性采样。"""
    from bb_sync.blackboard.login import is_logged_in

    class _DelayedPortalPage(_FakeLoginPage):
        def __init__(self) -> None:
            super().__init__(goto_url=_FakeLoginPage.LOGIN_URL)
            self._remaining = 2

        def wait_for_timeout(self, ms: int) -> None:
            super().wait_for_timeout(ms)
            self._remaining -= 1
            if self._remaining == 0:
                self.url = _FakeLoginPage.PORTAL_URL

    page = _DelayedPortalPage()
    assert is_logged_in(page) is True  # type: ignore[arg-type]
    assert page.wait_calls == [100, 100, 100]


def test_do_login_accepts_already_authenticated_portal() -> None:
    """登录态有效、点登录后回到门户时，不应再去等 ADFS 表单。"""
    from bb_sync.blackboard.login import do_login

    page = _FakeLoginPage(land_on="portal")
    do_login(page, "s123", "pw")  # type: ignore[arg-type]

    assert page.url == _FakeLoginPage.PORTAL_URL
    assert page.screenshots == []  # 成功路径不落调试产物


def test_do_login_propagates_target_closed_without_auth_error_or_debug(
    isolated_env: Path,
) -> None:
    """登录途中浏览器被关掉保留断线语义（退出码 7），不包成 AuthError。"""
    from bb_sync.blackboard.login import do_login
    from bb_sync.core.errors import AuthError

    error = _fake_target_closed("page closed during login")
    page = _FakeLoginPage()
    page.goto_error = error
    with pytest.raises(Exception) as excinfo:
        do_login(page, "s123", "pw")  # type: ignore[arg-type]

    assert excinfo.value is error
    assert not isinstance(excinfo.value, AuthError)
    home = isolated_env / ".bb-sync"
    assert not (home / "debug_login.png").exists()
    assert not (home / "debug_login.html").exists()
