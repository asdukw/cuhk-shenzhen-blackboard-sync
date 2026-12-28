"""本机浏览器后端探测、启动、CDP 接入与多进程租约锁的单元测试。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from bb_sync.core.errors import EnvironmentError_, ExitCode

# ---------------------------------------------------------------- 浏览器后端


def _launcher_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """把 launcher 的运行期文件指到临时目录，避免碰真实 profile / 状态文件。"""
    from bb_sync.browser import launcher

    monkeypatch.setattr(launcher, "PROFILE_ROOT", tmp_path / "profile")
    monkeypatch.setattr(launcher, "STATE_FILE", tmp_path / "session.json")
    monkeypatch.setattr(launcher, "BROWSER_LOG", tmp_path / "browser.log")
    return launcher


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


def test_legacy_steel_hint(monkeypatch, tmp_path: Path) -> None:
    """旧版 Steel 目录还在时提示清理；不在时不出声。"""
    from bb_sync import paths
    from bb_sync.core import doctor

    monkeypatch.setattr(paths, "BB_SYNC_HOME", tmp_path)
    assert doctor.legacy_steel_hint() == ""

    (tmp_path / ".steel").mkdir()
    assert ".steel" in doctor.legacy_steel_hint()


def test_doctor_checks_do_not_require_node() -> None:
    """Node / npm 只为旧的 Steel 后端存在，不该再出现在体检项里。"""
    from bb_sync.core import doctor

    names = [fn.__name__ for fn in doctor.CHECKS]
    assert "check_browser" in names
    assert "check_browser_backend" in names
    assert "check_node" not in names
    assert "check_npm" not in names


def test_doctor_check_browser_reports_detected(monkeypatch, tmp_path: Path) -> None:
    from bb_sync.browser import launcher
    from bb_sync.core import doctor

    monkeypatch.delenv("CHROME_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(
        launcher,
        "detect_browser",
        lambda explicit=None: launcher.Browser("chrome", tmp_path / "chrome.exe"),
    )
    result = doctor.check_browser()
    assert result.ok is True
    assert "Chrome" in result.detail


def test_doctor_check_browser_reports_missing(monkeypatch) -> None:
    from bb_sync.browser import launcher
    from bb_sync.core import doctor

    monkeypatch.delenv("CHROME_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(launcher, "detect_browser", lambda explicit=None: None)
    result = doctor.check_browser()
    assert result.ok is False
    assert result.required is True


def test_doctor_network_checks_blackboard_site() -> None:
    """网络体检盯的是 Blackboard 站点，而不是已经不再依赖的 github。"""
    import inspect

    from bb_sync.blackboard.models import BASE
    from bb_sync.core import doctor

    source = inspect.getsource(doctor.check_network)
    assert "BASE" in source
    assert "github" not in source
    assert BASE == "https://bb.cuhk.edu.cn"


def test_doctor_network_hint_does_not_require_vpn() -> None:
    """网络体检失败时的提示不得再让用户去连学校 VPN（Blackboard 校外可直接访问）。

    ``retries=0`` 直接走到失败分支，不联网也不用等重试间隔。
    """
    from bb_sync.core import doctor

    result = doctor.check_network(retries=0)
    assert result.ok is False
    assert "不需要学校 VPN" in result.hint
    assert "--skip-network" in result.hint


# ---------------------------------------------------------------- 租约与并发协调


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
