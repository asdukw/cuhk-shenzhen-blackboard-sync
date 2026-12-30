"""浏览器探测、启动参数、实例复用与 CDP 关闭。"""

from __future__ import annotations

from pathlib import Path

import pytest

from browser_helpers import launcher_paths as _launcher_paths


def _counting_clock():
    """每次调用前进 1 秒的假时钟，让等待循环迅速跑完。"""
    ticks = iter(range(1000))
    return lambda: next(ticks)


def test_browser_candidates_put_chrome_first(monkeypatch) -> None:
    """候选顺序里 Chrome 排在 Edge 前面（两个都装时用 Chrome）。"""
    from bb_sync.browser import launcher

    names = [name for name, _ in launcher._browser_candidates()]
    assert names.count("chrome") > 0 and names.count("edge") > 0
    assert names == sorted(names, key=lambda name: 0 if name == "chrome" else 1)


def test_detect_browser_picks_first_existing(monkeypatch, tmp_path: Path) -> None:
    """探测按候选顺序取第一个真实存在的可执行文件。"""
    from bb_sync.browser import launcher

    chrome = tmp_path / "chrome.exe"
    edge = tmp_path / "msedge.exe"
    edge.write_text("", encoding="utf-8")  # Chrome 缺席、Edge 在位
    monkeypatch.delenv("CHROME_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(
        launcher, "_browser_candidates", lambda: (("chrome", str(chrome)), ("edge", str(edge)))
    )

    picked = launcher.detect_browser()
    assert picked is not None
    assert (picked.name, picked.path) == ("edge", edge)


def test_detect_browser_respects_env_override(monkeypatch, tmp_path: Path) -> None:
    """显式指定的浏览器优先，且按其文件名决定用哪个 profile 目录。"""
    from bb_sync.browser import launcher

    custom = tmp_path / "msedge.exe"
    custom.write_text("", encoding="utf-8")
    monkeypatch.setenv("CHROME_EXECUTABLE_PATH", str(custom))

    picked = launcher.detect_browser()
    assert picked is not None
    assert (picked.name, picked.path) == ("edge", custom)
    assert picked.profile_dir.name == "edge"


def test_detect_browser_rejects_missing_override(monkeypatch, tmp_path: Path) -> None:
    """路径写错时报错，而不是静默换成别的浏览器。"""
    from bb_sync.browser import launcher
    from bb_sync.core.errors import EnvironmentError_

    monkeypatch.setenv("CHROME_EXECUTABLE_PATH", str(tmp_path / "missing.exe"))
    with pytest.raises(EnvironmentError_):
        launcher.detect_browser()


