"""港中深 ADFS SSO 共享选择器与表单提交辅助。

Blackboard（``bb.cuhk.edu.cn``）与 SIS（经 ``vpn.cuhk.edu.cn`` 访问
``sis.cuhk.edu.cn``）共用同一套校内 ADFS（STS）登录页：常见形态为分页式
（第一页填账号 → 点「下一步」→ 第二页填密码 → 点「登录」），少数配置会在
同一页同时展示账号与密码框。

关键约束：

- **冷启动零重依赖**：模块顶层不导入 Playwright，仅在 ``TYPE_CHECKING`` 下标注
  ``Page``，超时异常类型按需延迟导入；
- **断线传播**：所有容错边界遇到 Playwright ``TargetClosedError`` 一律经
  :func:`bb_sync.browser.errors.is_target_closed` 向上传播，不降级、不吞掉。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from bb_sync.browser.errors import is_target_closed

if TYPE_CHECKING:
    from playwright.sync_api import Page

#: ADFS 账号与密码输入框选择器
ADFS_USER = "input[name='userNameInput'], #userNameInput"
ADFS_PASS = "input[name='PasswordInput'], #passwordInput"

#: ADFS 第一页「下一步」按钮选择器（含仅匹配可见元素的变体）
ADFS_NEXT = "#nextButton, #submitButton"
ADFS_NEXT_VISIBLE = "#nextButton:visible, #submitButton:visible"

#: ADFS 密码页「登录」按钮选择器（含仅匹配可见元素的变体）
ADFS_SUBMIT = "#submitButton, #nextButton, span.submit"
ADFS_SUBMIT_VISIBLE = "#submitButton:visible, #nextButton:visible, span.submit:visible"

#: ADFS 登录错误提示选择器（账号/密码错误、账户锁定等）
ADFS_ERROR = "#errorText, #error .errorText, #error"


def _is_pw_timeout(exc: BaseException) -> bool:
    """判断异常是否为 Playwright 超时（延迟导入，避免模块顶层拖入 Playwright）。"""
    from playwright.sync_api import TimeoutError as PWTimeout

    return isinstance(exc, PWTimeout)


def _click_or_enter(
    page: Page,
    *,
    visible_selector: str,
    enter_selector: str,
    timeout_ms: int,
) -> None:
    """优先点击可见按钮；无可见按钮或点击超时时在输入框按 Enter 提交。

    断线异常（``TargetClosedError``）与其他非超时异常一律向上传播。
    """
    button = page.locator(visible_selector)
    if button.count() > 0:
        try:
            button.first.click(timeout=timeout_ms)
            return
        except Exception as exc:
            if is_target_closed(exc) or not _is_pw_timeout(exc):
                raise
    page.press(enter_selector, "Enter")


def read_adfs_error(page: Page) -> str:
    """读取 ADFS 页面上当前可见的错误提示文案；无可见错误或读取失败返回空串。

    浏览器/页面已关闭（``TargetClosedError``）一律向上传播。
    """
    try:
        locator = page.locator(ADFS_ERROR).first
        if not locator.is_visible():
            return ""
        text = locator.inner_text()
    except Exception as exc:
        if is_target_closed(exc):
            raise
        return ""
    return " ".join(text.split())


def submit_adfs_login(
    page: Page,
    username: str,
    password: str,
    *,
    wait_for_user: bool = True,
    user_timeout_ms: int = 20000,
    action_timeout_ms: int = 8000,
    password_timeout_ms: int = 20000,
    wait_for_navigation: bool = False,
    navigation_timeout_ms: int = 30000,
) -> None:
    """在 ADFS 登录页填写账号与密码并提交（兼容分页式与同页式表单）。

    参数说明：

    - ``wait_for_user``：进入前是否先等待账号输入框出现。Blackboard 在点击站点登录
      按钮后调用，建议保持 ``True``；SIS 已在外部轮询确认表单出现，可传 ``False``。
    - ``wait_for_navigation``：提交密码时是否用 ``page.expect_navigation`` 等待
      ``domcontentloaded``（超时后自动在密码框按 Enter 并等待加载完成）。Blackboard
      建议传 ``True``；SIS 在 VPN 反向代理下由外层轮询目标入口，保持 ``False``。
    - ``user_timeout_ms`` / ``action_timeout_ms`` / ``password_timeout_ms`` /
      ``navigation_timeout_ms``：各阶段毫秒级超时。

    本函数不做错误文案包装，也不吞掉 ``TargetClosedError``：由调用方按站点语境决定
    是否保存调试现场或转译为 :class:`~bb_sync.core.errors.AuthError`。
    """
    if wait_for_user:
        page.wait_for_selector(ADFS_USER, timeout=user_timeout_ms)

    page.fill(ADFS_USER, username)

    password_input = page.locator(ADFS_PASS).first
    if not password_input.is_visible():
        _click_or_enter(
            page,
            visible_selector=ADFS_NEXT_VISIBLE,
            enter_selector=ADFS_USER,
            timeout_ms=action_timeout_ms,
        )
        password_input.wait_for(state="visible", timeout=password_timeout_ms)

    page.fill(ADFS_PASS, password)

    if wait_for_navigation:
        try:
            with page.expect_navigation(
                wait_until="domcontentloaded", timeout=navigation_timeout_ms
            ):
                _click_or_enter(
                    page,
                    visible_selector=ADFS_SUBMIT_VISIBLE,
                    enter_selector=ADFS_PASS,
                    timeout_ms=action_timeout_ms,
                )
        except Exception as exc:
            if is_target_closed(exc) or not _is_pw_timeout(exc):
                raise
            page.press(ADFS_PASS, "Enter")
            page.wait_for_load_state("domcontentloaded", timeout=password_timeout_ms)
        return

    _click_or_enter(
        page,
        visible_selector=ADFS_SUBMIT_VISIBLE,
        enter_selector=ADFS_PASS,
        timeout_ms=action_timeout_ms,
    )


__all__ = [
    "ADFS_ERROR",
    "ADFS_NEXT",
    "ADFS_NEXT_VISIBLE",
    "ADFS_PASS",
    "ADFS_SUBMIT",
    "ADFS_SUBMIT_VISIBLE",
    "ADFS_USER",
    "read_adfs_error",
    "submit_adfs_login",
]
