"""使用模拟页面核对 SIS 导航、表单提交和异步帧切换。"""

from __future__ import annotations

from unittest.mock import Mock

from playwright.sync_api import Frame, Page

from bb_sync.core.output import Console
from bb_sync.sis import client


def test_cart_post_uses_current_frame_url_once() -> None:
    page = Mock(spec=Page)
    frame = Mock(spec=Frame)
    frame.url = "https://vpn.cuhk.edu.cn/current/cart"
    frame.evaluate.return_value = {"state": "current"}
    page.request.post.return_value.ok = True
    page.request.post.return_value.text.return_value = "cart response"

    result = client.SisClient(page, Console(quiet=True))._post_form(frame, ic_action="cart")
    assert result == "cart response"
    page.request.post.assert_called_once_with(
        frame.url, form={"state": "current", "ICAction": "cart"}, timeout=60_000
    )


def test_enrollment_window_starts_at_vpn_rewritten_home() -> None:
    page = Mock(spec=Page)
    page.frames = []
    page.eval_on_selector_all.return_value = None
    assert client.SisClient(page, Console(quiet=True)).enrollment_window() == ""
    page.goto.assert_called_once_with(
        "https://vpn.cuhk.edu.cn/+CSCO+0075676763663A2F2F6676662E706875782E7271682E7061++"
        "/psp/csprd/EMPLOYEE/HRMS/h/?tab=STUDENT_HOMEPAGE",
        wait_until="domcontentloaded",
        timeout=60_000,
    )