def test_detect_browser_returns_none_without_candidates(monkeypatch) -> None:
    from bb_sync.browser import launcher

    monkeypatch.delenv("CHROME_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(launcher, "_browser_candidates", lambda: ())
    assert launcher.detect_browser() is None


def test_launch_args_headless_and_headed(monkeypatch, tmp_path: Path) -> None:
    """无窗口模式带 --headless=new；有窗口模式不带；profile 按浏览器分目录。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("edge", tmp_path / "msedge.exe")

    headless = launcher._launch_args(browser, headed=False)
    headed = launcher._launch_args(browser, headed=True)

    assert headless[0] == str(tmp_path / "msedge.exe")
    assert "--headless=new" in headless
    assert "--headless=new" not in headed
    # 端口交给浏览器自己挑，避免固定端口被占用
    assert "--remote-debugging-port=0" in headless
    assert f"--user-data-dir={tmp_path / 'profile' / 'edge'}" in headless


def test_read_port_file(tmp_path: Path) -> None:
    """DevToolsActivePort：首行端口、次行 WebSocket 路径。"""
    from bb_sync.browser import launcher

    (tmp_path / launcher.PORT_FILE_NAME).write_text(
        "51234\n/devtools/browser/abc\n", encoding="utf-8"
    )
    assert launcher._read_port_file(tmp_path) == (51234, "/devtools/browser/abc")

    (tmp_path / launcher.PORT_FILE_NAME).write_text("", encoding="utf-8")
    assert launcher._read_port_file(tmp_path) is None
    assert launcher._read_port_file(tmp_path / "not-a-dir") is None


def test_current_session_ignores_stale_port_file(monkeypatch, tmp_path: Path) -> None:
    """端口文件还在、但实例已经没了：不能误判成「运行中」。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    profile = tmp_path / "profile" / "chrome"
    profile.mkdir(parents=True)
    (profile / launcher.PORT_FILE_NAME).write_text(
        "51234\n/devtools/browser/abc\n", encoding="utf-8"
    )
    monkeypatch.setattr(launcher, "detect_browser", lambda explicit=None: browser)
    monkeypatch.setattr(launcher, "_probe", lambda port, timeout=2.0: None)

    assert launcher.current_session() is None


def test_current_session_reads_mode_from_state(monkeypatch, tmp_path: Path) -> None:
    """端口文件给出端口，显示模式只能从状态文件读。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    profile = tmp_path / "profile" / "chrome"
    profile.mkdir(parents=True)
    (profile / launcher.PORT_FILE_NAME).write_text(
        "51234\n/devtools/browser/abc\n", encoding="utf-8"
    )
    monkeypatch.setattr(launcher, "detect_browser", lambda explicit=None: browser)
    monkeypatch.setattr(launcher, "_probe", lambda port, timeout=2.0: {"Browser": "Chrome/155"})

    launcher._write_state(launcher.Session(browser, 51234, "ws://x/", headed=True))
    session = launcher.current_session()
    assert session is not None
    assert session.headed is True
    assert session.mode_label == "有窗口模式"


def test_launch_waits_for_devtools_port(monkeypatch, tmp_path: Path) -> None:
    """_launch 以浏览器自己写的端口文件为准，确认可用后记录运行状态。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    launched: list[list[str]] = []

    class FakeProc:
        pass

    monkeypatch.setattr(
        launcher.subprocess, "Popen", lambda args, **kwargs: launched.append(args) or FakeProc()
    )
    monkeypatch.setattr(launcher, "_read_port_file", lambda profile: (4321, "/devtools/browser/x"))
    monkeypatch.setattr(launcher, "_probe", lambda port, timeout=2.0: {"Browser": "Chrome/155"})

    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    session = launcher._launch(launcher._SILENT, browser, headed=False)

    assert session.port == 4321
    assert session.ws_url == "ws://127.0.0.1:4321/devtools/browser/x"
    assert launched and "--headless=new" in launched[0]
    assert launcher._read_state()["port"] == 4321


def test_launch_times_out_with_actionable_hint(monkeypatch, tmp_path: Path) -> None:
    """起不来时给可操作的错误（退出码 7），并指向日志文件。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    from bb_sync.core.errors import EnvironmentError_, ExitCode

    monkeypatch.setattr(launcher.subprocess, "Popen", lambda args, **kwargs: object())
    monkeypatch.setattr(launcher, "_read_port_file", lambda profile: None)
    monkeypatch.setattr(launcher.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(launcher.time, "monotonic", _counting_clock())

    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    with pytest.raises(EnvironmentError_) as excinfo:
        launcher._launch(launcher._SILENT, browser, headed=False, wait=1)
    assert excinfo.value.exit_code == ExitCode.ENVIRONMENT_ERROR
    assert "browser.log" in excinfo.value.hint


def test_browser_poll_interval_is_short() -> None:
    from bb_sync.browser import launcher

    assert 0.05 <= launcher._BROWSER_POLL_INTERVAL <= 0.1


def test_launch_polls_at_short_interval(monkeypatch, tmp_path: Path) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    sleeps: list[float] = []
    reads = {"count": 0}

    def read_port(profile):
        reads["count"] += 1
        if reads["count"] == 1:
            return None
        return (4321, "/devtools/browser/x")

    monkeypatch.setattr(launcher.subprocess, "Popen", lambda args, **kwargs: object())
    monkeypatch.setattr(launcher, "_read_port_file", read_port)
    monkeypatch.setattr(launcher, "_probe", lambda port, timeout=2.0: {"Browser": "Chrome/155"})
    monkeypatch.setattr(launcher.time, "sleep", sleeps.append)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    session = launcher._launch(launcher._SILENT, browser, headed=False, wait=5)

    assert session.port == 4321
    assert sleeps == [launcher._BROWSER_POLL_INTERVAL]


def test_ensure_browser_reuses_running_instance(monkeypatch, tmp_path: Path) -> None:
    """参数一致时复用已在跑的实例，不再启动新进程。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    live = launcher.Session(browser, 1234, "ws://127.0.0.1:1234/x", headed=False)
    monkeypatch.setattr(launcher, "detect_browser", lambda explicit=None: browser)
    monkeypatch.setattr(launcher, "current_session", lambda: live)
    monkeypatch.setattr(launcher, "_launch", lambda *a, **k: pytest.fail("不该重新启动浏览器"))

    assert launcher.ensure_browser(launcher._SILENT, headed=False) is live


def test_ensure_browser_restarts_when_mode_changes(monkeypatch, tmp_path: Path) -> None:
    """无窗口 → 有窗口必须先关掉旧实例：同一个 profile 开不了第二个。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    live = launcher.Session(browser, 1234, "ws://127.0.0.1:1234/x", headed=False)
    fresh = launcher.Session(browser, 4321, "ws://127.0.0.1:4321/x", headed=True)
    stopped: list[int] = []
    monkeypatch.setattr(launcher, "detect_browser", lambda explicit=None: browser)
    monkeypatch.setattr(launcher, "current_session", lambda: live)
    monkeypatch.setattr(launcher, "stop_browser", lambda console=None: stopped.append(1) or True)
    monkeypatch.setattr(launcher, "_launch", lambda *a, **k: fresh)

    assert launcher.ensure_browser(launcher._SILENT, headed=True) is fresh
    assert stopped == [1]


def test_ensure_browser_without_browser_raises(monkeypatch, tmp_path: Path) -> None:
    launcher = _launcher_paths(monkeypatch, tmp_path)
    from bb_sync.core.errors import EnvironmentError_

    monkeypatch.setattr(launcher, "detect_browser", lambda explicit=None: None)
    with pytest.raises(EnvironmentError_):
        launcher.ensure_browser(launcher._SILENT)


def test_browser_session_closes_by_default(monkeypatch, tmp_path: Path) -> None:
    """默认跑完就关：命令结束不留后台浏览器。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    session = launcher.Session(
        launcher.Browser("chrome", tmp_path / "chrome.exe"), 1, "ws://x/", headed=False
    )
    closed: list[int] = []
    monkeypatch.setattr(launcher, "ensure_browser", lambda *a, **k: session)
    monkeypatch.setattr(launcher, "stop_browser", lambda console=None: closed.append(1) or True)

    with launcher.browser_session(launcher._SILENT) as got:
        assert got is session
    assert closed == [1]


def test_browser_session_closes_even_when_command_fails(monkeypatch, tmp_path: Path) -> None:
    """命令中途报错也要收尾，不能把浏览器留在后台。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    session = launcher.Session(
        launcher.Browser("chrome", tmp_path / "chrome.exe"), 1, "ws://x/", headed=False
    )
    closed: list[int] = []
    monkeypatch.setattr(launcher, "ensure_browser", lambda *a, **k: session)
    monkeypatch.setattr(launcher, "stop_browser", lambda console=None: closed.append(1) or True)

    with (
        pytest.raises(RuntimeError),
        launcher.browser_session(launcher._SILENT),
    ):
        raise RuntimeError("boom")
    assert closed == [1]


def test_browser_session_keep_open_skips_close(monkeypatch, tmp_path: Path) -> None:
    """``keep_open`` 时保留实例，交给 ``bb-sync browser stop`` 收场。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    session = launcher.Session(
        launcher.Browser("chrome", tmp_path / "chrome.exe"), 1, "ws://x/", headed=False
    )
    monkeypatch.setattr(launcher, "ensure_browser", lambda *a, **k: session)
    monkeypatch.setattr(launcher, "stop_browser", lambda console=None: pytest.fail("不该关闭"))

    with launcher.browser_session(launcher._SILENT, keep_open=True) as got:
        assert got is session


def test_stop_browser_returns_false_when_idle(monkeypatch, tmp_path: Path) -> None:
    """没有实例在跑时是正常的空操作，不报错。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher, "current_session", lambda: None)

    assert launcher.stop_browser(launcher._SILENT) is False


def test_stop_browser_closes_over_cdp(monkeypatch, tmp_path: Path) -> None:
    """关闭走 CDP 的 Browser.close（让浏览器自己落盘），而不是按 PID 杀进程。"""
    launcher = _launcher_paths(monkeypatch, tmp_path)
    browser = launcher.Browser("chrome", tmp_path / "chrome.exe")
    session = launcher.Session(browser, 1234, "ws://127.0.0.1:1234/x", headed=False)
    monkeypatch.setattr(launcher, "current_session", lambda: session)
    sleeps: list[float] = []
    monkeypatch.setattr(launcher.time, "sleep", sleeps.append)
    probes = iter([{"Browser": "Chrome/155"}, None])
    monkeypatch.setattr(launcher, "_probe", lambda port, timeout=2.0: next(probes))

    sent: list[str] = []

    class FakeCdp:
        def send(self, method: str) -> None:
            sent.append(method)

    class FakeBrowser:
        def new_browser_cdp_session(self) -> FakeCdp:
            return FakeCdp()

    class FakeChromium:
        def connect_over_cdp(self, url: str, timeout: int) -> FakeBrowser:
            assert url == session.ws_url
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        def __enter__(self) -> FakePlaywright:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: FakePlaywright())

    assert launcher.stop_browser(launcher._SILENT) is True
    assert sent == ["Browser.close"]
    assert sleeps == [launcher._BROWSER_POLL_INTERVAL]
