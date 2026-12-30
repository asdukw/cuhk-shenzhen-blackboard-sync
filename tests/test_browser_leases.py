"""浏览器会话的租约、控制锁、并发访问与独立标签页。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from bb_sync.core.errors import (
    EnvironmentError_,
    ExitCode,
)
from browser_helpers import launcher_paths as _launcher_paths


def test_lease_uses_separate_lock_and_metadata_files(monkeypatch, tmp_path: Path) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    session = launcher.Session(browser, 1234, "ws://127.0.0.1:1234/x", headed=True)
    lease = launcher._register_lease(session)
    try:
        assert lease.lock_path.exists() and lease.meta_path.exists()
        assert lease.lock_path != lease.meta_path
        # Windows 强制锁会拒绝读取被锁字节，这里只查大小（1 字节占位，不含 JSON），
        # 确认锁与元数据确实分离。
        assert lease.lock_path.stat().st_size == 1
        # 锁文件被持有时，独立元数据仍可被读取（Windows 强制锁下也要成立）。
        payload = json.loads(lease.meta_path.read_text(encoding="utf-8"))
        assert payload["session_id"] == lease.session_id
        assert (payload["browser"], payload["port"], payload["headed"]) == (
            "chrome",
            1234,
            True,
        )
        assert payload["pid"] > 0 and payload["started_at"]
        assert launcher._FileLock(lease.lock_path).try_acquire() is False
    finally:
        lease.release()
    assert not lease.lock_path.exists() and not lease.meta_path.exists()
    standalone = launcher._FileLock(tmp_path / "standalone.lock")
    assert standalone.try_acquire() is True
    standalone.release()
    assert standalone.path.read_bytes() == b"\0"


def test_scan_active_leases_cleans_stale_and_keeps_corrupt_locked(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    from bb_sync.core.output import Console

    launcher = _launcher_paths(monkeypatch, tmp_path)
    lease_dir = launcher._lease_dir()
    lease_dir.mkdir(parents=True, exist_ok=True)
    console = Console(quiet=True)

    # 1) 未持锁的旧租约（含损坏 JSON）判定为陈旧并清理。
    stale_lock, stale_meta = launcher._lease_paths("stale001")
    stale_lock.write_bytes(b"\0")
    stale_meta.write_text("{not json", encoding="utf-8")
    orphan_meta = lease_dir / "orphan.json"
    orphan_meta.write_text("{}", encoding="utf-8")
    assert launcher._scan_active_leases(console) == []
    assert not stale_lock.exists() and not stale_meta.exists() and not orphan_meta.exists()

    # 2) 被持锁但元数据损坏：保守视为活跃，不删文件。
    locked_lock, locked_meta = launcher._lease_paths("active001")
    held = launcher._FileLock(locked_lock)
    assert held.try_acquire()
    try:
        locked_meta.write_text("{broken", encoding="utf-8")
        active = launcher._scan_active_leases(console)
        assert len(active) == 1
        assert active[0].session_id == "active001"
        assert active[0].record is None
        assert locked_lock.exists() and locked_meta.exists()
        assert "保守视为仍在运行" in capsys.readouterr().err
    finally:
        held.release()
        locked_lock.unlink(missing_ok=True)
        locked_meta.unlink(missing_ok=True)


def test_register_lease_locks_before_writing_metadata(monkeypatch, tmp_path: Path) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    session = launcher.Session(browser, 1234, "ws://x/", headed=False)
    original = launcher._write_lease_json
    observed: list[bool] = []

    def spy(path, record):
        probe = launcher._FileLock(path.with_suffix(".lock"))
        acquired = probe.try_acquire()
        observed.append(acquired)
        if acquired:
            probe.release()
        original(path, record)

    monkeypatch.setattr(launcher, "_write_lease_json", spy)
    lease = launcher._register_lease(session)
    try:
        assert observed == [False]
    finally:
        lease.release()


def test_control_lock_times_out_with_environment_error(monkeypatch, tmp_path: Path) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    path = launcher._lease_dir() / launcher.CONTROL_LOCK_NAME
    blocker = launcher._FileLock(path)
    assert blocker.try_acquire()
    try:
        with (
            pytest.raises(EnvironmentError_) as excinfo,
            launcher._control_lock(launcher._SILENT, timeout=0.01),
        ):
            pass
    finally:
        blocker.release()
    assert int(excinfo.value.exit_code) == int(ExitCode.ENVIRONMENT_ERROR)
    assert "稍后重试" in (excinfo.value.hint or "")
    with launcher._control_lock(launcher._SILENT, timeout=0.05):
        pass


def test_control_lock_serializes_threads(monkeypatch, tmp_path: Path) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def holder() -> None:
        try:
            with launcher._control_lock(launcher._SILENT, timeout=1):
                entered.set()
                release.wait(2)
        except BaseException as exc:  # pragma: no cover - 持有者不应失败
            errors.append(exc)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert entered.wait(1)
    try:
        with (
            pytest.raises(EnvironmentError_),
            launcher._control_lock(launcher._SILENT, timeout=0.02),
        ):
            pass
    finally:
        release.set()
        thread.join(2)
    assert errors == [] and not thread.is_alive()
    with launcher._control_lock(launcher._SILENT, timeout=0.05):
        pass


def test_browser_session_registers_own_lease_and_cleans_up(monkeypatch, tmp_path: Path) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    session = launcher.Session(browser, 1234, "ws://x/", headed=False)
    closed: list[int] = []
    monkeypatch.setattr(launcher, "ensure_browser", lambda *args, **kwargs: session)
    monkeypatch.setattr(launcher, "stop_browser", lambda console=None: closed.append(1) or True)
    lease_files: list[Path] = []
    with launcher.browser_session(launcher._SILENT) as got:
        assert got is session
        lease_dir = launcher._lease_dir()
        lease_files = [p for p in lease_dir.iterdir() if p.name != launcher.CONTROL_LOCK_NAME]
        assert len(lease_files) == 2
        assert {p.suffix for p in lease_files} == {".lock", ".json"}
    assert closed == [1]
    assert all(not p.exists() for p in lease_files)


def test_browser_session_preserves_browser_when_other_lease_active(
    monkeypatch, tmp_path: Path
) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    live = launcher.Session(browser, 1234, "ws://x/", headed=False)
    own = launcher.Session(browser, 1234, "ws://x/", headed=False)
    other = launcher._register_lease(live)
    try:
        stopped: list[int] = []
        monkeypatch.setattr(launcher, "ensure_browser", lambda *args, **kwargs: own)
        monkeypatch.setattr(
            launcher, "stop_browser", lambda console=None: stopped.append(1) or True
        )
        with launcher.browser_session(launcher._SILENT) as got:
            assert got is own
            total = [
                p for p in launcher._lease_dir().iterdir() if p.name != launcher.CONTROL_LOCK_NAME
            ]
            assert len(total) == 4
        assert stopped == []
        assert other.lock_path.exists() and other.meta_path.exists()
        remaining = [
            p for p in launcher._lease_dir().iterdir() if p.name != launcher.CONTROL_LOCK_NAME
        ]
        assert {p.name for p in remaining} == {other.lock_path.name, other.meta_path.name}
    finally:
        other.release()


def test_browser_session_keep_open_releases_lease_and_allows_mode_switch(
    monkeypatch, tmp_path: Path
) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    live = launcher.Session(browser, 1234, "ws://x/", headed=False)
    fresh = launcher.Session(browser, 4321, "ws://x/", headed=True)
    stopped: list[int] = []
    launched: list[int] = []
    monkeypatch.setattr(launcher, "detect_browser", lambda explicit=None: browser)
    monkeypatch.setattr(launcher, "current_session", lambda: live)
    monkeypatch.setattr(launcher, "_launch", lambda *args, **kwargs: launched.append(1) or fresh)
    monkeypatch.setattr(launcher, "stop_browser", lambda console=None: stopped.append(1) or True)

    with launcher.browser_session(launcher._SILENT, headed=False, keep_open=True) as got:
        assert got is live
    assert stopped == [] and launched == []
    remaining = [p for p in launcher._lease_dir().iterdir() if p.name != launcher.CONTROL_LOCK_NAME]
    assert remaining == []  # --keep-open 只留实例，不留活跃租约

    assert launcher.ensure_browser(launcher._SILENT, headed=True) is fresh
    assert stopped == [1] and launched == [1]


def test_ensure_browser_refuses_mode_switch_with_active_lease(monkeypatch, tmp_path: Path) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    live = launcher.Session(browser, 1234, "ws://x/", headed=False)
    fresh = launcher.Session(browser, 4321, "ws://x/", headed=True)
    stopped: list[int] = []
    monkeypatch.setattr(launcher, "detect_browser", lambda explicit=None: browser)
    monkeypatch.setattr(launcher, "current_session", lambda: live)
    monkeypatch.setattr(launcher, "_launch", lambda *args, **kwargs: fresh)
    monkeypatch.setattr(launcher, "stop_browser", lambda console=None: stopped.append(1) or True)
    other = launcher._register_lease(live)
    try:
        # 同模式复用不受活跃租约阻塞。
        assert launcher.ensure_browser(launcher._SILENT, headed=False) is live
        assert stopped == []
        with pytest.raises(EnvironmentError_) as excinfo:
            launcher.ensure_browser(launcher._SILENT, headed=True)
        assert int(excinfo.value.exit_code) == int(ExitCode.ENVIRONMENT_ERROR)
        assert "已有其他 bb-sync 会话" in excinfo.value.message
        assert stopped == []
    finally:
        other.release()
    # 其他会话退出后不再有活跃租约，切换模式恢复允许。
    with launcher._control_lock(launcher._SILENT):
        assert launcher._scan_active_leases(launcher._SILENT) == []
    assert launcher.ensure_browser(launcher._SILENT, headed=True) is fresh
    assert stopped == [1]


def test_browser_session_same_mode_with_active_other_does_not_stop(
    monkeypatch, tmp_path: Path
) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    live = launcher.Session(browser, 1234, "ws://x/", headed=False)
    other = launcher._register_lease(live)
    try:
        stopped: list[int] = []
        monkeypatch.setattr(launcher, "detect_browser", lambda explicit=None: browser)
        monkeypatch.setattr(launcher, "current_session", lambda: live)
        monkeypatch.setattr(launcher, "_launch", lambda *args, **kwargs: pytest.fail("不应重启"))
        monkeypatch.setattr(
            launcher, "stop_browser", lambda console=None: stopped.append(1) or True
        )
        with launcher.browser_session(launcher._SILENT, headed=False) as got:
            assert got is live
        assert stopped == []
        assert other.lock_path.exists() and other.meta_path.exists()
    finally:
        other.release()


def test_stop_browser_explicit_closes_even_with_active_lease(monkeypatch, tmp_path: Path) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    session = launcher.Session(browser, 1234, "ws://127.0.0.1:1234/x", headed=False)
    other = launcher._register_lease(session)
    try:
        monkeypatch.setattr(launcher, "current_session", lambda: session)
        monkeypatch.setattr(launcher.time, "sleep", lambda _seconds: None)
        monkeypatch.setattr(launcher, "_probe", lambda port, timeout=2.0: None)
        sent: list[str] = []

        class _FakeCdp:
            def send(self, method: str) -> None:
                sent.append(method)

        class _FakeBrowser:
            def new_browser_cdp_session(self) -> _FakeCdp:
                return _FakeCdp()

        class _FakeChromium:
            def connect_over_cdp(self, url: str, timeout: int) -> _FakeBrowser:
                return _FakeBrowser()

        class _FakePlaywright:
            chromium = _FakeChromium()

            def __enter__(self) -> _FakePlaywright:
                return self

            def __exit__(self, *exc: object) -> bool:
                return False

        monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: _FakePlaywright())
        assert launcher.stop_browser(launcher._SILENT) is True
        assert sent == ["Browser.close"]
        assert other.lock_path.exists() and other.meta_path.exists()
    finally:
        other.release()


def test_connect_context_manager_owns_page_and_cleans_before_playwright_exit(
    monkeypatch, tmp_path: Path
) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    events: list[str] = []

    class _FakePage:
        def __init__(self, label: str) -> None:
            self.label = label
            self.closed = False
            self.close_error: Exception | None = None

        def close(self) -> None:
            events.append(f"close:{self.label}")
            self.closed = True
            if self.close_error is not None:
                raise self.close_error

    class _FakeContext:
        def __init__(self) -> None:
            self.pages = [_FakePage("initial")]
            self.scripts: list[str] = []

        def add_init_script(self, script: str) -> None:
            self.scripts.append(script)

        def new_page(self):
            page = _FakePage(f"new{len(self.pages)}")
            self.pages.append(page)
            events.append(f"new:{page.label}")
            return page

    class _FakeBrowser:
        def __init__(self, ctx: _FakeContext) -> None:
            self.contexts = [ctx]
            self.closed = False

        def close(self) -> None:
            self.closed = True

    ctx = _FakeContext()
    browser = _FakeBrowser(ctx)
    connected: list[str] = []

    class _FakeChromium:
        def connect_over_cdp(self, url: str, timeout: int) -> _FakeBrowser:
            connected.append(url)
            return browser

    class _FakePlaywright:
        chromium = _FakeChromium()

    class _PlaywrightContext:
        def __enter__(self) -> _FakePlaywright:
            events.append("pw_enter")
            return _FakePlaywright()

        def __exit__(self, *exc: object) -> bool:
            events.append("pw_exit")
            return False

    browser_obj = launcher.Browser("chrome", tmp_path / "c.exe")
    session = launcher.Session(browser_obj, 1, "ws://x/", False)

    with _PlaywrightContext() as p, launcher.connect(p, session) as (got_browser, got_ctx, page):
        assert got_browser is browser and got_ctx is ctx
        assert page is ctx.pages[1] and page is not ctx.pages[0]
        assert not page.closed
    assert page.closed and not ctx.pages[0].closed and not browser.closed
    assert events == ["pw_enter", "new:new1", "close:new1", "pw_exit"]
    assert ctx.scripts == [launcher._STEALTH_JS]

    # 两个会话各自新建标签页，退出先关闭的一方不影响另一方。
    with launcher.connect(p, session) as (_, _, page_a):
        with launcher.connect(p, session) as (_, _, page_b):
            assert page_a is not page_b
            assert not page_a.closed and not page_b.closed
        assert page_b.closed and not page_a.closed
    assert page_a.closed and not ctx.pages[0].closed

    # 清理失败不能掩盖业务异常，且仍在 Playwright 上下文内执行。
    events.clear()
    with (
        pytest.raises(ValueError, match="boom"),
        _PlaywrightContext() as p2,
        launcher.connect(p2, session) as (_, _, bad_page),
    ):
        bad_page.close_error = RuntimeError("close failed")
        raise ValueError("boom")
    assert events == ["pw_enter", "new:new4", "close:new4", "pw_exit"]
