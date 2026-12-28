"""浏览器基础设施单元测试：leases、原子写状态、open_page 与共享 ADFS 模块。"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from bb_sync.browser import adfs, launcher, leases
from bb_sync.core.errors import EnvironmentError_, ExitCode
from bb_sync.core.output import Console


def _fake_target_closed(message: str = "Target page, context or browser has been closed"):
    """构造带 Playwright 模块前缀的伪 ``TargetClosedError``（不依赖启动真实浏览器）。"""

    class TargetClosedError(Exception):
        pass

    TargetClosedError.__module__ = "playwright._impl._errors"
    return TargetClosedError(message)


def _fake_pw_timeout(message: str = "Timeout 8000ms exceeded"):
    """构造 Playwright ``TimeoutError`` 实例。"""
    from playwright.sync_api import TimeoutError as PWTimeout

    return PWTimeout(message)


# ---------------------------------------------------------------- 冷启动零重依赖


def test_browser_modules_do_not_eagerly_import_playwright() -> None:
    """导入 launcher / leases / adfs 不得把 playwright 拖进进程。"""
    code = (
        "import sys; "
        "import bb_sync.browser.leases; "
        "import bb_sync.browser.launcher; "
        "import bb_sync.browser.adfs; "
        "loaded = [m for m in sys.modules if m == 'playwright' or m.startswith('playwright.')]; "
        "assert not loaded, f'unexpected playwright imports: {loaded}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


# ---------------------------------------------------------------- leases 模块


def test_leases_paths_and_file_lock_lifecycle(tmp_path: Path) -> None:
    """FileLock 互斥、超时与幂等释放，以及路径约定。"""
    directory = leases.lease_dir(tmp_path)
    assert directory == tmp_path / leases.LEASE_DIR_NAME
    lock_path, meta_path = leases.lease_paths(directory, "sess1")
    assert lock_path == directory / "sess1.lock"
    assert meta_path == directory / "sess1.json"

    first = leases.FileLock(lock_path)
    second = leases.FileLock(lock_path)
    assert first.try_acquire() is True
    try:
        assert lock_path.stat().st_size == 1
        assert second.try_acquire() is False
        assert second.acquire(timeout=0.01) is False
    finally:
        first.release()
        first.release()  # 幂等释放不报错

    assert second.acquire(timeout=0.05) is True
    second.release()


def test_leases_control_lock_reentrant_and_cross_thread(tmp_path: Path) -> None:
    """control_lock 同线程可重入，跨线程互斥并在超时后抛 EnvironmentError_。"""
    directory = leases.lease_dir(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    with (
        leases.control_lock(directory, timeout=0.5),
        leases.control_lock(directory, timeout=0.01),
    ):
        pass

    def holder() -> None:
        try:
            with leases.control_lock(directory, timeout=1.0):
                entered.set()
                release.wait(2.0)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert entered.wait(1.0)
    try:
        with (
            pytest.raises(EnvironmentError_) as excinfo,
            leases.control_lock(directory, timeout=0.02),
        ):
            pass
        assert excinfo.value.exit_code == ExitCode.ENVIRONMENT_ERROR
    finally:
        release.set()
        thread.join(2.0)
    assert errors == []


def test_leases_write_and_read_record_edge_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """write_lease_json 原子落盘且失败清理临时文件；read_lease_record 拒绝损坏数据。"""
    target = tmp_path / "abc.json"
    record = leases.LeaseRecord(
        session_id="abc",
        pid=12345,
        browser="chrome",
        executable="/usr/bin/chrome",
        port=9222,
        headed=True,
        started_at="2026-01-01T00:00:00+0800",
    )
    leases.write_lease_json(target, record)
    assert leases.read_lease_record(target) == record
    assert not target.with_name(".abc.json.tmp").exists()

    # 替换失败时保留旧文件并清理 .tmp
    def boom(_src: Any, _dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        leases.write_lease_json(target, record)
    assert leases.read_lease_record(target) == record
    assert not target.with_name(".abc.json.tmp").exists()

    # 缺失 / 非 JSON / 非 dict / 缺字段均返回 None
    assert leases.read_lease_record(tmp_path / "missing.json") is None
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    assert leases.read_lease_record(bad_json) is None
    list_json = tmp_path / "list.json"
    list_json.write_text("[1, 2]", encoding="utf-8")
    assert leases.read_lease_record(list_json) is None
    partial = tmp_path / "partial.json"
    partial.write_text(json.dumps({"session_id": "x"}), encoding="utf-8")
    assert leases.read_lease_record(partial) is None


def test_leases_register_rollback_on_write_error_and_scan(tmp_path: Path, capsys) -> None:
    """元数据写入失败时回滚已持有的锁文件；scan_active_leases 区分陈旧与活跃租约。"""
    directory = leases.lease_dir(tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    session = launcher.Session(browser, 4321, "ws://127.0.0.1:4321/x", headed=False)

    def fail_write(_path: Path, _record: leases.LeaseRecord) -> None:
        raise OSError("read-only fs")

    with pytest.raises(EnvironmentError_) as excinfo:
        leases.register_lease(directory, session, write_json=fail_write)
    assert excinfo.value.exit_code == ExitCode.ENVIRONMENT_ERROR
    assert list(directory.iterdir()) == []

    # 正常登记 + 陈旧/孤儿清理 + 活跃租约保留
    handle = leases.register_lease(directory, session)
    try:
        stale_lock, stale_meta = leases.lease_paths(directory, "stale")
        stale_lock.write_bytes(b"\0")
        stale_meta.write_text("{}", encoding="utf-8")
        orphan = directory / "orphan.json"
        orphan.write_text("{}", encoding="utf-8")

        active = leases.scan_active_leases(directory, Console(quiet=True))
        assert len(active) == 1
        assert active[0].session_id == handle.session_id
        assert active[0].record is not None
        assert active[0].record.port == 4321
        assert not stale_lock.exists() and not stale_meta.exists() and not orphan.exists()
    finally:
        handle.release()
        handle.release()  # 幂等
    assert not handle.lock_path.exists() and not handle.meta_path.exists()
    capsys.readouterr()


# ---------------------------------------------------------------- _write_state 原子替换


def test_write_state_uses_atomic_replace_and_preserves_old_on_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """_write_state 经同目录临时文件 + os.replace 落盘；失败时不破坏既有状态文件。"""
    state_file = tmp_path / "profile" / "session.json"
    monkeypatch.setattr(launcher, "PROFILE_ROOT", tmp_path / "profile")
    monkeypatch.setattr(launcher, "STATE_FILE", state_file)

    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    first_session = launcher.Session(browser, 1111, "ws://127.0.0.1:1111/x", headed=False)
    second_session = launcher.Session(browser, 2222, "ws://127.0.0.1:2222/x", headed=True)

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replace_calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    launcher._write_state(first_session)

    assert len(replace_calls) == 1
    src, dst = replace_calls[0]
    assert dst == state_file
    assert src.parent == state_file.parent
    assert src.name.startswith(f".{state_file.name}.") and src.name.endswith(".tmp")
    assert not src.exists()
    assert json.loads(state_file.read_text(encoding="utf-8"))["port"] == 1111

    # 模拟 os.replace 失败：旧内容完整保留、不残留临时文件、向 stderr 记一条警告
    def failing_replace(_src: Any, _dst: Any) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", failing_replace)
    console = Console(quiet=True)
    launcher._write_state(second_session, console)

    assert json.loads(state_file.read_text(encoding="utf-8"))["port"] == 1111
    leftovers = [p for p in state_file.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    assert "写入运行状态失败" in capsys.readouterr().err


# ---------------------------------------------------------------- open_page 上下文


def test_open_page_lifecycle_ordering_and_exception_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """open_page 按 browser_session -> playwright -> connect 顺序进入，逆序清理。"""
    events: list[str] = []
    received_args: list[tuple[bool, bool]] = []
    browser_obj = launcher.Browser("chrome", tmp_path / "chrome.exe")
    fake_session = launcher.Session(browser_obj, 9999, "ws://127.0.0.1:9999/x", headed=True)

    class _FakePage:
        def __init__(self, *, fail_close: bool = False) -> None:
            self.closed = False
            self.fail_close = fail_close

        def close(self) -> None:
            events.append("page_close")
            self.closed = True
            if self.fail_close:
                raise RuntimeError("close failed")

    class _FakeBrowserMeta:
        version = "131.0.0"

    class _FakeContext:
        browser = _FakeBrowserMeta()

        def __init__(self, page: _FakePage) -> None:
            self._page = page

        def add_init_script(self, _script: str) -> None:
            events.append("stealth")

        def new_page(self) -> _FakePage:
            events.append("new_page")
            return self._page

    class _FakePwBrowser:
        def __init__(self, ctx: _FakeContext) -> None:
            self.contexts = [ctx]

    class _FakeChromium:
        def __init__(self, pw_browser: _FakePwBrowser) -> None:
            self._pw_browser = pw_browser

        def connect_over_cdp(self, url: str, timeout: int) -> _FakePwBrowser:
            events.append(f"cdp_connect:{url}")
            return self._pw_browser

    def make_pw(page: _FakePage):
        ctx = _FakeContext(page)
        pw_browser = _FakePwBrowser(ctx)

        class _FakePlaywright:
            chromium = _FakeChromium(pw_browser)

            def __enter__(self) -> _FakePlaywright:
                events.append("pw_enter")
                return self

            def __exit__(self, *_exc: object) -> bool:
                events.append("pw_exit")
                return False

        return _FakePlaywright()

    @contextlib.contextmanager
    def fake_browser_session(
        _console: Console = launcher._SILENT, *, headed: bool = False, keep_open: bool = False
    ):
        received_args.append((headed, keep_open))
        events.append("session_enter")
        try:
            yield fake_session
        finally:
            events.append("session_exit")

    monkeypatch.setattr(launcher, "browser_session", fake_browser_session)

    # 1) 正常退出路径
    page_ok = _FakePage()
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: make_pw(page_ok))

    with launcher.open_page(Console(quiet=True), headed=True, keep_open=True) as got:
        assert got is page_ok
        assert not page_ok.closed

    assert page_ok.closed
    assert received_args == [(True, True)]
    assert events == [
        "session_enter",
        "pw_enter",
        "cdp_connect:ws://127.0.0.1:9999/x",
        "stealth",
        "new_page",
        "page_close",
        "pw_exit",
        "session_exit",
    ]

    # 2) 业务异常 + page.close() 也抛错时：业务异常不被掩盖，清理仍按逆序完成
    events.clear()
    page_bad = _FakePage(fail_close=True)
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: make_pw(page_bad))

    with (
        pytest.raises(ValueError, match="business failure"),
        launcher.open_page(Console(quiet=True), headed=False, keep_open=False),
    ):
        raise ValueError("business failure")

    assert page_bad.closed
    assert events == [
        "session_enter",
        "pw_enter",
        "cdp_connect:ws://127.0.0.1:9999/x",
        "stealth",
        "new_page",
        "page_close",
        "pw_exit",
        "session_exit",
    ]


# ---------------------------------------------------------------- 共享 ADFS 模块


class _FakeLocator:
    """最小可用的伪 Playwright Locator，用于离线验证 ADFS 表单交互。"""

    def __init__(
        self,
        page: _FakeAdfsPage,
        selector: str,
        *,
        visible: bool = False,
        count_val: int = 1,
        text: str = "",
    ) -> None:
        self._page = page
        self._selector = selector
        self._visible = visible
        self._count = count_val
        self._text = text

    @property
    def first(self) -> _FakeLocator:
        return self

    def count(self) -> int:
        if self._page.fail_on.get(("count", self._selector)) is not None:
            raise self._page.fail_on[("count", self._selector)]
        return self._count

    def is_visible(self) -> bool:
        if self._page.fail_on.get(("is_visible", self._selector)) is not None:
            raise self._page.fail_on[("is_visible", self._selector)]
        return self._visible

    def inner_text(self) -> str:
        if self._page.fail_on.get(("inner_text", self._selector)) is not None:
            raise self._page.fail_on[("inner_text", self._selector)]
        return self._text

    def click(self, *, timeout: int | None = None) -> None:
        self._page.actions.append(("click", self._selector, timeout))
        exc = self._page.fail_on.get(("click", self._selector))
        if exc is not None:
            raise exc
        if self._selector == adfs.ADFS_NEXT_VISIBLE:
            self._page.password_visible = True

    def wait_for(self, *, state: str = "visible", timeout: int | None = None) -> None:
        self._page.actions.append(("wait_for", self._selector, state, timeout))
        exc = self._page.fail_on.get(("wait_for", self._selector))
        if exc is not None:
            raise exc
        if self._selector == adfs.ADFS_PASS:
            self._page.password_visible = True


class _FakeAdfsPage:
    """可编程的伪 ADFS 页面，记录每步操作并支持在任意节点注入异常。"""

    def __init__(
        self,
        *,
        password_visible: bool = False,
        next_count: int = 1,
        submit_count: int = 1,
        error_visible: bool = False,
        error_text: str = "",
        fail_on: dict[tuple[str, str], BaseException] | None = None,
    ) -> None:
        self.password_visible = password_visible
        self.next_count = next_count
        self.submit_count = submit_count
        self.error_visible = error_visible
        self.error_text = error_text
        self.fail_on: dict[tuple[str, str], BaseException] = dict(fail_on or {})
        self.actions: list[tuple[Any, ...]] = []

    def wait_for_selector(self, selector: str, *, timeout: int | None = None) -> None:
        self.actions.append(("wait_for_selector", selector, timeout))
        exc = self.fail_on.get(("wait_for_selector", selector))
        if exc is not None:
            raise exc

    def fill(self, selector: str, value: str) -> None:
        self.actions.append(("fill", selector, value))
        exc = self.fail_on.get(("fill", selector))
        if exc is not None:
            raise exc

    def press(self, selector: str, key: str) -> None:
        self.actions.append(("press", selector, key))
        exc = self.fail_on.get(("press", selector))
        if exc is not None:
            raise exc

    def wait_for_load_state(self, state: str, *, timeout: int | None = None) -> None:
        self.actions.append(("wait_for_load_state", state, timeout))
        exc = self.fail_on.get(("wait_for_load_state", state))
        if exc is not None:
            raise exc

    @contextlib.contextmanager
    def expect_navigation(self, *, wait_until: str = "load", timeout: int | None = None):
        self.actions.append(("expect_navigation_enter", wait_until, timeout))
        yield
        self.actions.append(("expect_navigation_exit", wait_until))
        exc = self.fail_on.get(("expect_navigation", wait_until))
        if exc is not None:
            raise exc

    def locator(self, selector: str) -> _FakeLocator:
        if selector == adfs.ADFS_PASS:
            return _FakeLocator(self, selector, visible=self.password_visible)
        if selector == adfs.ADFS_NEXT_VISIBLE:
            return _FakeLocator(self, selector, count_val=self.next_count)
        if selector == adfs.ADFS_SUBMIT_VISIBLE:
            return _FakeLocator(self, selector, count_val=self.submit_count)
        if selector == adfs.ADFS_ERROR:
            return _FakeLocator(self, selector, visible=self.error_visible, text=self.error_text)
        return _FakeLocator(self, selector)


def test_adfs_paginated_flow_with_navigation_blackboard_style() -> None:
    """分页式 ADFS + wait_for_navigation=True（Blackboard 调用方式）。"""
    page = _FakeAdfsPage(password_visible=False)
    adfs.submit_adfs_login(
        page,  # type: ignore[arg-type]
        "123456789",
        "s3cr3t",
        wait_for_user=True,
        wait_for_navigation=True,
    )
    assert page.actions == [
        ("wait_for_selector", adfs.ADFS_USER, 20000),
        ("fill", adfs.ADFS_USER, "123456789"),
        ("click", adfs.ADFS_NEXT_VISIBLE, 8000),
        ("wait_for", adfs.ADFS_PASS, "visible", 20000),
        ("fill", adfs.ADFS_PASS, "s3cr3t"),
        ("expect_navigation_enter", "domcontentloaded", 30000),
        ("click", adfs.ADFS_SUBMIT_VISIBLE, 8000),
        ("expect_navigation_exit", "domcontentloaded"),
    ]


def test_adfs_single_page_flow_without_user_wait_sis_style() -> None:
    """同页式 ADFS + wait_for_user=False + wait_for_navigation=False（SIS 调用方式）。"""
    page = _FakeAdfsPage(password_visible=True)
    adfs.submit_adfs_login(
        page,  # type: ignore[arg-type]
        "123456789",
        "s3cr3t",
        wait_for_user=False,
        password_timeout_ms=12000,
        wait_for_navigation=False,
    )
    assert page.actions == [
        ("fill", adfs.ADFS_USER, "123456789"),
        ("fill", adfs.ADFS_PASS, "s3cr3t"),
        ("click", adfs.ADFS_SUBMIT_VISIBLE, 8000),
    ]


def test_adfs_enter_fallbacks_when_buttons_missing_or_timeout() -> None:
    """无可见按钮或点击/导航超时时，退回到按 Enter 提交。"""
    # 1) 两个按钮都不可见（count == 0）
    page_no_btn = _FakeAdfsPage(password_visible=False, next_count=0, submit_count=0)
    adfs.submit_adfs_login(page_no_btn, "u", "p", wait_for_user=False)  # type: ignore[arg-type]
    assert page_no_btn.actions == [
        ("fill", adfs.ADFS_USER, "u"),
        ("press", adfs.ADFS_USER, "Enter"),
        ("wait_for", adfs.ADFS_PASS, "visible", 20000),
        ("fill", adfs.ADFS_PASS, "p"),
        ("press", adfs.ADFS_PASS, "Enter"),
    ]

    # 2) 下一步点击超时 + expect_navigation 超时
    page_timeout = _FakeAdfsPage(
        password_visible=False,
        fail_on={
            ("click", adfs.ADFS_NEXT_VISIBLE): _fake_pw_timeout(),
            ("expect_navigation", "domcontentloaded"): _fake_pw_timeout(),
        },
    )
    adfs.submit_adfs_login(
        page_timeout,  # type: ignore[arg-type]
        "u",
        "p",
        wait_for_user=False,
        wait_for_navigation=True,
    )
    assert ("press", adfs.ADFS_USER, "Enter") in page_timeout.actions
    assert ("press", adfs.ADFS_PASS, "Enter") in page_timeout.actions
    assert ("wait_for_load_state", "domcontentloaded", 20000) in page_timeout.actions


def test_adfs_propagates_target_closed_at_every_boundary() -> None:
    """浏览器断线（TargetClosedError）在任何步骤都不被吞掉或降级为按 Enter。"""
    # 1) 点击下一步时断线：不尝试 press Enter
    err_next = _fake_target_closed()
    page_next = _FakeAdfsPage(
        password_visible=False,
        fail_on={("click", adfs.ADFS_NEXT_VISIBLE): err_next},
    )
    with pytest.raises(Exception) as got_next:
        adfs.submit_adfs_login(page_next, "u", "p", wait_for_user=False)  # type: ignore[arg-type]
    assert got_next.value is err_next
    assert ("press", adfs.ADFS_USER, "Enter") not in page_next.actions

    # 2) expect_navigation 期间断线：不回退到 press Enter
    err_nav = _fake_target_closed()
    page_nav = _FakeAdfsPage(
        password_visible=True,
        fail_on={("expect_navigation", "domcontentloaded"): err_nav},
    )
    with pytest.raises(Exception) as got_nav:
        adfs.submit_adfs_login(
            page_nav,  # type: ignore[arg-type]
            "u",
            "p",
            wait_for_user=False,
            wait_for_navigation=True,
        )
    assert got_nav.value is err_nav
    assert ("press", adfs.ADFS_PASS, "Enter") not in page_nav.actions

    # 3) read_adfs_error 遇到断线必须向上传播
    err_read = _fake_target_closed()
    page_read = _FakeAdfsPage(
        error_visible=True,
        fail_on={("inner_text", adfs.ADFS_ERROR): err_read},
    )
    with pytest.raises(Exception) as got_read:
        adfs.read_adfs_error(page_read)  # type: ignore[arg-type]
    assert got_read.value is err_read


def test_read_adfs_error_normalizes_text_and_ignores_hidden_or_ordinary_errors() -> None:
    """可见错误文本规范化空白；隐藏或普通读取异常返回空串。"""
    visible_page = _FakeAdfsPage(
        error_visible=True,
        error_text="  Incorrect user ID\n   or password.  ",
    )
    assert adfs.read_adfs_error(visible_page) == "Incorrect user ID or password."  # type: ignore[arg-type]

    hidden_page = _FakeAdfsPage(error_visible=False, error_text="hidden stale error")
    assert adfs.read_adfs_error(hidden_page) == ""  # type: ignore[arg-type]

    ordinary_err_page = _FakeAdfsPage(
        error_visible=True,
        fail_on={("inner_text", adfs.ADFS_ERROR): RuntimeError("detached node")},
    )
    assert adfs.read_adfs_error(ordinary_err_page) == ""  # type: ignore[arg-type]
