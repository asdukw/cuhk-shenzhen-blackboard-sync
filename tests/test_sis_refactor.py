"""SIS 重构与断线传播测试：覆盖 session/search/cart/service/commands 与包边界约束。"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from playwright._impl._errors import TargetClosedError
from playwright.sync_api import Error as PWError
from playwright.sync_api import Frame, Page

from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import AuthError, NetworkError, NotFoundError, UsageError
from bb_sync.core.output import Console
from bb_sync.creds import Credentials
from bb_sync.sis.cart import CART_ADD_ANCHOR, CART_INPUT, SisCart
from bb_sync.sis.client import SisClient, SisError
from bb_sync.sis.models import Cart, CartChange, Course, LookupResult
from bb_sync.sis.parsing import CourseCode
from bb_sync.sis.search import SisSearch
from bb_sync.sis.session import ADFS_USER, SisSession


class _FakeLocator:
    """可控的伪 Locator，用于按需返回计数或抛出指定 Playwright 异常。"""

    def __init__(
        self,
        *,
        count: int = 0,
        visible: bool = True,
        text: str = "",
        attr_id: str | None = None,
        on_count: Exception | None = None,
        on_click: Exception | None = None,
        on_inner_text: Exception | None = None,
        on_get_attribute: Exception | None = None,
    ) -> None:
        self._count = count
        self._visible = visible
        self._text = text
        self._attr_id = attr_id
        self._on_count = on_count
        self._on_click = on_click
        self._on_inner_text = on_inner_text
        self._on_get_attribute = on_get_attribute

    @property
    def first(self) -> _FakeLocator:
        return self

    def count(self) -> int:
        if self._on_count is not None:
            raise self._on_count
        return self._count

    def is_visible(self) -> bool:
        return self._visible

    def click(self, **_: Any) -> None:
        if self._on_click is not None:
            raise self._on_click

    def inner_text(self, **_: Any) -> str:
        if self._on_inner_text is not None:
            raise self._on_inner_text
        return self._text

    def get_attribute(self, name: str) -> str | None:
        if self._on_get_attribute is not None:
            raise self._on_get_attribute
        return self._attr_id if name == "id" else None

    def press(self, key: str) -> None:
        return None

    def is_checked(self) -> bool:
        return False

    def uncheck(self) -> None:
        return None

    def wait_for(self, **_: Any) -> None:
        return None


class _FakeRequest:
    def __init__(self, *, on_post: Exception | None = None) -> None:
        self._on_post = on_post

    def post(self, url: str, **_: Any) -> Any:
        if self._on_post is not None:
            raise self._on_post
        raise AssertionError("未配置响应")


class _FakeFrame:
    """可控的伪 Frame，记录查询与操作并支持注入异常。"""

    def __init__(
        self,
        *,
        url: str = "https://vpn.cuhk.edu.cn/sis/frame",
        locators: dict[str, _FakeLocator] | None = None,
        default_locator: _FakeLocator | None = None,
        on_eval_all: Exception | None = None,
        on_select_option: Exception | None = None,
        eval_data: Any = None,
    ) -> None:
        self.url = url
        self._locators = locators or {}
        self._default_locator = default_locator or _FakeLocator()
        self._on_eval_all = on_eval_all
        self._on_select_option = on_select_option
        self._eval_data = eval_data if eval_data is not None else {}

    def locator(self, selector: str) -> _FakeLocator:
        return self._locators.get(selector, self._default_locator)

    def eval_on_selector_all(self, selector: str, expression: str, *_: Any) -> Any:
        if self._on_eval_all is not None:
            raise self._on_eval_all
        return []

    def evaluate(self, expression: str, *_: Any) -> Any:
        return self._eval_data

    def select_option(self, selector: str, value: str) -> None:
        if self._on_select_option is not None:
            raise self._on_select_option

    def fill(self, selector: str, value: str) -> None:
        return None


class _FakePage(_FakeFrame):
    """可控的伪 Page，记录 ``wait_for_timeout`` 次数以断言断线不空转。"""

    def __init__(
        self,
        *,
        url: str = "https://vpn.cuhk.edu.cn/",
        target_frame: _FakeFrame | None = None,
        frames: list[_FakeFrame] | None = None,
        request: _FakeRequest | None = None,
        on_goto: Exception | None = None,
        on_fill: Exception | None = None,
        on_wait_for_url: Exception | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(url=url, **kwargs)
        self._target_frame = target_frame
        self.frames = frames or ([] if target_frame is None else [target_frame])
        self.request = request or _FakeRequest()
        self._on_goto = on_goto
        self._on_fill = on_fill
        self._on_wait_for_url = on_wait_for_url
        self.wait_calls: list[int] = []

    def frame(self, *, name: str) -> _FakeFrame | None:
        return self._target_frame if name == "TargetContent" else None

    def goto(self, url: str, **_: Any) -> None:
        if self._on_goto is not None:
            raise self._on_goto

    def wait_for_selector(self, selector: str, **_: Any) -> None:
        return None

    def wait_for_url(self, pattern: Any, **_: Any) -> None:
        if self._on_wait_for_url is not None:
            raise self._on_wait_for_url

    def wait_for_timeout(self, ms: int) -> None:
        self.wait_calls.append(ms)

    def fill(self, selector: str, value: str) -> None:
        if self._on_fill is not None:
            raise self._on_fill

    def click(self, selector: str, **_: Any) -> None:
        return None

    def press(self, selector: str, key: str) -> None:
        return None


def _creds() -> Credentials:
    return Credentials(student_id="123456789", password="secret", source="keyring")


def _session(page: _FakePage, *, headed: bool = False) -> SisSession:
    return SisSession(
        cast(Page, page),
        Console(quiet=True),
        credentials=_creds(),
        headed=headed,
    )


# ------------------------------------------------------------ P0: 断线传播测试


def test_goto_propagates_target_closed_and_wraps_other_pw_error() -> None:
    closed_page = _FakePage(on_goto=TargetClosedError("page closed"))
    with pytest.raises(TargetClosedError) as exc_info:
        _session(closed_page).goto("https://vpn.cuhk.edu.cn", "学校 VPN")
    assert is_target_closed(exc_info.value)

    other_page = _FakePage(on_goto=PWError("net::ERR_CONNECTION_REFUSED"))
    with pytest.raises(NetworkError, match="无法打开学校 VPN"):
        _session(other_page).goto("https://vpn.cuhk.edu.cn", "学校 VPN")


def test_login_vpn_propagates_target_closed_and_wraps_other_pw_error() -> None:
    locators = {"#username": _FakeLocator(count=1)}
    closed_page = _FakePage(
        locators=locators,
        on_wait_for_url=TargetClosedError("browser closed during vpn login"),
    )
    with pytest.raises(TargetClosedError):
        _session(closed_page).login_vpn()

    failed_page = _FakePage(
        locators=locators,
        on_wait_for_url=PWError("invalid credentials"),
    )
    with pytest.raises(AuthError, match="VPN 登录失败"):
        _session(failed_page).login_vpn()


def test_login_adfs_propagates_target_closed_and_wraps_other_pw_error() -> None:
    closed_page = _FakePage(on_fill=TargetClosedError("closed during adfs"))
    with pytest.raises(TargetClosedError):
        _session(closed_page).login_adfs()

    failed_page = _FakePage(on_fill=PWError("element detached"))
    with pytest.raises(AuthError, match="ADFS 登录没有完成"):
        _session(failed_page).login_adfs()


def test_has_and_find_href_propagate_target_closed() -> None:
    closed = TargetClosedError("closed")
    page = _FakePage(default_locator=_FakeLocator(on_count=closed), on_eval_all=closed)
    session = _session(page)

    with pytest.raises(TargetClosedError):
        session.has("#username")
    with pytest.raises(TargetClosedError):
        session.find_href("CLASS_SEARCH.GBL", include_frames=True)


def test_open_class_search_propagates_target_closed_without_spinning() -> None:
    """点击 English 或 ADFS 登录途中关窗应立即向上抛，不空转也不转成 AuthError。"""
    closed = TargetClosedError("closed on english click")
    page = _FakePage(
        locators={
            "a:has-text('English')": _FakeLocator(count=1, on_click=closed),
        },
        on_eval_all=None,
    )
    with pytest.raises(TargetClosedError):
        _session(page).open_class_search()
    assert page.wait_calls == []

    adfs_closed_page = _FakePage(
        locators={ADFS_USER: _FakeLocator(count=1)},
        on_fill=TargetClosedError("closed on adfs"),
    )
    with pytest.raises(TargetClosedError):
        _session(adfs_closed_page, headed=True).open_class_search()
    assert adfs_closed_page.wait_calls == []


def test_wait_for_class_search_href_propagates_target_closed_without_spinning() -> None:
    page = _FakePage(on_eval_all=TargetClosedError("closed"))
    with pytest.raises(TargetClosedError):
        _session(page).wait_for_class_search_href(30)
    assert page.wait_calls == []


def test_poll_propagates_target_closed_immediately_without_spinning() -> None:
    page = _FakePage()
    session = _session(page)

    def _boom() -> str | None:
        raise TargetClosedError("closed in poll")

    with pytest.raises(TargetClosedError):
        session.poll(_boom, timeout_ms=20000, timeout_error=SisError("timeout"))
    assert page.wait_calls == []


def test_search_wait_loops_propagate_target_closed_without_spinning() -> None:
    """Class Search 的全部 _wait_for_* 遇到断线应立刻抛出，绝不空转或错报。"""
    closed = TargetClosedError("closed")
    broken_frame = _FakeFrame(
        default_locator=_FakeLocator(on_count=closed),
        on_eval_all=closed,
    )
    page = _FakePage(target_frame=broken_frame)
    search = SisSearch(_session(page))
    code = CourseCode(subject="MDS", number="5111")

    with pytest.raises(TargetClosedError):
        search.wait_for_form(timeout_ms=20000)
    with pytest.raises(TargetClosedError):
        search.wait_for_results(code, timeout_ms=18000)
    with pytest.raises(TargetClosedError):
        search.wait_for_detail(timeout_ms=20000)
    with pytest.raises(TargetClosedError):
        search.wait_for_sections(1, timeout_ms=15000)
    assert page.wait_calls == []


def test_click_back_to_results_and_search_and_lookup_propagate_target_closed() -> None:
    closed = TargetClosedError("closed")
    back_frame = _FakeFrame(default_locator=_FakeLocator(count=1, on_click=closed))
    page = _FakePage(target_frame=back_frame)
    search = SisSearch(_session(page))

    with pytest.raises(TargetClosedError):
        search.click_back_to_results(cast(Frame, back_frame))

    search_frame = _FakeFrame(on_select_option=closed)
    code = CourseCode(subject="MDS", number="5111")
    with pytest.raises(TargetClosedError):
        search.search(
            cast(Frame, search_frame),
            term_value="2620",
            career_value="TPG",
            code=code,
        )

    other_err_frame = _FakeFrame(on_select_option=PWError("detached"))
    with pytest.raises(SisError, match="SIS 搜索表单提交失败"):
        search.search(
            cast(Frame, other_err_frame),
            term_value="2620",
            career_value="TPG",
            code=code,
        )

    # lookup 外层 except 也必须直接放行 TargetClosedError，而不是包装成 SisError
    lookup_page = _FakePage(on_goto=closed)
    lookup_search = SisSearch(_session(lookup_page))
    with pytest.raises(TargetClosedError):
        lookup_search.lookup([code])


def test_cart_wait_loops_and_helpers_propagate_target_closed() -> None:
    """购物车与选课窗口的所有等待/表单/动作辅助函数都必须即时传播断线。"""
    closed = TargetClosedError("closed")
    broken_frame = _FakeFrame(
        default_locator=_FakeLocator(on_count=closed),
        on_eval_all=closed,
    )
    page = _FakePage(
        target_frame=broken_frame,
        default_locator=_FakeLocator(on_count=closed),
    )
    cart = SisCart(_session(page))

    with pytest.raises(TargetClosedError):
        cart.wait_for_cart(timeout_ms=20000)
    with pytest.raises(TargetClosedError):
        cart.wait_for_form_or_appointments(timeout_ms=15000)
    assert page.wait_calls == []

    # anchor_action_id 遇断线应抛出，普通 PWError 才回退 fallback
    attr_closed_frame = _FakeFrame(
        locators={CART_ADD_ANCHOR: _FakeLocator(count=1, on_get_attribute=closed)}
    )
    with pytest.raises(TargetClosedError):
        SisCart.anchor_action_id(cast(Frame, attr_closed_frame), CART_ADD_ANCHOR, "FALLBACK")

    attr_err_frame = _FakeFrame(
        locators={CART_ADD_ANCHOR: _FakeLocator(count=1, on_get_attribute=PWError("boom"))}
    )
    assert (
        SisCart.anchor_action_id(cast(Frame, attr_err_frame), CART_ADD_ANCHOR, "FALLBACK")
        == "FALLBACK"
    )

    # post_form 遇断线应抛出，普通 PWError 才包装为 NetworkError
    form_target = _FakeFrame(eval_data={"k": "v"})
    post_closed_page = _FakePage(request=_FakeRequest(on_post=closed))
    with pytest.raises(TargetClosedError):
        SisCart(_session(post_closed_page)).post_form(cast(Frame, form_target), ic_action="ACT")

    post_err_page = _FakePage(request=_FakeRequest(on_post=PWError("reset")))
    with pytest.raises(NetworkError, match="提交 SIS 表单失败"):
        SisCart(_session(post_err_page)).post_form(cast(Frame, form_target), ic_action="ACT")


def test_enrollment_window_propagates_target_closed_and_returns_empty_on_normal_error() -> None:
    closed_page = _FakePage(on_goto=TargetClosedError("closed"))
    with pytest.raises(TargetClosedError):
        SisCart(_session(closed_page)).enrollment_window()

    closed_eval_page = _FakePage(on_eval_all=TargetClosedError("closed during eval"))
    with pytest.raises(TargetClosedError):
        SisCart(_session(closed_eval_page)).enrollment_window()

    normal_err_page = _FakePage(on_goto=PWError("network hiccup"))
    assert SisCart(_session(normal_err_page)).enrollment_window() == ""


def test_sis_client_facade_propagates_target_closed() -> None:
    """门面类 SisClient 组合 session/search/cart 且断线路径畅通。"""
    closed = TargetClosedError("browser closed")
    page = _FakePage(on_goto=closed)
    client = SisClient(cast(Page, page), Console(quiet=True), credentials=_creds())

    with pytest.raises(TargetClosedError):
        client.open()
    with pytest.raises(TargetClosedError):
        client.open_cart()
    with pytest.raises(TargetClosedError):
        client.lookup([CourseCode("MDS", "5111")])
    with pytest.raises(TargetClosedError):
        client.cart()
    with pytest.raises(TargetClosedError):
        client.add("1124")
    with pytest.raises(TargetClosedError):
        client.remove("1124")
    with pytest.raises(TargetClosedError):
        client.enrollment_window()


def test_wait_for_results_still_raises_not_found_on_timeout() -> None:
    """非断线场景下超时仍保持原有 NotFoundError 语义。"""
    empty_frame = _FakeFrame(
        locators={
            "body": _FakeLocator(count=1, text="No results"),
        }
    )
    page = _FakePage(target_frame=empty_frame)
    search = SisSearch(_session(page))
    with pytest.raises(NotFoundError, match="MDS5111"):
        search.wait_for_results(CourseCode("MDS", "5111"), timeout_ms=0)


# ------------------------------------------------------------ 服务层与薄 CLI 测试


def test_service_cart_action_dispatches_and_validates_without_browser(monkeypatch) -> None:
    from bb_sync.sis import service as sis_service

    console = Console(quiet=True)
    browser_started = False

    def _forbid_browser(*args: Any, **kwargs: Any) -> Any:
        nonlocal browser_started
        browser_started = True
        raise AssertionError("校验失败前不应启动浏览器")

    monkeypatch.setattr(sis_service.launcher, "open_page", _forbid_browser)
    with pytest.raises(UsageError, match="缺少 class number"):
        sis_service.cart_action(
            action="add", class_number=None, console=console, headed=False, keep_open=False
        )
    with pytest.raises(UsageError, match="不支持的购物车操作"):
        sis_service.cart_action(
            action="enroll", class_number="1124", console=console, headed=False, keep_open=False
        )
    assert browser_started is False

    events: list[str] = []
    fake_page = object()

    class _Ctx:
        def __init__(self, name: str, value: Any) -> None:
            self._name = name
            self._value = value

        def __enter__(self) -> Any:
            events.append(f"{self._name}_enter")
            return self._value

        def __exit__(self, *exc: object) -> bool:
            events.append(f"{self._name}_exit")
            return False

    calls: list[tuple[str, str | None]] = []

    class _FakeClient:
        def __init__(self, page: Any, console: Console, *, headed: bool) -> None:
            assert page is fake_page
            assert headed is True

        def cart(self) -> Cart:
            calls.append(("cart", None))
            return Cart(term_label="2026-27 Term 2", items=[])

        def add(self, class_number: str) -> CartChange:
            calls.append(("add", class_number))
            return CartChange(
                action="add",
                term_label="2026-27 Term 2",
                message="",
                cart=Cart(term_label="2026-27 Term 2", items=[]),
            )

        def remove(self, class_number: str) -> CartChange:
            calls.append(("remove", class_number))
            return CartChange(
                action="remove",
                term_label="2026-27 Term 2",
                message="",
                cart=Cart(term_label="2026-27 Term 2", items=[]),
            )

    monkeypatch.setattr(
        sis_service.launcher, "open_page", lambda *a, **k: _Ctx("open_page", fake_page)
    )
    monkeypatch.setattr(sis_service, "SisClient", _FakeClient)

    res_cart = sis_service.cart_action(
        action="cart", class_number=None, console=console, headed=True, keep_open=False
    )
    res_add = sis_service.cart_action(
        action="add", class_number="1124", console=console, headed=True, keep_open=False
    )
    res_remove = sis_service.cart_action(
        action="remove", class_number="1124", console=console, headed=True, keep_open=False
    )

    assert isinstance(res_cart, Cart)
    assert isinstance(res_add, CartChange) and res_add.action == "add"
    assert isinstance(res_remove, CartChange) and res_remove.action == "remove"
    assert calls == [("cart", None), ("add", "1124"), ("remove", "1124")]
    assert events == [
        "open_page_enter",
        "open_page_exit",
        "open_page_enter",
        "open_page_exit",
        "open_page_enter",
        "open_page_exit",
    ]


def test_commands_sis_is_thin_adapter_and_routes_to_service(cli, monkeypatch) -> None:
    """commands/sis.py 不再直接依赖 Playwright/浏览器启动，只薄层转发到 sis/service.py。"""
    from bb_sync.commands import sis as sis_cmd
    from bb_sync.sis import service as sis_service

    assert not hasattr(sis_cmd, "SUBCOMMAND")
    assert not hasattr(sis_cmd, "sync_playwright")
    assert not hasattr(sis_cmd, "browser_session")
    assert not hasattr(sis_cmd, "connect")
    assert not hasattr(sis_cmd, "SisClient")
    assert "bb-sync --json sis course" in sis_cmd.HELP

    seen: list[tuple[str, Any]] = []

    def fake_lookup(codes, *, term, career, console, headed, keep_open) -> LookupResult:
        seen.append(("lookup", ([c.code for c in codes], term, career, headed, keep_open)))
        return LookupResult(
            term_code="2620",
            term_label="2026-27 Term 2",
            career_code="TPG",
            career_label="Postgraduate Taught",
            courses=[
                Course(
                    code="MDS5111",
                    title="Python Programming",
                    units="3 units",
                    grading_basis="Graded",
                    description="",
                    textbook="",
                    sections=[],
                )
            ],
        )

    def fake_cart(*, action, class_number, console, headed, keep_open) -> Cart:
        seen.append(("cart", (action, class_number, headed, keep_open)))
        return Cart(term_label="2026-27 Term 2", items=[])

    monkeypatch.setattr(sis_service, "lookup_courses", fake_lookup)
    monkeypatch.setattr(sis_service, "cart_action", fake_cart)

    r1 = cli(["--json", "sis", "course", "MDS5111", "--term", "next", "--headed"])
    assert r1.exit_code == 0
    assert json.loads(r1.stdout)["courses"][0]["code"] == "MDS5111"

    r2 = cli(["--json", "sis", "cart", "--keep-open"])
    assert r2.exit_code == 0
    assert json.loads(r2.stdout)["count"] == 0

    assert seen == [
        ("lookup", (["MDS5111"], "next", "TPG", True, False)),
        ("cart", ("cart", None, False, True)),
    ]


def test_sis_target_closed_maps_to_exit_code_7_in_cli(monkeypatch, capsys) -> None:
    """SIS 路径抛出的 TargetClosedError 经 cli.main 顶层统一映射为退出码 7。"""
    from bb_sync import cli as cli_mod
    from bb_sync.sis import service as sis_service

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise TargetClosedError("Target page, context or browser has been closed")

    monkeypatch.setattr(sis_service, "lookup_courses", _boom)
    monkeypatch.setattr(sys, "argv", ["bb-sync", "sis", "course", "MDS5111"])
    with pytest.raises(SystemExit) as exc_info:
        cli_mod.main()

    assert exc_info.value.code == 7
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "浏览器在命令执行途中被关闭" in captured.err


# ------------------------------------------------------------ 架构与冷启动防线


def test_sis_package_has_no_blackboard_coupling_or_dead_constants() -> None:
    """整个 bb_sync.sis 包不得导入 bb_sync.blackboard，且已清理 SIS_HOMEPAGE 死代码。"""
    sis_dir = Path(__file__).resolve().parents[1] / "src" / "bb_sync" / "sis"
    py_files = sorted(sis_dir.glob("*.py"))
    assert py_files

    for path in py_files:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        assert "SIS_HOMEPAGE" not in source, f"{path.name} 不应保留死代码 SIS_HOMEPAGE"
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("bb_sync.blackboard"), (
                        f"{path.name} 不应依赖 {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("bb_sync.blackboard"), (
                    f"{path.name} 不应依赖 {node.module}"
                )

    init_source = (sis_dir / "__init__.py").read_text(encoding="utf-8")
    assert "from __future__ import annotations" in init_source
    assert CART_INPUT  # 确保常量可正常导入


def test_importing_sis_parsing_does_not_pull_in_playwright(tmp_path: Path) -> None:
    """干净子进程中导入 bb_sync.sis 与 bb_sync.sis.parsing 不得拉入 playwright。"""
    src = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import sys\n"
        "import bb_sync.sis\n"
        "import bb_sync.sis.models\n"
        "import bb_sync.sis.outline_parsing\n"
        "import bb_sync.sis.parsing\n"
        "leaked = sorted(m for m in sys.modules if m == 'playwright' or m.startswith('playwright.'))\n"
        "print(','.join(leaked))\n"
    )
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(src) + (os.pathsep + existing if existing else "")
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


# ------------------------------------------------------------ 换帧核对与目标课程防串台


def _mock_clock_page(monkeypatch: pytest.MonkeyPatch) -> Any:
    """用模拟时钟推进 SisSearch 轮询，保证换帧测试瞬间完成。"""
    from unittest.mock import Mock

    from bb_sync.sis import search as sis_search_mod

    page = Mock(spec=Page)
    elapsed_ms = 0

    def advance(milliseconds: int) -> None:
        nonlocal elapsed_ms
        elapsed_ms += milliseconds
        assert elapsed_ms <= 25_000

    clock = Mock()
    clock.monotonic.side_effect = lambda: elapsed_ms / 1000
    monkeypatch.setattr(sis_search_mod, "time", clock)
    page.wait_for_timeout.side_effect = advance
    return page


def _results_frame(course: str, labels: list[str] | None = None) -> Any:
    from unittest.mock import Mock

    frame = Mock(spec=Frame)
    frame.eval_on_selector_all.return_value = {
        "body": f"MDS5111 The following classes match your search criteria: {course}",
        "labels": labels if labels is not None else ["L01-LEC (1124)"],
    }
    return frame


def _detail_frame(title: str, number: str) -> Any:
    from unittest.mock import Mock

    from bb_sync.sis.search import DETAIL_CLASS_NUMBER, DETAIL_TITLE

    frame = Mock(spec=Frame)

    def locator(selector: str) -> Any:
        value = {DETAIL_TITLE: title, DETAIL_CLASS_NUMBER: number}.get(selector, "")
        control = Mock()
        control.count.return_value = int(bool(value))
        control.first.inner_text.return_value = value
        return control

    frame.locator.side_effect = locator
    return frame


@pytest.mark.parametrize("course_text", ["MDS 5111", "MDS-5111", "MDS5111"])
def test_search_waits_for_target_course_across_frame_swap(
    monkeypatch: pytest.MonkeyPatch, course_text: str
) -> None:
    """搜索结果换帧时必须跳过旧课程结果，直到目标课程连续两次稳定一致。"""
    from unittest.mock import Mock

    page = _mock_clock_page(monkeypatch)
    form = Mock(spec=Frame)
    current = _results_frame(course_text)
    page.frame.side_effect = [_results_frame("MDS 5112"), None, current, current]

    search = SisSearch(SisSession(page, Console(quiet=True), credentials=_creds()))
    result, labels = search.search(
        form, term_value="2620", career_value="TPG", code=CourseCode("MDS", "5111")
    )
    assert result is current
    assert labels == ["L01-LEC (1124)"]
    form.locator.return_value.click.assert_called_once()


@pytest.mark.parametrize("stale", ["MDS5111A", "AMDS5111", "MDS5112", ""])
def test_wait_for_results_ignores_stale_or_prefix_course_codes(
    monkeypatch: pytest.MonkeyPatch, stale: str
) -> None:
    page = _mock_clock_page(monkeypatch)
    page.frame.return_value = _results_frame(stale)
    search = SisSearch(SisSession(page, Console(quiet=True), credentials=_creds()))
    with pytest.raises(NotFoundError, match="MDS5111"):
        search.wait_for_results(CourseCode("MDS", "5111"), timeout_ms=600)


def test_wait_for_form_clicks_once_and_retries_only_when_frame_detached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from playwright.sync_api import TimeoutError as PWTimeout

    from bb_sync.sis.search import CATALOG_INPUT, NEW_SEARCH

    for detached in (True, False):
        page = _mock_clock_page(monkeypatch)
        old, replacement, form = (Mock(spec=Frame) for _ in range(3))
        absent = Mock()
        absent.count.return_value = 0
        first, second, field = Mock(), Mock(), Mock()
        for control in (first, second, field):
            control.count.return_value = 1
        old.locator.side_effect = lambda s, _f=first, _a=absent: _f if s == NEW_SEARCH else _a
        replacement.locator.side_effect = lambda s, _s=second, _a=absent: (
            _s if s == NEW_SEARCH else _a
        )
        form.locator.side_effect = lambda s, _fd=field, _a=absent: _fd if s == CATALOG_INPUT else _a
        old.is_detached.return_value = detached
        first.first.click.side_effect = (
            PWError("Frame was detached") if detached else PWTimeout("slow")
        )
        page.frame.side_effect = [old, None, replacement, replacement, form]

        search = SisSearch(SisSession(page, Console(quiet=True), credentials=_creds()))
        assert search.wait_for_form() is form
        first.first.click.assert_called_once()
        assert second.first.click.call_count == int(detached)


def test_wait_for_results_return_and_late_frame_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _mock_clock_page(monkeypatch)
    code = CourseCode("MDS", "5111")
    first = _results_frame("MDS 5111", ["L01-LEC (1124)"])
    updated = _results_frame("MDS 5111", ["L01-LEC (1124)", "L02-LEC (1125)"])
    page.frame.side_effect = [first, None, first, updated, updated]

    search = SisSearch(SisSession(page, Console(quiet=True), credentials=_creds()))
    frame, labels = search.wait_for_results(code)
    assert frame is updated
    assert labels == ["L01-LEC (1124)", "L02-LEC (1125)"]

    # 返回结果页时必须等回原来的教学班列表
    page.frame.side_effect = [_results_frame("MDS5111", ["L02-LEC (1125)"]), first]
    returned, returned_labels = search.wait_for_results(code, expected=["L01-LEC (1124)"])
    assert returned is first
    assert returned_labels == ["L01-LEC (1124)"]


@pytest.mark.parametrize("number", ["1124", ""])
def test_wait_for_detail_verifies_course_section_and_class_number(
    monkeypatch: pytest.MonkeyPatch, number: str
) -> None:
    from bb_sync.sis.parsing import parse_section_label

    page = _mock_clock_page(monkeypatch)
    current = _detail_frame("MDS 5111 - L01 Python Programming", number)
    page.frame.side_effect = [
        _detail_frame("MDS 5112 - L01 Other", "1124"),
        _detail_frame("MDS 5111 - L02 Python Programming", ""),
        _detail_frame("MDS 5111 - L01 Python Programming", "1125"),
        current,
    ]
    search = SisSearch(SisSession(page, Console(quiet=True), credentials=_creds()))
    frame = search.wait_for_detail(CourseCode("MDS", "5111"), parse_section_label("L01-LEC (1124)"))
    assert frame is current


# ------------------------------------------------------------ 购物车多学期选择页适配


def test_pick_latest_cart_term_index_follows_chronological_term_order() -> None:
    from bb_sync.sis.parsing import pick_latest_cart_term_index

    assert pick_latest_cart_term_index(
        [
            ["", "2026-27 Term 1", "Postgraduate Taught", "CUHK(SZ)"],
            ["", "2026-27 Term 2", "Postgraduate Taught", "CUHK(SZ)"],
        ]
    ) == (1, "2026-27 Term 2")

    # 即使 Summer Session 排在 Term 1 之前，也应按真实时间顺序选出最新学期
    assert pick_latest_cart_term_index(
        [
            ["", "2026-27 Summer Session", "Postgraduate Taught", "CUHK(SZ)"],
            ["", "2026-27 Term 1", "Postgraduate Taught", "CUHK(SZ)"],
            ["", "2026-27 Term 2", "Postgraduate Taught", "CUHK(SZ)"],
        ]
    ) == (0, "2026-27 Summer Session")

    assert pick_latest_cart_term_index([["", "Unknown A"], ["", "Unknown B"]]) == (1, "Unknown B")


def test_wait_for_cart_selects_latest_term_from_interstitial_once() -> None:
    """遇到多学期 Select Term 页时应选中最新学期并只点一次 Continue，随后进入购物车。"""
    from bb_sync.sis.cart import CART_TERM_CONTINUE, CART_TERM_RADIO, CART_TERM_TEXT

    state = {"entered": False}
    checked_indices: list[int] = []
    continue_clicks = 0

    class _RadioGroup:
        def count(self) -> int:
            return 0 if state["entered"] else 2

        def nth(self, idx: int) -> Any:
            class _Item:
                def check(self, **_: Any) -> None:
                    checked_indices.append(idx)

            return _Item()

    class _ContinueBtn:
        @property
        def first(self) -> Any:
            return self

        def count(self) -> int:
            return 0 if state["entered"] else 1

        def click(self, **_: Any) -> None:
            nonlocal continue_clicks
            continue_clicks += 1
            state["entered"] = True

    class _DynamicCartPage(_FakePage):
        def locator(self, selector: str) -> Any:
            if selector == CART_INPUT:
                return _FakeLocator(count=1 if state["entered"] else 0)
            if selector == CART_TERM_TEXT:
                return _FakeLocator(count=1 if state["entered"] else 0)
            if selector == CART_TERM_RADIO:
                return _RadioGroup()
            if selector == CART_TERM_CONTINUE:
                return _ContinueBtn()
            return super().locator(selector)

        def eval_on_selector_all(self, selector: str, expression: str, *_: Any) -> Any:
            return [
                ["", "2026-27 Term 1", "Postgraduate Taught", "CUHK(SZ)"],
                ["", "2026-27 Term 2", "Postgraduate Taught", "CUHK(SZ)"],
            ]

    page = _DynamicCartPage(
        url="https://vpn.cuhk.edu.cn/psc/SSR_SSENRL_CART.GBL?STRM=2620",
    )
    cart = SisCart(_session(page))
    target = cart.wait_for_cart(timeout_ms=5000)

    assert target is page
    assert checked_indices == [1]
    assert continue_clicks == 1
    assert cart._cart_url == "https://vpn.cuhk.edu.cn/psc/SSR_SSENRL_CART.GBL?STRM=2620"


def test_wait_for_cart_timeout_reports_enrollment_window_hint() -> None:
    """非选课开放窗口时应给出明确提示，而不是只报笼统的页面未打开。"""
    page = _FakePage(
        locators={
            "body": _FakeLocator(count=1, text="You are not eligible to enroll at this time.")
        }
    )
    cart = SisCart(_session(page))
    with pytest.raises(SisError) as exc_info:
        cart.wait_for_cart(timeout_ms=0)
    assert "选课开放窗口" in exc_info.value.hint


# ------------------------------------------------------------ 购物车两步加车、删除与一致性校验


class _FakeHttpResponse:
    def __init__(self, body: str, *, ok: bool = True, status: int = 200) -> None:
        self._body = body
        self.ok = ok
        self.status = status

    def text(self) -> str:
        return self._body


class _ScriptedRequest:
    """按顺序返回预设响应并记录每次表单 POST 的 URL 与载荷。"""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.posts: list[tuple[str, dict[str, str]]] = []

    def post(self, url: str, *, form: dict[str, str], **_: Any) -> _FakeHttpResponse:
        self.posts.append((url, dict(form)))
        assert self._responses, f"收到超出预期的 POST: {form.get('ICAction')}"
        return _FakeHttpResponse(self._responses.pop(0))


class _CartWorkflowPage(_FakePage):
    """可控的购物车交互页面，支持模拟 fill、POST、reload 后行变化与行删除状态。"""

    def __init__(
        self,
        *,
        responses: list[str],
        rows_sequence: list[list[list[str]]],
        row_state: dict[str, Any] | None = None,
        initial_form: dict[str, str] | None = None,
    ) -> None:
        from bb_sync.sis.cart import CART_DELETE_ANCHOR, CART_TERM_TEXT

        self.scripted_request = _ScriptedRequest(responses)
        self._rows_sequence = list(rows_sequence)
        self._current_rows: list[list[str]] = self._rows_sequence[0]
        self._row_state = row_state
        self._form = dict(
            initial_form
            or {
                "ICStateNum": "90",
                "ICSID": "tok-90",
                "ICAction": "None",
                "DERIVED_REGFRM1_CLASS_NBR": "",
            }
        )
        self.goto_urls: list[str] = []
        super().__init__(
            url="https://vpn.cuhk.edu.cn/psc/SSR_SSENRL_CART.GBL?STRM=2620",
            request=cast(_FakeRequest, self.scripted_request),
            locators={
                CART_INPUT: _FakeLocator(count=1),
                CART_TERM_TEXT: _FakeLocator(
                    count=1, text="2026-27 Term 2 | Postgraduate Taught | CUHK(SZ)"
                ),
                CART_ADD_ANCHOR: _FakeLocator(
                    count=1, attr_id="DERIVED_REGFRM1_SSR_PB_ADDTOLIST2$9$"
                ),
                CART_DELETE_ANCHOR: _FakeLocator(count=1, attr_id="DERIVED_REGFRM1_SSR_PB_DELETE"),
                "body": _FakeLocator(count=1, text="2026-27 Term 2 Shopping Cart"),
            },
        )

    def fill(self, selector: str, value: str) -> None:
        if selector == CART_INPUT:
            self._form["DERIVED_REGFRM1_CLASS_NBR"] = value

    def goto(self, url: str, **_: Any) -> None:
        self.goto_urls.append(url)
        if len(self._rows_sequence) > 1:
            self._rows_sequence.pop(0)
            self._current_rows = self._rows_sequence[0]

    def eval_on_selector_all(self, selector: str, expression: str, *_: Any) -> Any:
        from bb_sync.sis.cart import CART_ROW

        if selector == CART_ROW:
            return self._current_rows
        return []

    def evaluate(self, expression: str, *args: Any) -> Any:
        if "FormData" in expression:
            return dict(self._form)
        if "deleteLink" in expression:
            return self._row_state
        return {}


_ENROLLMENT_PREFS_HTML = (
    "<form id='SSR_SSENRL_CART' name='win0' method='post'>"
    "<input type='hidden' name='ICStateNum' value='91'>"
    "<input type='hidden' name='ICSID' value='tok-91'>"
    "<input type='hidden' name='ICAction' value='None'>"
    "<input type='hidden' name='DERIVED_CLS_DTL_WAIT_LIST_OKAY$125$$chk' value='N'>"
    "<input type='checkbox' name='DERIVED_CLS_DTL_WAIT_LIST_OKAY$125$' value='Y'>"
    "<span id='DERIVED_CLS_DTL_NEXT_PB$280$$span'>"
    "<a name='DERIVED_CLS_DTL_NEXT_PB$280$' id='DERIVED_CLS_DTL_NEXT_PB$280$'>Next</a>"
    "</span></form>"
)

_ADD_SUCCESS_HTML = (
    "<table class='SSSMSGSUCCESSFRAME'>"
    "<span id='DERIVED_SASSMSG_ERROR_TEXT$0'>"
    "MDS 5112 has been added to your Shopping Cart."
    "</span></table>"
)

_ROW_1065 = [
    "",
    "DDA 5001-L02\n(1065)",
    "Fr 09:30 - 12:20",
    "XILI CAMPUS 6E506",
    "Z. LIU",
    "3.00",
    "Open",
    "",
]

_ROW_1200 = [
    "",
    "MDS 5112-L01\n(1200)",
    "Mo 14:30 - 17:20",
    "TBA",
    "L. JIANG",
    "3.00",
    "Open",
    "",
]


def test_sis_cart_add_follows_enrollment_preferences_next_step() -> None:
    """Enter 返回 Enrollment Preferences 时应自动补发 Next 确认，且成功日志不走 warn。"""
    logs: list[tuple[str, str]] = []

    class _SpyConsole(Console):
        def success(self, message: str) -> None:
            logs.append(("success", message))

        def warn(self, message: str) -> None:
            logs.append(("warn", message))

    page = _CartWorkflowPage(
        responses=[_ENROLLMENT_PREFS_HTML, _ADD_SUCCESS_HTML],
        rows_sequence=[[_ROW_1065], [_ROW_1065, _ROW_1200]],
    )
    session = SisSession(cast(Page, page), _SpyConsole(), credentials=_creds())
    cart = SisCart(session)
    cart._cart_url = page.url
    cart.open_cart = lambda: None  # type: ignore[method-assign]

    change = cart.add("1200")
    assert change.action == "add"
    assert change.message == "MDS 5112 has been added to your Shopping Cart."
    assert change.hint == ""
    assert [item.class_number for item in change.cart.items] == ["1065", "1200"]
    assert change.cart.items[1].days_times == "Mo 14:30 - 17:20"
    assert change.cart.items[1].room == "TBA"
    assert change.cart.items[1].units == "3.00"
    assert change.cart.items[1].status == "Open"

    assert len(page.scripted_request.posts) == 2
    first_form = page.scripted_request.posts[0][1]
    second_form = page.scripted_request.posts[1][1]
    assert first_form["ICAction"] == "DERIVED_REGFRM1_SSR_PB_ADDTOLIST2$9$"
    assert first_form["DERIVED_REGFRM1_CLASS_NBR"] == "1200"
    assert second_form["ICAction"] == "DERIVED_CLS_DTL_NEXT_PB$280$"
    assert second_form["ICStateNum"] == "91"
    assert second_form["ICSID"] == "tok-91"
    assert logs == [("success", "[sis] 加入 1200：MDS 5112 has been added to your Shopping Cart.")]


def test_sis_cart_add_handles_duplicate_and_rejected_messages() -> None:
    """重复加车保留 SIS 警告原文不报错；学期不匹配时返回中文建议且走 warn。"""
    dup_html = (
        "<table class='SSSMSGWARNINGFRAME'>"
        "<span id='DERIVED_SASSMSG_ERROR_TEXT$0'>"
        "This class is already in your Shopping Cart.&nbsp; Try another."
        "</span></table>"
    )
    dup_page = _CartWorkflowPage(
        responses=[dup_html],
        rows_sequence=[[_ROW_1065, _ROW_1200], [_ROW_1065, _ROW_1200]],
    )
    dup_cart = SisCart(_session(dup_page))
    dup_cart._cart_url = dup_page.url
    dup_cart.open_cart = lambda: None  # type: ignore[method-assign]

    dup = dup_cart.add("1200")
    assert dup.message == "This class is already in your Shopping Cart. Try another."
    assert dup.hint == ""
    assert len(dup_page.scripted_request.posts) == 1

    inv_html = (
        "<table class='SSSMSGWARNINGFRAME'>"
        "<span id='DERIVED_SASSMSG_ERROR_TEXT$0'>"
        "The class number entered is not valid for this term.&nbsp; Try another."
        "</span></table>"
    )
    inv_page = _CartWorkflowPage(
        responses=[inv_html],
        rows_sequence=[[_ROW_1065], [_ROW_1065]],
    )
    inv_cart = SisCart(_session(inv_page))
    inv_cart._cart_url = inv_page.url
    inv_cart.open_cart = lambda: None  # type: ignore[method-assign]
    inv_cart.enrollment_window = lambda: "2027-01-05 09:00 - 17:00"  # type: ignore[method-assign]

    inv = inv_cart.add("99999")
    assert inv.message == "The class number entered is not valid for this term. Try another."
    assert "不属于该学期" in inv.hint
    assert "2027-01-05 09:00 - 17:00" in inv.hint


def test_sis_cart_add_rejects_silent_failure_and_manual_selection_pages() -> None:
    """目标未入车且无任何提示、或遇到需手动选择的关联班次页/死循环时必须抛 SisError。"""
    # 1) 异常静默：未入车且无提示
    silent_page = _CartWorkflowPage(
        responses=["<html><body>Shopping Cart</body></html>"],
        rows_sequence=[[_ROW_1065], [_ROW_1065]],
    )
    silent_cart = SisCart(_session(silent_page))
    silent_cart._cart_url = silent_page.url
    silent_cart.open_cart = lambda: None  # type: ignore[method-assign]
    with pytest.raises(SisError, match="未生效，且 SIS 未返回提示信息"):
        silent_cart.add("1200")

    # 2) 关联教学班需手动选择：遇到未勾选/多选 radio 立即停止，不发 Next
    related_html = (
        "<form><input type='hidden' name='ICStateNum' value='91'>"
        "<input type='radio' name='SSR_CLS_TBL_R1$sels$0' value='0'>"
        "<input type='radio' name='SSR_CLS_TBL_R1$sels$0' value='1'>"
        "<a id='DERIVED_CLS_DTL_NEXT_PB$280$'>Next</a></form>"
    )
    rel_page = _CartWorkflowPage(
        responses=[related_html],
        rows_sequence=[[_ROW_1065]],
    )
    rel_cart = SisCart(_session(rel_page))
    rel_cart._cart_url = rel_page.url
    rel_cart.open_cart = lambda: None  # type: ignore[method-assign]
    with pytest.raises(SisError, match="手动选择关联教学班"):
        rel_cart.add("1200")
    assert len(rel_page.scripted_request.posts) == 1

    # 3) 中间页超过最大确认步数（3 步）仍带 Next：报明确错误不死循环
    loop_page = _CartWorkflowPage(
        responses=[_ENROLLMENT_PREFS_HTML] * 4,
        rows_sequence=[[_ROW_1065]],
    )
    loop_cart = SisCart(_session(loop_page))
    loop_cart._cart_url = loop_page.url
    loop_cart.open_cart = lambda: None  # type: ignore[method-assign]
    with pytest.raises(SisError, match="停留在确认页未能完成"):
        loop_cart.add("1200")
    assert len(loop_page.scripted_request.posts) == 4

    # 4) 确认页自身出现 SIS 错误消息（如缺少 Permission Nbr）时应立即中止循环并透出原文
    pref_err_html = (
        "<form><input type='hidden' name='ICStateNum' value='92'>"
        "<span id='DERIVED_SASSMSG_ERROR_TEXT$0'>Permission Number is required.</span>"
        "<a id='DERIVED_CLS_DTL_NEXT_PB$280$'>Next</a></form>"
    )
    err_page = _CartWorkflowPage(
        responses=[_ENROLLMENT_PREFS_HTML, pref_err_html],
        rows_sequence=[[_ROW_1065], [_ROW_1065]],
    )
    err_cart = SisCart(_session(err_page))
    err_cart._cart_url = err_page.url
    err_cart.open_cart = lambda: None  # type: ignore[method-assign]
    err_change = err_cart.add("1200")
    assert err_change.message == "Permission Number is required."
    assert len(err_page.scripted_request.posts) == 2


def test_sis_read_cart_requests_img_alt_fallback_for_status_column() -> None:
    """read_cart 提取单元格时应包含 img[alt] 回退逻辑并正确映射真实 8 列结构。"""
    seen_expr: list[str] = []

    class _InspectRowsPage(_CartWorkflowPage):
        def eval_on_selector_all(self, selector: str, expression: str, *args: Any) -> Any:
            seen_expr.append(expression)
            return super().eval_on_selector_all(selector, expression, *args)

    page = _InspectRowsPage(responses=[], rows_sequence=[[_ROW_1065]])
    cart = SisCart(_session(page))
    cart_page = cart.read_cart(cast(Page, page))

    assert any("img[alt]" in expr for expr in seen_expr)
    assert cart_page.term_label == "2026-27 Term 2"
    assert len(cart_page.items) == 1
    item = cart_page.items[0]
    assert item.course_code == "DDA5001"
    assert item.title == ""
    assert item.days_times == "Fr 09:30 - 12:20"
    assert item.room == "XILI CAMPUS 6E506"
    assert item.instructor == "Z. LIU"
    assert item.units == "3.00"
    assert item.status == "Open"


def test_sis_cart_remove_syncs_hidden_chk_field_and_verifies_removal() -> None:
    """删除行时必须同步把 P_SELECT$chk$<idx> 置为 Y，并在删除后核验条目已移出。"""
    ok_page = _CartWorkflowPage(
        responses=["<html><body>Shopping Cart</body></html>"],
        rows_sequence=[[_ROW_1065, _ROW_1200], [_ROW_1065]],
        row_state={
            "fields": {"P_SELECT$chk$1": "N"},
            "checkboxes": ["P_SELECT$1"],
            "deleteLink": "",
        },
        initial_form={
            "ICStateNum": "92",
            "ICSID": "tok-92",
            "P_SELECT$chk$0": "N",
            "P_SELECT$chk$1": "N",
        },
    )
    ok_cart = SisCart(_session(ok_page))
    ok_cart._cart_url = ok_page.url
    ok_cart.open_cart = lambda: None  # type: ignore[method-assign]

    removed = ok_cart.remove("1200")
    assert removed.action == "remove"
    assert [item.class_number for item in removed.cart.items] == ["1065"]
    posted = ok_page.scripted_request.posts[0][1]
    assert posted["ICAction"] == "DERIVED_REGFRM1_SSR_PB_DELETE"
    assert posted["P_SELECT$1"] == "Y"
    assert posted["P_SELECT$chk$1"] == "Y"
    assert posted["P_SELECT$chk$0"] == "N"

    # 若 SIS 拒绝（如未选中任何课）导致条目仍在车内，必须抛 SisError
    fail_html = (
        "<table class='SSSMSGWARNINGFRAME'>"
        "<span id='DERIVED_SASSMSG_ERROR_TEXT$0'>You must select at least one class.</span>"
        "</table>"
    )
    fail_page = _CartWorkflowPage(
        responses=[fail_html],
        rows_sequence=[[_ROW_1065, _ROW_1200], [_ROW_1065, _ROW_1200]],
        row_state={
            "fields": {"P_SELECT$chk$1": "N"},
            "checkboxes": ["P_SELECT$1"],
            "deleteLink": "",
        },
    )
    fail_cart = SisCart(_session(fail_page))
    fail_cart._cart_url = fail_page.url
    fail_cart.open_cart = lambda: None  # type: ignore[method-assign]
    with pytest.raises(SisError, match="移除 1200 未生效：You must select at least one class"):
        fail_cart.remove("1200")
