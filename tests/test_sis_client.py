"""使用模拟页面核对 SIS 导航、表单提交和异步帧切换。"""

from __future__ import annotations

from unittest.mock import Mock, call

import pytest
from playwright.sync_api import Error as PWError
from playwright.sync_api import Frame, Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.core.errors import NetworkError, NotFoundError
from bb_sync.core.output import Console
from bb_sync.sis import client
from bb_sync.sis.parsing import parse_course_code, parse_section_label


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


@pytest.fixture
def page(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """轮询只推进模拟时间，不改动其他模块的时钟。"""
    page = Mock(spec=Page)
    elapsed_ms = 0

    def advance(milliseconds: int) -> None:
        nonlocal elapsed_ms
        elapsed_ms += milliseconds
        assert elapsed_ms <= 25_000

    clock = Mock()
    clock.monotonic.side_effect = lambda: elapsed_ms / 1000
    monkeypatch.setattr(client, "time", clock)
    page.wait_for_timeout.side_effect = advance
    return page


_CODE = parse_course_code("MDS5111")
_LABEL = "L01-LEC (1124)"


def _results(course: str, label: str = _LABEL) -> Mock:
    frame = Mock(spec=Frame)
    frame.eval_on_selector_all.return_value = {
        "body": f"MDS5111 The following classes match your search criteria: {course}",
        "labels": [label],
    }
    return frame


@pytest.mark.parametrize("course", ["MDS 5111", "MDS-5111", "MDS5111"])
def test_search_waits_for_target_course_without_repeating_click(page: Mock, course: str) -> None:
    form = Mock(spec=Frame)
    current = _results(course)
    page.frame.side_effect = [_results("MDS 5112"), None, current, current]
    result, labels = client.SisClient(page, Console(quiet=True))._search(
        form, term_value="2620", career_value="TPG", code=_CODE
    )
    assert result is current and labels == [_LABEL]
    form.locator.return_value.click.assert_called_once()
    assert page.wait_for_timeout.call_args_list == [call(300)] * 4


@pytest.mark.parametrize("stale", ["MDS5111A", "AMDS5111", "MDS5112", ""])
def test_results_timeout_ignores_stale_or_partial_code(page: Mock, stale: str) -> None:
    page.frame.return_value = _results(stale)
    with pytest.raises(NotFoundError, match="MDS5111"):
        client.SisClient(page, Console(quiet=True))._wait_for_results(_CODE, timeout_ms=600)
    assert page.wait_for_timeout.call_count == 2
    page.request.post.assert_not_called()


def test_form_transition_clicks_each_action_once(page: Mock) -> None:
    old, current = Mock(spec=Frame), Mock(spec=Frame)
    button = Mock()
    button.count.return_value = 1
    absent = Mock()
    absent.count.return_value = 0
    old.locator.side_effect = lambda s: button if s == client.NEW_SEARCH else absent
    current.locator.side_effect = lambda s: button if s == client.CATALOG_INPUT else absent
    page.frame.side_effect = [old, old, None, current]
    assert client.SisClient(page, Console(quiet=True))._wait_for_form() is current
    button.first.click.assert_called_once()


@pytest.mark.parametrize("detached", [True, False])
def test_search_form_retries_only_after_detached_frame(page: Mock, detached: bool) -> None:
    old, replacement, form = (Mock(spec=Frame) for _ in range(3))
    absent = Mock()
    absent.count.return_value = 0
    first, second, field = Mock(), Mock(), Mock()
    for control in (first, second, field):
        control.count.return_value = 1
    old.locator.side_effect = lambda s: first if s == client.NEW_SEARCH else absent
    replacement.locator.side_effect = lambda s: second if s == client.NEW_SEARCH else absent
    form.locator.side_effect = lambda s: field if s == client.CATALOG_INPUT else absent
    old.is_detached.return_value = detached
    first.first.click.side_effect = PWError("Frame was detached") if detached else PWTimeout("slow")
    page.frame.side_effect = [old, None, replacement, replacement, form]

    assert client.SisClient(page, Console(quiet=True))._wait_for_form() is form
    first.first.click.assert_called_once()
    assert second.first.click.call_count == int(detached)
    page.request.post.assert_not_called()


def test_return_to_results_waits_for_the_original_sections(page: Mock) -> None:
    current = _results("MDS5111")
    page.frame.side_effect = [_results("MDS5111", "L02-LEC (1125)"), current]
    frame, labels = client.SisClient(page, Console(quiet=True))._wait_for_results(
        _CODE, expected=[_LABEL]
    )
    assert frame is current and labels == [_LABEL]


def _detail(title: str, number: str) -> Mock:
    frame = Mock(spec=Frame)

    def locator(selector: str) -> Mock:
        value = {client.DETAIL_TITLE: title, client.DETAIL_CLASS_NUMBER: number}.get(selector, "")
        control = Mock()
        control.count.return_value = int(bool(value))
        control.first.inner_text.return_value = value
        return control

    frame.locator.side_effect = locator
    return frame


@pytest.mark.parametrize("number", ["1124", ""])
def test_detail_checks_the_course_and_section(page: Mock, number: str) -> None:
    current = _detail("MDS 5111 - L01 Python Programming", number)
    page.frame.side_effect = [
        _detail("MDS 5112 - L01 Other", "1124"),
        _detail("MDS 5111 - L02 Python Programming", ""),
        _detail("MDS 5111 - L01 Python Programming", "1125"),
        current,
    ]
    frame = client.SisClient(page, Console(quiet=True))._wait_for_detail(
        _CODE, parse_section_label(_LABEL)
    )
    assert frame is current


def test_result_poll_propagates_closed_target(page: Mock) -> None:
    closed = type("TargetClosedError", (PWError,), {"__module__": "playwright._impl._errors"})
    page.frame.return_value.eval_on_selector_all.side_effect = closed("closed")
    with pytest.raises(closed):
        client.SisClient(page, Console(quiet=True))._wait_for_results(_CODE)
    page.wait_for_timeout.assert_not_called()


def test_cart_post_is_not_retried_after_timeout(page: Mock) -> None:
    frame = Mock(spec=Frame)
    frame.url = "https://vpn.cuhk.edu.cn/current/cart"
    frame.evaluate.return_value = {"state": "current"}
    page.request.post.side_effect = PWTimeout("timeout")
    with pytest.raises(NetworkError):
        client.SisClient(page, Console(quiet=True))._post_form(frame, ic_action="cart")
    page.request.post.assert_called_once()


def test_results_wait_for_late_sections_after_a_frame_replacement(page: Mock) -> None:
    first = _results("MDS 5111")
    current = _results("MDS 5111")
    labels = [_LABEL, "L02-LEC (1125)"]
    current.eval_on_selector_all.return_value["labels"] = labels
    page.frame.side_effect = [first, None, first, current, current]
    result, actual = client.SisClient(page, Console(quiet=True))._wait_for_results(_CODE)
    assert result is current and actual == labels
