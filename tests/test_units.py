"""纯逻辑单元测试：配置分层、行级编辑、抓取辅助函数、下载推断、异常映射。

这些模块全部可离线导入（不碰网络/浏览器/钥匙串），因此测试直接调用函数即可，
不必经过 CLI 层。
"""

from __future__ import annotations

import contextlib
import json
import threading
from pathlib import Path

import pytest

from bb_sync.core import config_store
from bb_sync.core.config import (
    DEFAULT_CONFIG_TEXT,
    Settings,
    config_target,
    ensure_config_file,
    load_settings,
    read_raw,
)
from bb_sync.core.errors import (
    AuthError,
    BbSyncError,
    ConfigError,
    EnvironmentError_,
    ExitCode,
    NetworkError,
    NotFoundError,
    UsageError,
    exit_code_for,
)

# ---------------------------------------------------------------- config_store：行级编辑


BASE_YAML = """\
# 顶层注释
root: ~/courses        # 行尾注释
include: all

# 课程映射
course_dirs:
  CSC5010: CSC5010_AI
  DDA5002: DDA5002_DS

max_depth: 3
"""


def _lines(text: str) -> list[str]:
    return text.splitlines()


def test_set_top_level_replaces_value_keeps_comments() -> None:
    lines = _lines(BASE_YAML)
    config_store.set_top_level(lines, "root", "D:/courses")
    out = "\n".join(lines)
    assert "root: D:/courses" in out
    assert "# 顶层注释" in out  # 独立注释行保留


def test_set_top_level_appends_when_missing() -> None:
    lines = _lines("include: all\n")
    config_store.set_top_level(lines, "max_depth", "5")
    assert "max_depth: 5" in "\n".join(lines)


def test_set_nested_updates_existing_child() -> None:
    lines = _lines(BASE_YAML)
    config_store.set_nested(lines, "course_dirs", "CSC5010", "Renamed")
    out = "\n".join(lines)
    assert "  CSC5010: Renamed" in out
    assert "DDA5002: DDA5002_DS" in out  # 兄弟键不受影响


def test_set_nested_adds_new_child_under_existing_block() -> None:
    lines = _lines(BASE_YAML)
    config_store.set_nested(lines, "course_dirs", "NEW1000", "NEW_1000")
    out = "\n".join(lines)
    assert "NEW1000: NEW_1000" in out
    # 新子键必须落在 course_dirs 块内，而不是 max_depth 之后
    block = out.split("course_dirs:")[1].split("max_depth:")[0]
    assert "NEW1000" in block


def test_set_nested_expands_flow_mapping() -> None:
    """``course_dirs: {}`` 应被展开为块式并插入子键。"""
    lines = _lines("course_dirs: {}\nroot: ~/courses\n")
    config_store.set_nested(lines, "course_dirs", "CSC5010", "X")
    out = "\n".join(lines)
    assert "course_dirs:" in out
    assert "CSC5010: X" in out


def test_set_nested_creates_block_when_parent_missing() -> None:
    lines = _lines("root: ~/courses\n")
    config_store.set_nested(lines, "course_dirs", "CSC5010", "X")
    out = "\n".join(lines)
    assert "course_dirs:" in out
    assert "  CSC5010: X" in out


def test_set_nested_rejects_scalar_parent() -> None:
    lines = _lines("root: ~/courses\n")
    with pytest.raises(ConfigError, match="不是映射"):
        config_store.set_nested(lines, "root", "child", "v")


def test_unset_top_level_scalar_removes_line() -> None:
    lines = _lines(BASE_YAML)
    config_store.unset_top_level(lines, "max_depth")
    assert "max_depth" not in "\n".join(lines)


def test_unset_top_level_mapping_resets_to_flow_empty() -> None:
    lines = _lines(BASE_YAML)
    config_store.unset_top_level(lines, "course_dirs")
    out = "\n".join(lines)
    assert "course_dirs: {}" in out
    assert "CSC5010" not in out


def test_unset_top_level_missing_raises_not_found() -> None:
    with pytest.raises(NotFoundError):
        config_store.unset_top_level(_lines("root: x\n"), "nope")


def test_unset_nested_removes_child() -> None:
    lines = _lines(BASE_YAML)
    config_store.unset_nested(lines, "course_dirs", "CSC5010")
    out = "\n".join(lines)
    assert "CSC5010" not in out
    assert "DDA5002" in out


def test_unset_nested_missing_raises_not_found() -> None:
    with pytest.raises(NotFoundError):
        config_store.unset_nested(_lines(BASE_YAML), "course_dirs", "NOPE")


def test_parse_value_yaml_scalars() -> None:
    assert config_store.parse_value("3") == 3
    assert config_store.parse_value("true") is True
    assert config_store.parse_value("all") == "all"
    assert config_store.parse_value("[a, b]") == ["a", "b"]


def test_parse_value_rejects_mapping() -> None:
    with pytest.raises(ConfigError, match="点号"):
        config_store.parse_value("{a: b}")


def test_apply_to_file_roundtrip(tmp_path: Path) -> None:
    target = tmp_path / "config.yaml"
    target.write_text(BASE_YAML, encoding="utf-8")
    config_store.apply_to_file(target, "root", "D:/x")
    assert "root: D:/x" in target.read_text(encoding="utf-8")
    config_store.apply_to_file(target, "course_dirs.CSC5010", None)
    assert "CSC5010" not in target.read_text(encoding="utf-8")


def test_apply_to_file_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="不存在"):
        config_store.apply_to_file(tmp_path / "nope.yaml", "root", "x")


# ---------------------------------------------------------------- Settings 校验与分层


def test_settings_defaults() -> None:
    s = Settings()
    assert s.root == "~/courses"
    assert s.include == "all"
    assert s.max_depth == 3
    assert s.announcements is True
    assert s.course_dirs == {}


def test_settings_normalizes_scalar_include() -> None:
    """``include: CSC5010`` 归一为列表。

    ``mode="before"`` 校验器刻意接受宽松输入（标量/None），所以这里绕过静态
    类型标注，直接用 model_validate 走真实的「原始 YAML 值」路径。
    """
    assert Settings.model_validate({"include": "CSC5010"}).include == ["CSC5010"]
    assert Settings(include="all").include == "all"
    assert Settings.model_validate({"include": None}).include == "all"


def test_settings_normalizes_empty_course_dirs() -> None:
    assert Settings.model_validate({"course_dirs": None}).course_dirs == {}


@pytest.mark.parametrize("depth", [0, 11, 999])
def test_settings_rejects_out_of_range_max_depth(depth: int) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(max_depth=depth)


def test_settings_ignores_unknown_keys() -> None:
    """``extra=ignore``：旧配置里已删除的键不应导致启动失败。"""
    s = Settings.model_validate({"root": "x", "removed_key": "y"})
    assert s.root == "x"


def test_settings_resolve_root_expands_user() -> None:
    s = Settings(root="~/courses")
    assert str(s.resolve_root()).endswith("courses")
    assert not str(s.resolve_root()).startswith("~")


def test_settings_resolve_root_relative_to_config_dir(tmp_path: Path) -> None:
    cfg = tmp_path / "sub" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    s = Settings(root="courses")
    assert s.resolve_root(cfg) == (tmp_path / "sub" / "courses").resolve()


def test_load_settings_defaults_when_file_missing(tmp_path: Path) -> None:
    s, path = load_settings(tmp_path / "nope.yaml")
    assert s.root == "~/courses"
    assert path == tmp_path / "nope.yaml"


def test_load_settings_file_layer(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: D:/from-file\nmax_depth: 4\n", encoding="utf-8")
    s, _ = load_settings(cfg)
    assert s.root == "D:/from-file"
    assert s.max_depth == 4


def test_load_settings_env_beats_file(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: D:/from-file\n", encoding="utf-8")
    monkeypatch.setenv("BB_SYNC_ROOT", "E:/from-env")
    s, _ = load_settings(cfg)
    assert s.root == "E:/from-env"


def test_load_settings_cli_beats_env(tmp_path: Path, monkeypatch) -> None:
    """四层优先级最高层：CLI 参数。"""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: D:/from-file\n", encoding="utf-8")
    monkeypatch.setenv("BB_SYNC_ROOT", "E:/from-env")
    s, _ = load_settings(cfg, cli_overrides={"root": "F:/from-cli"})
    assert s.root == "F:/from-cli"


def test_load_settings_ignores_none_cli_overrides(tmp_path: Path) -> None:
    """Typer 的可选参数常为 None，必须忽略而不是覆盖成 None。"""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: D:/from-file\n", encoding="utf-8")
    s, _ = load_settings(cfg, cli_overrides={"root": None, "max_depth": None})
    assert s.root == "D:/from-file"


def test_load_settings_invalid_value_raises_config_error(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("max_depth: 999\n", encoding="utf-8")
    with pytest.raises(ConfigError) as ei:
        load_settings(cfg)
    assert "max_depth" in ei.value.hint


def test_read_raw_rejects_non_mapping(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="映射"):
        read_raw(cfg)


def test_read_raw_broken_yaml(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="格式错误"):
        read_raw(cfg)


def test_ensure_config_file_is_idempotent(tmp_path: Path) -> None:
    target = tmp_path / ".bb-sync" / "config.yaml"
    assert ensure_config_file(target) is True
    assert target.read_text(encoding="utf-8") == DEFAULT_CONFIG_TEXT
    assert ensure_config_file(target) is False


def test_default_config_text_is_parseable() -> None:
    """默认配置必须能被自己解析成合法 Settings（防止模板写错）。"""
    import yaml

    data = yaml.safe_load(DEFAULT_CONFIG_TEXT)
    s = Settings.model_validate(data)
    assert s.max_depth == 3
    assert set(s.keywords) == {"assignments", "tutorials", "lectures"}


def test_config_target_prefers_explicit(tmp_path: Path) -> None:
    assert config_target(str(tmp_path / "x.yaml")) == tmp_path / "x.yaml"


def test_config_target_prefers_cwd(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("root: x\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert config_target() == cfg


# ---------------------------------------------------------------- 下载根目录


def test_ensure_root_directory_creates_nested_path(tmp_path: Path) -> None:
    from bb_sync.core.service import ensure_root_directory

    target = tmp_path / "nested" / "courses"
    assert ensure_root_directory(target) is True
    assert target.is_dir()
    assert ensure_root_directory(target) is False


def test_ensure_root_directory_reports_unavailable_drive(tmp_path: Path, monkeypatch) -> None:
    from bb_sync.core import service

    target = tmp_path / "courses"
    monkeypatch.setattr(service, "_drive_available", lambda root: False)

    with pytest.raises(ConfigError, match="磁盘不可用"):
        service.ensure_root_directory(target)
    assert not target.exists()


def test_macos_unmounted_volume_is_unavailable(monkeypatch) -> None:
    """macOS 的 /Volumes/<名称> 未挂载时，不应在 /Volumes 下误建普通目录。"""
    from bb_sync.core import service

    monkeypatch.setattr(service.sys, "platform", "darwin")
    root = Path("/Volumes/bb-sync-never-mounted/courses")

    assert service._drive_available(root) is False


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


# ---------------------------------------------------------------- 抓取辅助函数


def test_match_category_priority() -> None:
    from bb_sync.blackboard.scraper import match_category
    from bb_sync.core.config import DEFAULT_KEYWORDS

    # assignments 优先于 tutorials
    assert match_category("Homework and lab notes", DEFAULT_KEYWORDS) == "assignments"
    assert match_category("Tutorial slides", DEFAULT_KEYWORDS) == "tutorials"
    assert match_category("Lecture 01", DEFAULT_KEYWORDS) == "lectures"
    assert match_category("misc", DEFAULT_KEYWORDS) is None


def test_categorize_falls_back_to_lectures() -> None:
    from bb_sync.blackboard.scraper import categorize
    from bb_sync.core.config import DEFAULT_KEYWORDS

    assert categorize("随便什么", DEFAULT_KEYWORDS) == "lectures"


def test_match_category_is_case_insensitive() -> None:
    from bb_sync.blackboard.scraper import match_category
    from bb_sync.core.config import DEFAULT_KEYWORDS

    assert match_category("HOMEWORK 1", DEFAULT_KEYWORDS) == "assignments"


def test_match_category_does_not_hit_inside_words() -> None:
    """短关键词按整词匹配：Syllabus 不能被 lab 命中而进 tutorials。"""
    from bb_sync.blackboard.scraper import match_category
    from bb_sync.core.config import DEFAULT_KEYWORDS

    assert match_category("Syllabus.pdf", DEFAULT_KEYWORDS) is None
    assert match_category("Collaborative notes", DEFAULT_KEYWORDS) == "lectures"
    assert match_category("Assessment Scheme", DEFAULT_KEYWORDS) == "assignments"
    assert match_category("Lab 1", DEFAULT_KEYWORDS) == "tutorials"
    assert match_category("Labs", DEFAULT_KEYWORDS) == "tutorials"
    assert match_category("hw1.pdf", DEFAULT_KEYWORDS) == "assignments"
    assert match_category("Assignments", DEFAULT_KEYWORDS) == "assignments"
    # 连写的 CamelCase 词仍要识别（PropLogicHomeWork2026 是 HW5 题目）
    assert match_category("PropLogicHomeWork2026.pdf", DEFAULT_KEYWORDS) == "assignments"
    assert match_category("Content / Group Project", DEFAULT_KEYWORDS) == "assignments"


class _FakeFolderPage:
    """只实现 find_files 会用到的 goto / 等待 / 选择器接口。"""

    def __init__(self, pages: dict[str, dict[str, list]]) -> None:
        self.pages = pages
        self.url = ""

    def goto(self, url: str, **kwargs):
        self.url = url

        class _Resp:
            status = 200

        return _Resp()

    def wait_for_selector(self, *args, **kwargs) -> None:
        return None

    def wait_for_load_state(self, *args, **kwargs) -> None:
        return None

    def wait_for_timeout(self, *args, **kwargs) -> None:
        return None

    def eval_on_selector_all(self, selector: str, script: str = ""):
        data = self.pages.get(self.url, {})
        if "bbcswebdav" in selector:
            return data.get("files", [])
        if "listContent.jsp" in selector:
            return data.get("folders", [])
        return []


def _content_link(cid: str, name: str) -> list[str]:
    return [
        f"https://bb.cuhk.edu.cn/webapps/blackboard/content/listContent.jsp?content_id={cid}&mode=reset",
        name,
    ]


def test_find_files_skips_menu_links_and_keeps_ancestor_folder_semantics() -> None:
    """顶层菜单链接不能被当成子文件夹提前消费，内容区父路径要参与归类。"""
    from bb_sync.blackboard.scraper import find_files
    from bb_sync.core.config import DEFAULT_KEYWORDS

    url_a = "https://bb/a"
    url_b = "https://bb/b"
    url_c = _content_link("_3_1", "Assignments")[0]
    url_d = _content_link("_4_1", "Week 1")[0]
    menu_ids = {"_1_1", "_2_1"}
    pages = {
        url_a: {
            "files": [["https://bb/f/syllabus", "Syllabus.pdf"]],
            "folders": [
                _content_link("_2_1", "Tutorials"),  # 顶层菜单链接，应跳过
                _content_link("_3_1", "Assignments"),
            ],
        },
        url_b: {
            "files": [["https://bb/f/a1", "Assignment_1.pdf"]],
            "folders": [_content_link("_4_1", "Week 1")],
        },
        url_c: {
            "files": [["https://bb/f/solution", "solution.pdf"]],
            "folders": [],
        },
        url_d: {
            "files": [["https://bb/f/handout", "handout.pdf"]],
            "folders": [],
        },
    }
    visited: set[str] = set()
    page = _FakeFolderPage(pages)

    a_items = find_files(
        page,  # type: ignore[arg-type]
        url_a,
        "Content",
        1,
        2,
        DEFAULT_KEYWORDS,
        visited,
        menu_ids=menu_ids,
    )

    assert url_b not in visited  # 顶层菜单没有被 A 的递归吞掉
    assert [(item.name, item.category) for item in a_items] == [
        ("Syllabus.pdf", "lectures"),
        ("solution.pdf", "assignments"),
    ]

    b_items = find_files(
        page,  # type: ignore[arg-type]
        url_b,
        "Tutorials",
        1,
        2,
        DEFAULT_KEYWORDS,
        visited,
        menu_ids=menu_ids,
    )

    assert [(item.name, item.category) for item in b_items] == [
        ("Assignment_1.pdf", "assignments"),
        ("handout.pdf", "tutorials"),
    ]


def test_status_area_walk_skips_menu_links_and_reaches_subfolders() -> None:
    """status 收集提交入口时也要排除顶层菜单，避免后续内容区的子文件夹漏掉。"""
    from bb_sync.blackboard import status

    class _FakeStatusPage:
        def __init__(self) -> None:
            self.url = ""

        def goto(self, url: str, **kwargs):
            self.url = url

            class _Resp:
                status = 200

            return _Resp()

        def wait_for_timeout(self, *args, **kwargs) -> None:
            return None

        def eval_on_selector_all(self, selector: str, script: str = ""):
            if "uploadAssignment" in selector:
                if self.url == url_c:
                    return [
                        {
                            "href": "https://bb/webapps/assignment/uploadAssignment"
                            "?course_id=_1_1&content_id=_9_1",
                            "text": "HW1",
                            "title": "",
                        }
                    ]
                return []
            if "listContent.jsp" in selector:
                if self.url == url_a:
                    return [{"href": _content_link("_2_1", "B")[0], "text": "B", "title": ""}]
                if self.url == url_b:
                    return [{"href": _content_link("_3_1", "HW1")[0], "text": "HW1", "title": ""}]
            return []

    url_a = "https://bb/a"
    url_b = "https://bb/b"
    url_c = _content_link("_3_1", "HW1")[0]
    page = _FakeStatusPage()
    links: list = []
    seen: set[str] = set()
    visited: set[str] = set()
    menu_ids = {"_1_1", "_2_1"}

    status._collect_area_links(
        page,  # type: ignore[arg-type]
        url_a,
        1,
        2,
        visited,
        links,
        seen,
        menu_ids=menu_ids,
    )
    status._collect_area_links(
        page,  # type: ignore[arg-type]
        url_b,
        1,
        2,
        visited,
        links,
        seen,
        menu_ids=menu_ids,
    )

    assert [link.content_id for link in links] == ["_9_1"]


def test_make_slug_with_code() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import make_slug

    c = Course(bb_id="_1_1", title="CSC5010: Deep Learning and Their Applications_L01")
    slug = make_slug(c)
    assert slug.startswith("CSC5010_")
    assert len(slug) <= 40 + len("CSC5010_")
    assert " " not in slug


def test_make_slug_skips_stop_words() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import make_slug

    c = Course(bb_id="_1_1", title="DDA5002 The Foundations of Data Science")
    slug = make_slug(c)
    assert "THE" not in slug.upper()
    assert slug.startswith("DDA5002")


def test_make_slug_without_code_sanitizes_title() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import make_slug

    c = Course(bb_id="_1_1", title="随便 课程 / name")
    slug = make_slug(c)
    assert "/" not in slug
    assert slug  # 非空


def test_sanitize_filename_strips_illegal_chars() -> None:
    from bb_sync.blackboard.scraper import sanitize_filename

    assert sanitize_filename('a/b\\c:d*e?f"g<h>i|j') == "a_b_c_d_e_f_g_h_i_j"


def test_sanitize_filename_truncates_and_defaults() -> None:
    from bb_sync.blackboard.scraper import sanitize_filename

    assert len(sanitize_filename("x" * 500)) == 150
    assert sanitize_filename("   ") == "untitled"


def test_sanitize_filename_normalizes_unicode() -> None:
    from bb_sync.blackboard.scraper import sanitize_filename

    # 全角字符 NFKC 归一为半角
    assert sanitize_filename("ＡＢＣ") == "ABC"


# ---------------------------------------------------------------- Due / To Do


def test_parse_due_date_supports_blackboard_formats() -> None:
    from datetime import date

    from bb_sync.blackboard.scraper import parse_due_date

    assert parse_due_date(" - Due 10/21/26") == date(2026, 10, 21)
    assert parse_due_date("Due 1/2/2027") == date(2027, 1, 2)
    assert parse_due_date("No date") is None
    assert parse_due_date("Due 13/40/26") is None


def test_parse_due_entries_normalizes_and_deduplicates() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_due_entries

    course = Course(bb_id="_18482_1", title="CSC5010: Artificial Intelligence")
    entries = [
        {"title": "  Homework   1  ", "due_text": " - Due 10/10/26 "},
        {"title": "Homework 1", "due_text": "- Due 10/10/2026"},
        {"title": "", "due_text": "Due 10/11/26"},
    ]

    items = parse_due_entries(entries, course)

    assert len(items) == 1
    assert items[0].title == "Homework 1"
    assert items[0].course_code == "CSC5010"
    assert items[0].due_date is not None
    assert items[0].due_date.isoformat() == "2026-10-10"


def test_scrape_due_items_extracts_only_leaf_rows() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import scrape_due_items
    from bb_sync.core.output import Console

    class FakePage:
        def goto(self, url: str, **kwargs):
            assert "id=_18482_1" in url
            return None

        def wait_for_selector(
            self, selector: str, timeout: int | None = None, state: str | None = None
        ) -> None:
            assert selector == "#pastDueView li, #dueView li"

        def wait_for_load_state(self, state: str | None = None, timeout: int | None = None) -> None:
            return None

        def wait_for_timeout(self, timeout: int) -> None:
            assert timeout <= 300

        def eval_on_selector_all(self, selector: str, script: str):
            assert selector == "#pastDueView li, #dueView li"
            assert "querySelector('.due')" in script
            return [{"title": "Homework 1", "due_text": "- Due 10/10/26"}]

    course = Course(bb_id="_18482_1", title="CSC5010: Artificial Intelligence")
    items = scrape_due_items(FakePage(), course, Console(quiet=True))  # type: ignore[arg-type]

    assert [item.title for item in items] == ["Homework 1"]


def test_parse_announcement_date_supports_common_formats() -> None:
    from datetime import date

    from bb_sync.blackboard.scraper import parse_announcement_date

    reference = date(2026, 9, 29)
    assert parse_announcement_date(
        "scheduled for Tuesday, October 13, 2026", reference=reference
    ) == date(2026, 10, 13)
    assert parse_announcement_date("moved to Oct.13", reference=reference) == date(2026, 10, 13)
    assert parse_announcement_date("on 13 November 2026", reference=reference) == date(2026, 11, 13)
    assert parse_announcement_date("2026年10月13日 9:00", reference=reference) == date(2026, 10, 13)
    assert parse_announcement_date("Due 10/13/26", reference=reference) == date(2026, 10, 13)
    assert parse_announcement_date("no date here", reference=reference) is None
    assert parse_announcement_date("Due 13/40/26", reference=reference) is None


def test_parse_announcement_due_items_keeps_only_dated_quiz() -> None:
    """只收录带近期日期的测验：资料/回顾类公告不能变成待办。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18482_1", title="MDS5020:Data Mining_L01")
    entries = [
        {
            "title": "In-Class Quiz-1 (Oct.13)",
            "posted_on": "Posted on: Tuesday, September 29, 2026 5:02:06 PM CST",
            "body_markdown": (
                "Dear Students,\n\n"
                "In-Class Quiz-1 is scheduled for **Tuesday, Octorber 13, 2026**.\n\n"
                "Please note that after the quiz ends at 9:20, return to the classroom."
            ),
        },
        {
            "title": "Week 4 Materials Uploaded",
            "posted_on": "Posted on: Tuesday, September 29, 2026 9:02:16 AM CST",
            "body_markdown": (
                "The submission of the Assignment 1 deadline to **11:59 PM on October 11**, "
                "and review the questions in **coding_quiz-1.zip on**Blackboard."
            ),
        },
        {
            "title": "Quiz 3 details",
            "posted_on": "Posted on: Monday, October 5, 2026 10:00:00 AM CST",
            "body_markdown": "The date will be announced later.",
        },
        {
            "title": "Quiz 1 Recap",
            "posted_on": "Posted on: Tuesday, October 20, 2026 10:00:00 AM CST",
            "body_markdown": "The quiz was held on October 13 and went well.",
        },
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 10, 13))

    # 第一条是测验；第二条公告里「Assignment 1 deadline + 日期」现在也会收录。
    assert [(item.kind, item.title) for item in items] == [
        ("quiz", "In-Class Quiz-1 (Oct.13)"),
        ("assignment", "Assignment 1"),
    ]
    assert [item.due_date.isoformat() for item in items if item.due_date] == [
        "2026-10-13",
        "2026-10-11",
    ]
    assert items[0].course_code == "MDS5020"


def test_parse_announcement_due_items_drops_events_past_retention() -> None:
    """考完超过保留期的公告事件不再收录；最近几天内的仍保留，供回看。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="MDS5020:Data Mining_L01")
    entries = [
        {
            "title": "In-Class Quiz-1 (Oct.13)",
            "posted_on": "Posted on: Tuesday, September 29, 2026 5:02:06 PM CST",
            "body_markdown": "In-Class Quiz-1 is scheduled for **Octorber 13, 2026**.",
        },
        {
            "title": "In-Class Quiz-0 (Oct.7)",
            "posted_on": "Posted on: Tuesday, September 22, 2026 5:02:06 PM CST",
            "body_markdown": "In-Class Quiz-0 is scheduled for **October 7, 2026**.",
        },
        {
            "title": "In-Class Quiz-Past (Oct.1)",
            "posted_on": "Posted on: Tuesday, September 15, 2026 5:02:06 PM CST",
            "body_markdown": "In-Class Quiz-Past is scheduled for **October 1, 2026**.",
        },
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 10, 14))

    # 10/13 与 10/7（恰好 7 天）在保留期内，10/1 已超期。
    assert [item.title for item in items] == [
        "In-Class Quiz-1 (Oct.13)",
        "In-Class Quiz-0 (Oct.7)",
    ]


def test_parse_announcement_due_items_infers_year_across_term_boundary() -> None:
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="MDS5020:Data Mining_L01")
    entries = [
        {
            "title": "Quiz 2 Details",
            "posted_on": "Posted on: Monday, December 7, 2026 10:00:00 AM CST",
            "body_markdown": "It will be held on January 10.",
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 12, 7))

    assert [item.due_date.isoformat() for item in items if item.due_date] == ["2027-01-10"]


def test_parse_announcement_due_items_recognizes_exams() -> None:
    """exam 系关键词与 midterm / final + test 组合算考试，日常措辞不算。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Final Exam Schedule",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "The final exam will be held on **December 15, 2026** in LT-1.",
        },
        {
            "title": "Midterm Test",
            "posted_on": "Posted on: Monday, October 5, 2026 10:00:00 AM CST",
            "body_markdown": "Midterm Test on November 3.",
        },
        {
            "title": "期末考试安排",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "考试时间为 2026年12月20日 9:00。",
        },
        {
            "title": "Mid-term Examination",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "The examination takes place on December 20, 2026.",
        },
        {
            "title": "Final project report",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "Submit the final report by December 1, 2026.",
        },
        {
            "title": "Lab 3 reminder",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "Please test your code on the sample data before Friday.",
        },
        {
            "title": "Week 6 slides",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "For example, the dataset posted on December 8, 2026 is optional.",
        },
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 11, 2))

    assert [(item.kind, item.title) for item in items] == [
        ("exam", "Final Exam Schedule"),
        ("exam", "Midterm Test"),
        ("exam", "期末考试安排"),
        ("exam", "Mid-term Examination"),
    ]
    assert [item.due_date.isoformat() for item in items if item.due_date] == [
        "2026-12-15",
        "2026-11-03",
        "2026-12-20",
        "2026-12-20",
    ]


def test_parse_announcement_due_items_ignores_exam_mentioned_as_context() -> None:
    """考场调整公告里顺带提到 CET 考试，不该被当成一场考试待办。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18443_1", title="DDA5002:Optimization_L02")
    entries = [
        {
            "title": "Classroom Change on Dec 11",
            "posted_on": "Posted on: Tuesday, December 1, 2026 5:47:55 PM CST",
            "body_markdown": (
                "Dear students,\n\n"
                "Due to the university's preparations for the CET-4 and CET-6 exams, "
                "our DDA5002 class on Friday, December 11, will be moved from TB103 to TB102. "
                "The class time remains unchanged.\n\nBest,\n\nJ.Y"
            ),
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 12, 2))

    assert items == []


def test_parse_announcement_due_items_keeps_body_only_exam() -> None:
    """标题很泛但正文明确写考试日期时仍然收录，避免修过头。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Important notice",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "The final exam will be held on **December 15, 2026** in LT-1.",
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 11, 2))

    assert [
        (item.kind, item.due_date.isoformat() if item.due_date else None) for item in items
    ] == [("exam", "2026-12-15")]


def test_parse_announcement_due_items_prefers_exam_over_quiz() -> None:
    """一条公告同时提到考试和测验时归为考试：覆盖测验内容的期末考不该被当成测验。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="MDS5020:Data Mining_L01")
    entries = [
        {
            "title": "Final Exam and Quiz 4",
            "posted_on": "Posted on: Monday, November 2, 2026 10:00:00 AM CST",
            "body_markdown": "The Final Exam covers Quiz 1-3 and is set for December 15, 2026.",
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 11, 2))

    assert [
        (item.kind, item.due_date.isoformat() if item.due_date else None) for item in items
    ] == [("exam", "2026-12-15")]


def test_parse_announcement_due_items_reads_exam_date_on_next_line() -> None:
    """日期写在关键词的下一行（标题 + 空行 + Date: …）也要能读到，别被空行截断。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_1_1", title="DDA5002:Optimization_L02")
    entries = [
        {
            "title": "Midterm Exam Information",
            "posted_on": "Posted on: Saturday, October 24, 2026 2:48:55 PM CST",
            "body_markdown": (
                "Please note the following details for the upcoming midterm exam:\n\n"
                "**Date**: Sunday, November 1\n"
                "**Time**: 10:00 a.m.-12:00 p.m."
            ),
        },
        {
            "title": "Midterm Exam and Coding Assignment 2",
            "posted_on": "Posted on: Tuesday, October 27, 2026 2:36:47 PM CST",
            "body_markdown": (
                "Dear Students,\n\n"
                "1. Midterm Exam Schedule\n\n"
                "- Date: November 3, 2026, Tuesday\n"
                "- Time: 9:00-9:50 AM"
            ),
        },
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 10, 31))

    assert [(item.kind, item.due_date.isoformat()) for item in items if item.due_date] == [
        ("exam", "2026-11-01"),
        ("exam", "2026-11-03"),
    ]


def test_parse_announcement_due_items_collects_assignment_deadlines() -> None:
    """公告里的作业截止行要能认出作业名：行内、上一行、公告标题三种写法。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18482_1", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Release of Homework 4&5",
            "posted_on": "Posted on: Saturday, October 24, 2026 5:25:09 PM CST",
            "body_markdown": (
                "Here are the deadlines:\n\n"
                "- **HW4:** Due by **Oct. 31 at 11:59 PM**.\n"
                "- **HW5:** Due by **Nov. 8 at 11:59 PM**."
            ),
        },
        {
            "title": "Assignment 3 Released",
            "posted_on": "Posted on: Saturday, October 17, 2026 11:20:22 PM CST",
            "body_markdown": (
                "Homework assignment 3 is now available on Blackboard. "
                "Please note that it is due by the end of the day on October 30th."
            ),
        },
        {
            "title": "Coding Assignment 2 Release",
            "posted_on": "Posted on: Tuesday, October 27, 2026 2:36:47 PM CST",
            "body_markdown": "2. Coding Assignment 2 Release\n\n- Deadline: 23:59, November 2, 2026",
        },
        {
            # 没有可识别的作业名：日期再新也不能当成作业 deadline
            "title": "Week 4 Materials Uploaded",
            "posted_on": "Posted on: Tuesday, September 29, 2026 9:02:16 AM CST",
            "body_markdown": "Reminder: the deadline is 11:59 pm, Oct. 29th.",
        },
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 10, 31))

    assert [
        (item.kind, item.title, item.due_date.isoformat() if item.due_date else None)
        for item in items
    ] == [
        ("assignment", "HW4", "2026-10-31"),
        ("assignment", "HW5", "2026-11-08"),
        ("assignment", "Homework assignment 3", "2026-10-30"),
        ("assignment", "Assignment 2", "2026-11-02"),
    ]


def test_parse_announcement_due_items_accepts_unnumbered_homework() -> None:
    """主题式作业名（没有编号）也要收录：CSC5010 那道概率推理作业就是这种写法。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18482_1", code="CSC5010", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Homework on Probabilistic Reasoning",
            "posted_on": "Posted on: Wednesday, November 4, 2026 4:04:43 PM CST",
            "body_markdown": (
                "Homework on Probabilistic Reasoning is assigned.\n\nDeadline is Nov 15, 2026"
            ),
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 11, 4))

    assert [
        (item.kind, item.title, item.due_date.isoformat() if item.due_date else None)
        for item in items
    ] == [("assignment", "Homework on Probabilistic Reasoning", "2026-11-15")]


def test_parse_announcement_due_items_reads_numbered_assignment_fixture() -> None:
    """DDA5002 的 Assignment 4 公告：编号式写法照旧能认出，日期取自 prose。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18443_1", code="DDA5002", title="DDA5002: Optimization")
    entries = [
        {
            "title": "Assignment 4 Released",
            "posted_on": "Posted on: Wednesday, November 4, 2026 1:42:39 PM CST",
            "body_markdown": (
                "Dear All,\n\n"
                "Homework assignment 4 is now available on Blackboard. Please note that it is "
                "due by the end of the day on November 13th.\n\n"
                "Best,\n\nJunchi Yang"
            ),
        }
    ]

    items = parse_announcement_due_items(entries, course, today=date(2026, 11, 4))

    assert [
        (item.kind, item.title, item.due_date.isoformat() if item.due_date else None)
        for item in items
    ] == [("assignment", "Homework assignment 4", "2026-11-13")]


def test_parse_announcement_due_items_requires_deadline_wording() -> None:
    """标题里有 homework 也不够：截止行必须同时有日期和截止表达。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18482_1", code="CSC5010", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Homework 3 Released",
            "posted_on": "Posted on: Wednesday, November 4, 2026 4:04:43 PM CST",
            "body_markdown": (
                "Homework 3 solutions are posted.\n\nThe lecture on Nov 20 covers the exam."
            ),
        }
    ]

    assert parse_announcement_due_items(entries, course, today=date(2026, 11, 4)) == []


def test_parse_announcement_due_items_still_ignores_unrelated_deadline() -> None:
    """没有作业语境时，带截止词和日期的提醒仍然不收录（编号放宽不等于取消守卫）。"""
    from datetime import date

    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import parse_announcement_due_items

    course = Course(bb_id="_18482_1", code="CSC5010", title="CSC5010: Artificial Intelligence")
    entries = [
        {
            "title": "Week 4 Materials Uploaded",
            "posted_on": "Posted on: Tuesday, September 29, 2026 9:02:16 AM CST",
            "body_markdown": "Reminder: the deadline is 11:59 pm, Oct. 29th.",
        }
    ]

    assert parse_announcement_due_items(entries, course, today=date(2026, 10, 31)) == []


def test_merge_due_items_prefers_todo_over_announcement_duplicate() -> None:
    """同一天、同一件事且叫法一致：保留 To Do 那份，不产生分歧标注。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import merge_due_items

    todo = DueItem("_1_1", "MDS5020", "DM", "Assignment 2", date(2026, 11, 2))
    duplicate = DueItem(
        "_1_1", "MDS5020", "DM", "Assignment 2", date(2026, 11, 2), kind="assignment"
    )
    exam = DueItem("_1_1", "MDS5020", "DM", "Midterm Exam", date(2026, 11, 2), kind="exam")

    merged = merge_due_items([todo], [duplicate, exam])

    # 同一天但不同的事（作业 vs 考试）都要保留
    assert merged == [todo, exam]


def test_merge_due_items_keeps_conflicting_announcement_title_as_alias() -> None:
    """To Do 与公告编号对不上时保留 To Do 的日期，但把公告叫法记成别名。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import merge_due_items

    todo = DueItem("_18443_1", "DDA5002", "DDA5002", "Assignment 5", date(2026, 11, 13))
    announcement = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA5002",
        "Homework assignment 4",
        date(2026, 11, 13),
        kind="assignment",
    )

    merged = merge_due_items([todo], [announcement])

    assert len(merged) == 1
    assert merged[0].title == "Assignment 5"
    assert merged[0].due_date == date(2026, 11, 13)
    assert merged[0].kind == "task"
    assert merged[0].aliases == ("Homework assignment 4",)


def test_merge_due_items_ignores_wording_only_difference() -> None:
    """同一编号的两种写法（HW4 与 Homework assignment 4）不算分歧。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import merge_due_items

    todo = DueItem("_1_1", "CSC5010", "AI", "HW4", date(2026, 10, 31))
    announcement = DueItem(
        "_1_1", "CSC5010", "AI", "Homework assignment 4", date(2026, 10, 31), kind="assignment"
    )

    merged = merge_due_items([todo], [announcement])

    assert merged == [todo]


def test_merge_due_items_keeps_unmatched_announcement_separate() -> None:
    """主题词不重叠时无法确认是同一件事：两条都留下，不做猜测性合并。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import merge_due_items

    todo = DueItem("_1_1", "CSC5010", "AI", "Assignment 5", date(2026, 11, 15))
    announcement = DueItem(
        "_1_1",
        "CSC5010",
        "AI",
        "Homework on Probabilistic Reasoning",
        date(2026, 11, 15),
        kind="assignment",
    )

    merged = merge_due_items([todo], [announcement])

    assert [item.title for item in merged] == [
        "Assignment 5",
        "Homework on Probabilistic Reasoning",
    ]


def test_merge_due_items_appends_announcement_without_todo() -> None:
    """To Do 模块没有对应条目时，公告推断的待办原样补进来，不带别名。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import merge_due_items

    announcement = DueItem(
        "_1_1",
        "CSC5010",
        "AI",
        "Homework on Probabilistic Reasoning",
        date(2026, 11, 15),
        kind="assignment",
    )

    merged = merge_due_items([], [announcement])

    assert merged == [announcement]
    assert merged[0].aliases == ()


def test_due_item_as_dict_includes_aliases() -> None:
    """--json 输出要带上别名，脚本能据此发现来源分歧。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem

    plain = DueItem("_1_1", "CSC5010", "AI", "HW4", date(2026, 10, 31))
    conflicted = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4",),
    )

    assert plain.as_dict()["aliases"] == []
    assert conflicted.as_dict()["aliases"] == ["Homework assignment 4"]


def test_build_due_markdown_keeps_overdue_assignment_actionable() -> None:
    """公告推断的作业逾期仍算「已逾期」：它可能还没交，不能像考完的考试那样归档。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "HW4", date(2026, 10, 30), kind="assignment")

    markdown = build_due_markdown(
        [course],
        [item],
        generated_at=datetime(2026, 10, 31, 8, 30),
        today=date(2026, 10, 31),
    )

    assert "## 已逾期（1）" in markdown
    assert "（逾期 1 天）" in markdown
    assert "【作业】HW4" in markdown
    assert "已过期事件" not in markdown


def test_write_due_markdown_skips_unchanged_content(tmp_path: Path) -> None:
    """内容没变就不重写：否则每次运行都只多一行「更新时间」的 diff。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 31))

    first = write_due_markdown(
        path,
        [course],
        [item],
        today=date(2026, 10, 31),
        generated_at=datetime(2026, 10, 31, 9, 0),
    )
    before = path.read_text(encoding="utf-8")
    second = write_due_markdown(
        path,
        [course],
        [item],
        today=date(2026, 10, 31),
        generated_at=datetime(2026, 10, 31, 18, 0),
    )

    assert first is True
    assert second is False
    assert path.read_text(encoding="utf-8") == before
    assert "09:00" in before  # 保留原先的更新时间


def test_write_due_markdown_rewrites_when_content_changes(tmp_path: Path) -> None:
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    first_item = DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 31))
    second_item = DueItem("_1_1", "CSC5010", "AI", "Homework 2", date(2026, 11, 8))

    write_due_markdown(
        path, [course], [first_item], today=date(2026, 10, 31), generated_at=datetime(2026, 10, 31)
    )
    changed = write_due_markdown(
        path,
        [course],
        [first_item, second_item],
        today=date(2026, 10, 31),
        generated_at=datetime(2026, 10, 31),
    )

    assert changed is True
    assert "Homework 2" in path.read_text(encoding="utf-8")


def test_build_due_markdown_renders_checkboxes() -> None:
    """每条待办都是 GFM 任务列表项，写完可以直接勾选。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 31))

    markdown = build_due_markdown(
        [course], [item], generated_at=datetime(2026, 10, 31, 8, 30), today=date(2026, 10, 31)
    )

    assert "- [ ] **2026-10-31**" in markdown
    assert "`- [ ]` → `- [x]`" in markdown


def test_write_due_markdown_preserves_checked_items(tmp_path: Path) -> None:
    """在 due.md 里勾选后，下次同步保留 [x]；内容没变时连文件都不重写。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 31))

    write_due_markdown(
        path, [course], [item], today=date(2026, 10, 31), generated_at=datetime(2026, 10, 31, 9, 0)
    )
    # 模拟用户手动勾选
    path.write_text(
        path.read_text(encoding="utf-8").replace("- [ ] ", "- [x] ", 1), encoding="utf-8"
    )
    checked = path.read_text(encoding="utf-8")

    changed = write_due_markdown(
        path,
        [course],
        [item],
        today=date(2026, 10, 31),
        generated_at=datetime(2026, 10, 31, 18, 0),
    )

    assert changed is False
    assert path.read_text(encoding="utf-8") == checked
    assert "- [x] **2026-10-31**" in checked


def test_write_due_markdown_preserves_manual_sections(tmp_path: Path) -> None:
    """同步只改生成区；手写章节、备注和旧的完成记录都要原样保留。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    path.write_text(
        "# 课程待办\n\n"
        "## 现在优先做\n\n"
        "- [ ] **12/10 — CEC 期末论文**\n"
        "  - 先交电子版。\n\n"
        "## 已完成\n\n"
        "- [x] **2026-12-02 截止项** — CSC5010 Homework 5（已提前完成）。\n",
        encoding="utf-8",
    )
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", course.title, "Homework 5", date(2026, 12, 2))

    changed = write_due_markdown(
        path,
        [course],
        [item],
        today=date(2026, 12, 2),
        generated_at=datetime(2026, 12, 2, 21, 0),
    )

    text = path.read_text(encoding="utf-8")
    assert changed is True
    assert "## 现在优先做" in text
    assert "先交电子版。" in text
    assert "- [x] **2026-12-02 截止项** — CSC5010 Homework 5" in text
    # 手写的完成记录能认回本次待办，生成区不能又冒出一条未完成。
    assert "- [x] **2026-12-02**（今天）" in text
    assert text.count("CSC5010 Homework 5") == 1


def test_write_due_markdown_replaces_only_managed_block(tmp_path: Path) -> None:
    """第二次同步只替换标记之间的内容，标记之外新增的笔记不会丢。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    first = DueItem("_1_1", "CSC5010", course.title, "Homework 1", date(2026, 10, 31))
    second = DueItem("_1_1", "CSC5010", course.title, "Homework 2", date(2026, 11, 8))

    write_due_markdown(
        path, [course], [first], today=date(2026, 10, 31), generated_at=datetime(2026, 10, 31)
    )
    path.write_text(
        path.read_text(encoding="utf-8") + "\n## 我的笔记\n\n- 手动加一条。\n",
        encoding="utf-8",
    )

    write_due_markdown(
        path,
        [course],
        [first, second],
        today=date(2026, 10, 31),
        generated_at=datetime(2026, 10, 31, 20, 0),
    )

    text = path.read_text(encoding="utf-8")
    assert text.count("<!-- bb-sync:begin -->") == 1
    assert text.count("<!-- bb-sync:end -->") == 1
    assert "## 我的笔记" in text
    assert "手动加一条。" in text
    assert "Homework 2" in text


def test_write_due_markdown_migrates_legacy_file_without_duplicates(tmp_path: Path) -> None:
    """旧版没有标记的 due.md 迁移时，只保留手写内容，不复制旧的生成行。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    path.write_text(
        "# Blackboard 待办\n\n"
        "> 更新时间：2026-10-31 09:00（本地时间）\n"
        "> 已检查 1 门课程，发现 1 项待办；按优先级和截止日期排列。\n\n"
        "## 今天（1）\n\n"
        "- [ ] **2026-10-31**（今天） — "
        "[CSC5010](https://bb.cuhk.edu.cn/webapps/blackboard/execute/launcher"
        "?type=Course&id=_1_1) — Homework 1\n\n"
        "## 我的笔记\n\n"
        "- 这条要留着。\n",
        encoding="utf-8",
    )
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", course.title, "Homework 1", date(2026, 10, 31))

    write_due_markdown(
        path, [course], [item], today=date(2026, 10, 31), generated_at=datetime(2026, 10, 31)
    )

    text = path.read_text(encoding="utf-8")
    assert text.count("## 今天（1）") == 1
    assert "## 我的笔记" in text
    assert text.count("这条要留着。") == 1
    assert "# Blackboard 待办" in text


def test_write_due_markdown_keeps_check_when_relative_text_changes(tmp_path: Path) -> None:
    """跨天后「还有 N 天」变了，勾选仍然跟得住同一条待办。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "HW5", date(2026, 11, 8))

    write_due_markdown(
        path, [course], [item], today=date(2026, 11, 1), generated_at=datetime(2026, 11, 1, 9, 0)
    )
    assert "（还有 7 天）" in path.read_text(encoding="utf-8")
    path.write_text(
        path.read_text(encoding="utf-8").replace("- [ ] ", "- [x] ", 1), encoding="utf-8"
    )

    changed = write_due_markdown(
        path, [course], [item], today=date(2026, 11, 3), generated_at=datetime(2026, 11, 3, 9, 0)
    )

    text = path.read_text(encoding="utf-8")
    assert changed is True
    assert "- [x] **2026-11-08**（还有 5 天）" in text


def test_build_due_markdown_annotates_source_conflict() -> None:
    """来源叫法对不上时，标题后标注公告里的说法，并在头部说明括号含义。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    course = Course(bb_id="_18443_1", code="DDA5002", title="DDA5002: Optimization")
    item = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA5002",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4",),
    )

    markdown = build_due_markdown(
        [course], [item], generated_at=datetime(2026, 11, 4, 21, 0), today=date(2026, 11, 4)
    )

    assert "Assignment 5（公告称 Homework assignment 4）" in markdown
    assert "括号里的「公告称 …」" in markdown


def test_build_due_markdown_omits_conflict_note_without_aliases() -> None:
    """没有分歧的日常清单不出现解释行，避免噪音。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = DueItem("_1_1", "CSC5010", "AI", "HW5", date(2026, 11, 8))

    markdown = build_due_markdown(
        [course], [item], generated_at=datetime(2026, 11, 4, 21, 0), today=date(2026, 11, 4)
    )

    assert "公告称" not in markdown
    assert "括号里的「公告称 …」" not in markdown


def test_write_due_markdown_keeps_check_when_alias_disappears(tmp_path: Path) -> None:
    """别名出现或消失不改变勾选签名：公告措辞变了，已完成状态仍要保住。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import write_due_markdown

    path = tmp_path / "due.md"
    course = Course(bb_id="_18443_1", code="DDA5002", title="DDA5002: Optimization")
    base = DueItem("_18443_1", "DDA5002", "DDA5002", "Assignment 5", date(2026, 11, 13))
    conflicted = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA5002",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4",),
    )

    write_due_markdown(
        path,
        [course],
        [conflicted],
        today=date(2026, 11, 4),
        generated_at=datetime(2026, 11, 4, 9, 0),
    )
    path.write_text(
        path.read_text(encoding="utf-8").replace("- [ ] ", "- [x] ", 1), encoding="utf-8"
    )

    changed = write_due_markdown(
        path, [course], [base], today=date(2026, 11, 4), generated_at=datetime(2026, 11, 4, 18, 0)
    )

    text = path.read_text(encoding="utf-8")
    assert changed is True
    assert "- [x] **2026-11-13**" in text
    assert "公告称" not in text


def test_conflict_note_reports_count() -> None:
    """运行汇总里要有一句分歧数量提示；没有分歧时返回 None。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import conflict_note

    plain = DueItem("_1_1", "CSC5010", "AI", "HW5", date(2026, 11, 8))
    conflicted = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4",),
    )

    assert conflict_note([plain]) is None
    assert conflict_note([plain, conflicted]) == "发现 1 处来源分歧（已在 due.md 括号中标注）"


def test_due_stats_as_dict_exposes_aliases() -> None:
    """``bb-sync due --json`` 的条目里要带别名，脚本可据此发现分歧。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem, DueStats

    item = DueItem(
        "_18443_1",
        "DDA5002",
        "DDA",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4",),
    )
    stats = DueStats(path="due.md", items=[item], courses=["DDA5002"])

    payload = stats.as_dict()
    items = payload["items"]

    assert isinstance(items, list)
    assert items[0]["aliases"] == ["Homework assignment 4"]


def test_scrape_and_write_announcements_from_global_page(tmp_path: Path) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import scrape_announcement_entries, write_announcements
    from bb_sync.core.output import Console

    class FakePage:
        def goto(self, url: str, **kwargs):
            assert "viewChoice=3" in url
            assert "course_id=" not in url
            return None

        def wait_for_selector(
            self, selector: str, timeout: int | None = None, state: str | None = None
        ) -> None:
            assert selector == "#announcementList > li"

        def wait_for_load_state(self, state: str | None = None, timeout: int | None = None) -> None:
            return None

        def wait_for_timeout(self, timeout: int) -> None:
            assert timeout <= 300

        def eval_on_selector_all(self, selector: str, script: str):
            assert selector == "#announcementList > li"
            assert "h3.item" in script
            assert ".vtbegenerated" in script
            assert "body_markdown" in script
            assert "toMarkdown" in script
            assert "posted_to" in script
            return [
                {
                    "title": "DDA5002 Tutorial 1 Recording",
                    "posted_on": "Posted on: Tuesday, September 15, 2026",
                    "body_markdown": (
                        "The recording is now available.\\n\\n"
                        "[Recording](https://example.com/recording)\\n\\n"
                        "![公告图片](https://example.com/qr.png)"
                    ),
                    "posted_by": "Posted by: Zhiqi\nPosted to: DDA5002:Optimization_L02",
                    "posted_to": "DDA5002:Optimization_L02",
                },
                {
                    "title": "Assignment 1 Released",
                    "posted_on": "Posted on: Monday, September 14, 2026",
                    "body_markdown": "Homework assignment 1 is now available.",
                    "posted_by": "Posted by: Junchi\nPosted to: DDA5002:Optimization_L02",
                    "posted_to": "DDA5002:Optimization_L02",
                },
            ]

    entries = scrape_announcement_entries(FakePage())  # type: ignore[arg-type]
    assert entries[0]["posted_to"] == "DDA5002:Optimization_L02"

    course = Course(bb_id="_18443_1", title="DDA5002:Optimization_L02")
    course_dir = tmp_path / "DDA5002_Optimization"
    count = write_announcements(
        course,
        course_dir,
        entries,
        False,
        Console(quiet=True),
    )

    markdown = (course_dir / "announcements.md").read_text(encoding="utf-8")
    assert count == 2
    assert "## DDA5002 Tutorial 1 Recording" in markdown
    assert "## Assignment 1 Released" in markdown
    assert "The recording is now available." in markdown
    assert "Homework assignment 1 is now available." in markdown
    assert "[Recording](https://example.com/recording)" in markdown
    assert "![公告图片](https://example.com/qr.png)" in markdown
    assert markdown.count("Posted by:") == 2
    assert "(无标题)" not in markdown


def test_group_announcement_entries_distributes_by_title_and_code() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import group_announcement_entries

    cross_listed = Course(
        bb_id="_18600_1", title="MDS5122:Deep Learning and Their Applications_L01"
    )
    dda = Course(bb_id="_18443_1", title="DDA5002:Optimization_L02")
    csc = Course(bb_id="_18482_1", title="CSC5010:Artificial Intelligence_L01 (2026-27 Term 1)")
    cec = Course(bb_id="_18514_1", title="CEC5010:Dialectics of Nature_L01L02L03")
    entries = [
        {
            "title": "DL",
            "posted_to": (
                "AIR5011/MDS5122:Deep Learning/Deep Learning and Their Applications "
                "(AY2026-27 Term1)"
            ),
        },
        {"title": "DDA", "posted_to": "DDA5002:Optimization_L02"},
        {"title": "CSC", "posted_to": "CSC5010:Artificial Intelligence_L01  (2026-27 Term 1)"},
        {
            "title": "DDA legacy",
            "posted_by": "Posted by: X\nPosted to: DDA5002:Optimization_L02",
        },
        {"title": "Institution", "posted_to": "Institution"},
    ]

    groups = group_announcement_entries(entries, [cross_listed, dda, csc, cec])

    assert [entry["title"] for entry in groups[cross_listed.bb_id]] == ["DL"]
    assert [entry["title"] for entry in groups[dda.bb_id]] == ["DDA", "DDA legacy"]
    assert [entry["title"] for entry in groups[csc.bb_id]] == ["CSC"]
    assert groups[cec.bb_id] == []


def test_group_announcement_entries_drops_ambiguous_course_code() -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.blackboard.scraper import group_announcement_entries

    section_a = Course(bb_id="_1_1", title="CSC5010:Artificial Intelligence_L01")
    section_b = Course(bb_id="_2_1", title="CSC5010:Artificial Intelligence_L02")
    entries = [{"title": "Ambiguous", "posted_to": "CSC5010:Artificial Intelligence"}]

    groups = group_announcement_entries(entries, [section_a, section_b])

    assert groups == {section_a.bb_id: [], section_b.bb_id: []}


def test_build_due_markdown_prioritizes_and_sorts() -> None:
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    courses = [
        Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence"),
        Course(bb_id="_2_1", title="MDS5122: Deep Learning"),
    ]
    items = [
        DueItem(
            "_2_1", "MDS5122", courses[1].title, "Assignment_1", date(2026, 10, 21), "Due 10/21/26"
        ),
        DueItem(
            "_1_1", "CSC5010", courses[0].title, "Homework 2", date(2026, 10, 10), "Due 10/10/26"
        ),
        DueItem(
            "_1_1", "CSC5010", courses[0].title, "Homework 1", date(2026, 10, 10), "Due 10/10/26"
        ),
        DueItem("_1_1", "CSC5010", courses[0].title, "Overdue", date(2026, 9, 27), "Due 09/27/26"),
        DueItem(
            "_1_1", "CSC5010", courses[0].title, "Today task", date(2026, 9, 28), "Due 09/28/26"
        ),
        DueItem("_1_1", "CSC5010", courses[0].title, "Unknown", None, ""),
    ]

    markdown = build_due_markdown(
        courses,
        items,
        generated_at=datetime(2026, 9, 28, 8, 30),
        today=date(2026, 9, 28),
    )

    assert markdown.index("## 已逾期（1）") < markdown.index("## 今天（1）")
    assert markdown.index("## 今天（1）") < markdown.index("## 之后（3）")
    assert markdown.index("## 之后（3）") < markdown.index("## 日期未知（1）")
    assert "**2026-09-27**（逾期 1 天）" in markdown
    assert "**2026-09-28**（今天）" in markdown
    assert markdown.index("Homework 1") < markdown.index("Homework 2")
    assert "Assignment\\_1" in markdown
    assert "[CSC5010](https://bb.cuhk.edu.cn/webapps/blackboard/execute/launcher" in markdown


def test_build_due_markdown_marks_announcement_quiz_and_exam() -> None:
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    courses = [Course(bb_id="_1_1", title="MDS5020:Data Mining_L01")]
    items = [
        DueItem(
            "_1_1",
            "MDS5020",
            courses[0].title,
            "In-Class Quiz-1 (Oct.13)",
            date(2026, 10, 13),
            kind="quiz",
        ),
        DueItem(
            "_1_1",
            "MDS5020",
            courses[0].title,
            "Final Exam",
            date(2026, 12, 15),
            kind="exam",
        ),
    ]

    markdown = build_due_markdown(
        courses,
        items,
        generated_at=datetime(2026, 10, 2, 8, 30),
        today=date(2026, 10, 2),
    )

    assert "其中公告里的测验 1 项、考试 1 项已一并作为待办列出。" in markdown
    assert "【测验】In-Class Quiz-1 (Oct.13)" in markdown
    assert "【考试】Final Exam" in markdown


def test_build_due_markdown_separates_past_events() -> None:
    """考完的公告事件单独成区：既不占「已逾期」，也不计进待办汇总。"""
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core.due import build_due_markdown

    courses = [Course(bb_id="_1_1", title="MDS5020:Data Mining_L01")]
    items = [
        DueItem(
            "_1_1",
            "MDS5020",
            courses[0].title,
            "In-Class Quiz-1 (Oct.13)",
            date(2026, 10, 13),
            kind="quiz",
        ),
        DueItem(
            "_1_1",
            "MDS5020",
            courses[0].title,
            "Assignment 1",
            date(2026, 10, 10),
            "Due 10/10/26",
        ),
        DueItem(
            "_1_1",
            "MDS5020",
            courses[0].title,
            "Midterm Exam",
            date(2026, 11, 17),
            kind="exam",
        ),
    ]

    markdown = build_due_markdown(
        courses,
        items,
        generated_at=datetime(2026, 10, 14, 21, 30),
        today=date(2026, 10, 14),
    )

    assert "## 已逾期（1）" in markdown
    assert "**2026-10-10**（逾期 4 天）" in markdown
    assert "## 已过期事件（1）" in markdown
    assert "**2026-10-13**（已过 1 天）" in markdown
    # 过期事件排在待办分组之后，不挤占优先级
    assert markdown.index("## 之后（1）") < markdown.index("## 已过期事件（1）")
    # 汇总只把还能行动的考试算进待办
    assert "其中公告里的考试 1 项已一并作为待办列出。" in markdown
    assert "另有 1 项公告里的测验/考试日期已过，列在最后仅供回看。" in markdown


def test_due_item_as_dict_includes_kind() -> None:
    from datetime import date

    from bb_sync.blackboard.models import DueItem

    item = DueItem(
        "_1_1",
        "MDS5020",
        "MDS5020:Data Mining_L01",
        "In-Class Quiz-1",
        date(2026, 10, 13),
        kind="quiz",
    )

    assert item.as_dict()["kind"] == "quiz"

    exam = DueItem(
        "_1_1",
        "MDS5020",
        "MDS5020:Data Mining_L01",
        "Final Exam",
        date(2026, 12, 15),
        kind="exam",
    )

    assert exam.as_dict()["kind"] == "exam"


def test_build_due_markdown_empty_writes_congratulations() -> None:
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course
    from bb_sync.core.due import build_due_markdown

    markdown = build_due_markdown(
        [Course(bb_id="_1_1", title="CSC5010")],
        [],
        generated_at=datetime(2026, 9, 28, 8, 30),
        today=date(2026, 9, 28),
    )

    assert "## Congratulations! 🎉" in markdown
    assert "当前没有待办事项" in markdown


def test_build_due_markdown_partial_failure_does_not_congratulate() -> None:
    from datetime import date, datetime

    from bb_sync.blackboard.models import Course
    from bb_sync.core.due import build_due_markdown

    markdown = build_due_markdown(
        [Course(bb_id="_1_1", title="CSC5010")],
        [],
        failed=1,
        generated_at=datetime(2026, 9, 28, 8, 30),
        today=date(2026, 9, 28),
    )

    assert "Congratulations" not in markdown
    assert "结果可能不完整" in markdown
    assert "1 门课程抓取失败" in markdown


@pytest.mark.parametrize("dry_run", [False, True])
def test_run_sync_integrates_due_markdown(monkeypatch, tmp_path: Path, dry_run: bool) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    class Dummy:
        browser = None
        request = None

        def close(self) -> None:
            pass

    class FakePlaywrightContext:
        def __enter__(self):
            return object()

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    monkeypatch.setattr(service.launcher, "ensure_browser", lambda *args, **kwargs: object())
    monkeypatch.setattr(
        service.launcher,
        "connect",
        lambda *args, **kwargs: contextlib.nullcontext((Dummy(), Dummy(), object())),
    )
    monkeypatch.setattr(service, "sync_playwright", lambda: FakePlaywrightContext())
    monkeypatch.setattr(service, "ensure_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "sync_course", lambda *args, **kwargs: None)
    monkeypatch.setattr(service.scraper, "scrape_courses", lambda page, include, console: [course])
    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda page, course, console: [])
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", lambda page: [])

    options = service.SyncOptions(
        settings=Settings(root=str(tmp_path), announcements=False),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
        dry_run=dry_run,
    )
    service.run_sync(options)

    due_file = tmp_path / "due.md"
    assert due_file.exists() is (not dry_run)
    if not dry_run:
        assert "## Congratulations! 🎉" in due_file.read_text(encoding="utf-8")


def test_run_sync_fetches_announcements_once_and_distributes(monkeypatch, tmp_path: Path) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    class Dummy:
        browser = None
        request = None

        def close(self) -> None:
            pass

    class FakePlaywrightContext:
        def __enter__(self):
            return object()

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    course_a = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    course_b = Course(bb_id="_2_1", title="DDA5002:Optimization_L02")
    fetch_calls: list[object] = []

    def fake_entries(page):
        fetch_calls.append(page)
        return [
            {"title": "A", "posted_to": "CSC5010: Artificial Intelligence"},
            {"title": "B", "posted_to": "DDA5002:Optimization_L02"},
        ]

    seen: dict[str, list[str]] = {}

    def fake_sync_course(page, course, course_dir, options, stats, downloads, announcements=None):
        seen[course.bb_id] = [entry["title"] for entry in announcements or []]

    monkeypatch.setattr(service.launcher, "ensure_browser", lambda *args, **kwargs: object())
    monkeypatch.setattr(
        service.launcher,
        "connect",
        lambda *args, **kwargs: contextlib.nullcontext((Dummy(), Dummy(), object())),
    )
    monkeypatch.setattr(service, "sync_playwright", lambda: FakePlaywrightContext())
    monkeypatch.setattr(service, "ensure_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "sync_course", fake_sync_course)
    monkeypatch.setattr(
        service.scraper, "scrape_courses", lambda page, include, console: [course_a, course_b]
    )
    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda page, course, console: [])
    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", fake_entries)

    options = service.SyncOptions(
        settings=Settings(root=str(tmp_path), announcements=True),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
    )
    service.run_sync(options)

    assert len(fetch_calls) == 1
    assert seen == {course_a.bb_id: ["A"], course_b.bb_id: ["B"]}


def test_scan_due_items_merges_quiz_and_tracks_failures(monkeypatch) -> None:
    from datetime import date

    from bb_sync.blackboard.models import Course, DueItem
    from bb_sync.core import service
    from bb_sync.core.output import Console

    course_a = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    course_b = Course(bb_id="_2_1", title="MDS5020:Data Mining_L01")
    course_c = Course(bb_id="_3_1", title="DDA5002:Optimization_L02")
    homework = DueItem("_1_1", "CSC5010", course_a.title, "Homework 1", date(2026, 10, 10))
    quiz = DueItem(
        "_2_1",
        "MDS5020",
        course_b.title,
        "In-Class Quiz-1 (Oct.13)",
        date(2026, 10, 13),
        kind="quiz",
    )

    def fake_due(page, course, console):
        if course is not course_a:
            raise RuntimeError("主页超时")
        return [homework]

    def fake_parse(entries, course):
        if course is course_c:
            raise RuntimeError("公告解析失败")
        return [quiz] if course is course_b else []

    announcements = {
        course_a.bb_id: [],
        course_b.bb_id: [{"quiz": "entry"}],
        course_c.bb_id: [],
    }
    monkeypatch.setattr(service.scraper, "scrape_due_items", fake_due)
    monkeypatch.setattr(service.scraper, "parse_announcement_due_items", fake_parse)

    scan = service._scan_due_items(
        None, [course_a, course_b, course_c], Console(quiet=True), announcements
    )

    assert [item.title for item in scan.items] == ["Homework 1", "In-Class Quiz-1 (Oct.13)"]
    assert scan.todo_failed == 2
    assert scan.announcement_failed == 1
    assert scan.both_failed == 1
    assert scan.incomplete == 2


def test_scan_due_items_global_announcement_failure_marks_all_courses(monkeypatch) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    courses = [
        Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence"),
        Course(bb_id="_2_1", title="MDS5020:Data Mining_L01"),
    ]
    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda page, course, console: [])

    scan = service._scan_due_items(None, courses, Console(quiet=True), None)

    assert scan.todo_failed == 0
    assert scan.announcement_failed == len(courses)
    assert scan.both_failed == 0
    assert scan.incomplete == len(courses)


def test_load_announcements_groups_entries_once(monkeypatch) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    calls: list[object] = []

    def fake_entries(page):
        calls.append(page)
        return [{"title": "A", "posted_to": "CSC5010: Artificial Intelligence"}]

    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", fake_entries)
    course_a = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    course_b = Course(bb_id="_2_1", title="MDS5020:Data Mining_L01")

    groups = service._load_announcements(object(), [course_a, course_b], Console(quiet=True))

    assert len(calls) == 1
    assert groups is not None
    assert [entry["title"] for entry in groups[course_a.bb_id]] == ["A"]
    assert groups[course_b.bb_id] == []


def test_load_announcements_failure_returns_none(monkeypatch) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    def fake_entries(page):
        raise RuntimeError("公告超时")

    monkeypatch.setattr(service.scraper, "scrape_announcement_entries", fake_entries)
    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")

    assert service._load_announcements(None, [course], Console(quiet=True)) is None


class _RecordingConsole:
    """记录诊断输出的假 Console：``line`` 的片段按文本拼回整行。"""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.rules: list[str] = []

    def log(self, message: str = "", **kwargs: object) -> None:
        self.messages.append(message)

    def line(self, *segments: tuple[str, str]) -> None:
        self.messages.append("".join(chunk for chunk, _style in segments))

    def rule(self, title: str = "") -> None:
        self.rules.append(title)


def test_print_due_details_one_item_per_line() -> None:
    from datetime import date
    from typing import cast

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core import service
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    service._print_due_details(
        console,
        [
            DueItem("_1_1", "CSC5010", "AI", "Homework 1", date(2026, 10, 10)),
            DueItem("_2_1", "MDS5122", "DL", "Reading", None),
            DueItem("_3_1", "MDS5020", "DM", "Quiz 1", date(2026, 10, 13), kind="quiz"),
            DueItem("_4_1", "CSC5010", "AI", "Final Exam", date(2026, 12, 15), kind="exam"),
            DueItem(
                "_5_1",
                "DDA5002",
                "DDA",
                "Assignment 5",
                date(2026, 11, 13),
                aliases=("Homework assignment 4",),
            ),
        ],
        today=date(2026, 10, 14),
    )

    # 只有已经过去的条目带状态：逾期的是「还没交」，考完的是「已经考过」。
    # 明细行也要带上来源分歧，终端里就能看出教务的编号与公告对不上。
    assert fake.rules == ["待办明细"]
    assert fake.messages == [
        "[due] 2026-10-10（逾期 4 天） | CSC5010 | Homework 1",
        "[due] 日期未知 | MDS5122 | Reading",
        "[due] 2026-10-13（已过 1 天） | MDS5020 | 【测验】Quiz 1",
        "[due] 2026-12-15 | CSC5010 | 【考试】Final Exam",
        "[due] 2026-11-13 | DDA5002 | Assignment 5（公告称 Homework assignment 4）",
    ]


def test_display_title_joins_multiple_aliases() -> None:
    """同一件事有多个公告叫法时用顿号连起来，与 due.md 渲染保持一致。"""
    from datetime import date

    from bb_sync.blackboard.models import DueItem
    from bb_sync.core.due import display_title

    plain = DueItem("_1_1", "CSC5010", "AI", "HW5", date(2026, 11, 8))
    conflicted = DueItem(
        "_1_1",
        "DDA5002",
        "DDA",
        "Assignment 5",
        date(2026, 11, 13),
        aliases=("Homework assignment 4", "HW4"),
    )

    assert display_title(plain) == "HW5"
    assert display_title(conflicted) == "Assignment 5（公告称 Homework assignment 4、HW4）"


def test_sync_course_records_new_files_with_course_and_category(
    monkeypatch, tmp_path: Path
) -> None:
    """新落盘的文件要连同课程、类别、相对路径一起记入明细。"""
    from bb_sync.blackboard.models import Course, FileItem, SyncStats
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    course.slug = "CSC5010_AI"
    item = FileItem(name="Homework 1", url="https://bb/bbcswebdav/hw1", category="assignments")

    monkeypatch.setattr(
        service.scraper, "collect_menu_links", lambda page, course: [("https://bb/area", "内容")]
    )
    monkeypatch.setattr(service.scraper, "find_files", lambda *args, **kwargs: [item])

    class FakeDownloads:
        def download_item(self, item, course_dir, dry_run, index):
            return ("downloaded", "Homework 1.pdf")

    stats = SyncStats()
    options = service.SyncOptions(
        settings=Settings(root=str(tmp_path), announcements=False),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
    )
    course_dir = tmp_path / "CSC5010_AI"
    service.sync_course(None, course, course_dir, options, stats, FakeDownloads())  # type: ignore[arg-type]

    assert stats.downloaded == 1
    saved = stats.files[0]
    assert saved.course == "CSC5010"
    assert saved.category == "assignments"
    # 作业按 hwN 归档，明细里给的是相对课程目录的路径
    assert saved.name == "assignments/hw1/Homework 1.pdf"
    assert Path(saved.path) == course_dir / "assignments" / "hw1" / "Homework 1.pdf"


def test_sync_course_prefers_specific_category_for_duplicate_names(
    monkeypatch, tmp_path: Path
) -> None:
    """同名文件同时挂在 lectures 与 assignments 内容区时先处理 assignments。"""
    from bb_sync.blackboard.models import Course, FileItem, SyncStats
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    lecture = FileItem(name="Project.zip", url="https://bb/lectures/project", category="lectures")
    assignment = FileItem(
        name="Project.zip", url="https://bb/assignments/project", category="assignments"
    )
    seen: list[tuple[str, str]] = []

    class FakeDownloads:
        def download_item(self, item, course_dir, dry_run, index):
            seen.append((item.category, item.url))
            return ("downloaded", "Project.zip")

    monkeypatch.setattr(
        service.scraper, "collect_menu_links", lambda page, course: [("https://bb/area", "内容")]
    )
    monkeypatch.setattr(
        service.scraper, "find_files", lambda *args, **kwargs: [lecture, assignment]
    )
    service.sync_course(
        None,
        course,
        tmp_path / "CSC5010_AI",
        service.SyncOptions(
            settings=Settings(root=str(tmp_path), announcements=False),
            config_path=tmp_path / "config.yaml",
            root=tmp_path,
            console=Console(quiet=True),
        ),
        SyncStats(),
        FakeDownloads(),  # type: ignore[arg-type]
    )

    assert seen == [("assignments", assignment.url), ("lectures", lecture.url)]


def test_saved_files_are_not_recorded_when_skipped(monkeypatch, tmp_path: Path) -> None:
    """已存在 / dry-run 的文件不算「新下载」，不进明细。"""
    from bb_sync.blackboard.models import Course, FileItem, SyncStats
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = FileItem(name="Lec 1.pdf", url="https://bb/bbcswebdav/lec1", category="lectures")
    monkeypatch.setattr(
        service.scraper, "collect_menu_links", lambda page, course: [("https://bb/area", "内容")]
    )
    monkeypatch.setattr(service.scraper, "find_files", lambda *args, **kwargs: [item])

    class FakeDownloads:
        def download_item(self, item, course_dir, dry_run, index):
            return ("exists", "lectures/Lec 1.pdf")

    stats = SyncStats()
    options = service.SyncOptions(
        settings=Settings(root=str(tmp_path), announcements=False),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
    )
    service.sync_course(None, course, tmp_path / "c", options, stats, FakeDownloads())  # type: ignore[arg-type]

    assert stats.exists == 1
    assert stats.files == []


def test_print_saved_files_one_item_per_line() -> None:
    from typing import cast

    from bb_sync.blackboard.models import SavedFile
    from bb_sync.core import service
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    service._print_saved_files(
        console,
        [
            SavedFile(
                "CSC5010", "lectures", "lectures/Lec 5.pdf", "C:/courses/CSC5010/lectures/Lec 5.pdf"
            ),
            SavedFile(
                "MDS5020",
                "assignments",
                "assignments/hw2/report.pdf",
                "C:/courses/MDS5020/assignments/hw2/report.pdf",
            ),
        ],
    )

    assert fake.rules == ["新下载明细"]
    assert fake.messages == [
        "[new] CSC5010 | lectures/Lec 5.pdf",
        "[new] MDS5020 | assignments/hw2/report.pdf",
    ]


def test_print_saved_files_skips_empty_section() -> None:
    from typing import cast

    from bb_sync.core import service
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    service._print_saved_files(console, [])

    # 没有新文件时不打标题，避免空区块
    assert fake.rules == []
    assert fake.messages == []


def test_sync_stats_as_dict_carries_new_files() -> None:
    from bb_sync.blackboard.models import SavedFile, SyncStats

    stats = SyncStats(downloaded=1)
    stats.files.append(
        SavedFile(
            "CSC5010", "lectures", "lectures/Lec 1.pdf", "C:/courses/CSC5010/lectures/Lec 1.pdf"
        )
    )

    payload = stats.as_dict()

    assert payload["downloaded"] == 1
    assert payload["files"] == [
        {
            "course": "CSC5010",
            "category": "lectures",
            "name": "lectures/Lec 1.pdf",
            "path": "C:/courses/CSC5010/lectures/Lec 1.pdf",
        }
    ]


def test_console_line_writes_to_stderr_without_ansi_when_not_tty(capsys) -> None:
    """带样式的诊断行只走 stderr；非 TTY（测试 / 管道）下不发转义序列。"""
    from bb_sync.core.output import Console

    Console().line(("课程 ", ""), ("CSC5010", "cyan"))
    out, err = capsys.readouterr()
    assert out == ""
    assert "课程 CSC5010" in err
    assert "" not in err

    Console(quiet=True).line(("课程 ", ""), ("CSC5010", "cyan"))
    out, err = capsys.readouterr()
    assert (out, err) == ("", "")


def test_print_due_details_empty_writes_congratulations() -> None:
    from typing import cast

    from bb_sync.core import service
    from bb_sync.core.output import Console

    fake = _RecordingConsole()
    console = cast(Console, fake)
    service._print_due_details(console, [])

    # 没有待办时不打印空的明细标题
    assert fake.rules == []
    assert fake.messages == ["[due] Congratulations! 没有待办。"]


# ---------------------------------------------------------------- 下载推断


def test_sniff_ext_pdf() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b"%PDF-1.7 ...") == ".pdf"


def test_sniff_ext_zip_and_office() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b"PK\x03\x04rest") == ".zip"
    assert sniff_ext(b"\xd0\xcf\x11\xe0\xa1\xb1") == ".doc"


def test_sniff_ext_notebook_vs_json() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b'{"cells": [], "nbformat": 4}') == ".ipynb"
    assert sniff_ext(b'{"key": "value"}') == ".json"


def test_sniff_ext_gzip_and_unknown() -> None:
    from bb_sync.blackboard.downloader import sniff_ext

    assert sniff_ext(b"\x1f\x8b\x08") == ".gz"
    assert sniff_ext(b"\x00\x01\x02\x03") is None


def test_hw_num_extracts_number() -> None:
    from bb_sync.blackboard.downloader import HW_NUM

    m = HW_NUM.search("Homework 3.pdf")
    assert m is not None and m.group(1) == "3"
    m = HW_NUM.search("hw12 solution")
    assert m is not None and m.group(1) == "12"
    m = HW_NUM.search("DDA5002HW1_Fall26.pdf")
    assert m is not None and m.group(1) == "1"
    m = HW_NUM.search("ProblemSet3.pdf")
    assert m is not None and m.group(1) == "3"
    m = HW_NUM.search("作业2.pdf")
    assert m is not None and m.group(1) == "2"
    assert HW_NUM.search("lecture 1") is None
    # set 出现在单词内部（dataset / reset / subset）不是题号
    assert HW_NUM.search("dataset1.csv") is None
    assert HW_NUM.search("reset2.pdf") is None
    assert HW_NUM.search("subset3.zip") is None


def test_build_index_maps_names_and_sizes(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import SIZE_DEDUP_THRESHOLD, build_index

    (tmp_path / "a.pdf").write_bytes(b"x" * 10)
    big = tmp_path / "big.bin"
    big.write_bytes(b"y" * (SIZE_DEDUP_THRESHOLD + 1))

    index = build_index(tmp_path)
    assert "a.pdf" in index
    assert f"__size__{SIZE_DEDUP_THRESHOLD + 1}.bin" in index
    # 小文件不进体积索引
    assert "__size__10.pdf" not in index


def test_build_index_missing_dir_is_empty(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import build_index

    assert build_index(tmp_path / "nope") == {}


def test_build_index_preserves_rglob_order_for_duplicate_names(tmp_path: Path) -> None:
    """同名文件跨目录时仍按原先 rglob 顺序先到先得，避免索引指向悄然改变。"""
    from bb_sync.blackboard.downloader import build_index

    (tmp_path / "a" / "sub").mkdir(parents=True)
    (tmp_path / "b").mkdir()
    (tmp_path / "dup.txt").write_text("root")
    (tmp_path / "a" / "sub" / "dup.txt").write_text("deep")
    (tmp_path / "b" / "dup.txt").write_text("shallow")

    index = build_index(tmp_path)
    expected = next(
        path for path in tmp_path.rglob("*") if path.is_file() and path.name == "dup.txt"
    )
    assert index["dup.txt"] == expected


def test_build_index_prunes_git_and_venv_dirs(tmp_path: Path) -> None:
    """遍历层剪枝 .git/.venv，但保留其他目录（如 .claude）的原有索引语义。"""
    from bb_sync.blackboard.downloader import build_index

    (tmp_path / "lectures").mkdir()
    (tmp_path / "lectures" / "ok.pdf").write_bytes(b"x")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "keep.pdf").write_bytes(b"k")
    for dirname in (".git", ".venv"):
        ignored = tmp_path / dirname
        ignored.mkdir()
        (ignored / "ignored.pdf").write_bytes(b"y")
    nested = tmp_path / "lectures" / ".venv"
    nested.mkdir()
    (nested / "nested.pdf").write_bytes(b"z")

    index = build_index(tmp_path)

    assert index["ok.pdf"] == tmp_path / "lectures" / "ok.pdf"
    assert index["keep.pdf"] == tmp_path / ".claude" / "keep.pdf"
    assert "ignored.pdf" not in index
    assert "nested.pdf" not in index


# ---------------------------------------------------------------- creds


def test_mask_keeps_tail() -> None:
    from bb_sync.creds import mask

    assert mask("1234567890", tail=4) == "******7890"
    assert mask("abcd", tail=4) == "****"
    assert mask("") == ""


def test_credentials_ok_requires_both_fields() -> None:
    from bb_sync.creds import Credentials

    assert Credentials("id", "pw", "keyring").ok is True
    assert Credentials("id", "", "keyring").ok is False
    assert Credentials("", "pw", "keyring").ok is False


def test_save_load_delete_credentials_roundtrip() -> None:
    """配合 conftest 的内存钥匙串，验证存取删全链路。"""
    from bb_sync.creds import delete_credentials, load_credentials, save_credentials

    save_credentials("2023001", "secret")
    creds = load_credentials()
    assert (creds.student_id, creds.password, creds.source) == ("2023001", "secret", "keyring")
    assert creds.ok

    assert delete_credentials() is True
    assert load_credentials().ok is False
    assert delete_credentials() is False


def test_load_credentials_handles_corrupt_blob(monkeypatch) -> None:

    from bb_sync.creds import load_credentials

    monkeypatch.setattr("keyring.get_password", lambda s, a: "not-json")
    assert load_credentials().ok is False


def test_load_credentials_handles_keyring_error(monkeypatch) -> None:
    import keyring.errors

    from bb_sync.creds import load_credentials

    def boom(service: str, account: str):
        raise keyring.errors.KeyringError("no backend")

    monkeypatch.setattr("keyring.get_password", boom)
    assert load_credentials().ok is False


def test_service_import_does_not_load_keyring(tmp_path: Path) -> None:
    """run 的导入链（service → login → creds）不应在已登录时加载 keyring。"""
    import os
    import subprocess
    import sys

    src = Path(__file__).resolve().parents[1] / "src"
    code = "import sys; import bb_sync.core.service; print('keyring' in sys.modules)"
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(src) + (os.pathsep + existing if existing else "")
    env["BB_SYNC_HOME"] = str(tmp_path / ".bb-sync")
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


# ---------------------------------------------------------------- 版本更新检查


def test_update_version_comparison() -> None:
    from bb_sync.core.update import is_outdated

    assert is_outdated("1.0.2", "1.1.0") is True
    assert is_outdated("v1.0.2", "1.0.2") is False
    assert is_outdated("1.0", "1.0.0") is False
    assert is_outdated("2.0.0", "1.9.9") is False
    assert is_outdated("not-a-version", "1.0.0") is False


def test_fetch_latest_release_parses_github_payload(monkeypatch) -> None:
    import io
    import json

    from bb_sync.core import update

    def fake_urlopen(req, timeout: float) -> io.BytesIO:
        assert req.full_url == update.RELEASES_API
        assert timeout == 1.5
        return io.BytesIO(
            json.dumps({"tag_name": "v2.0.0", "html_url": "https://example.test/v2.0.0"}).encode(
                "utf-8"
            )
        )

    monkeypatch.setattr(update.request, "urlopen", fake_urlopen)

    assert update.fetch_latest_release(timeout=1.5) == update.ReleaseInfo(
        version="2.0.0",
        tag="v2.0.0",
        url="https://example.test/v2.0.0",
    )


def test_update_check_uses_fresh_cache(monkeypatch) -> None:
    from bb_sync.core import update

    monkeypatch.delenv(update.DISABLE_ENV, raising=False)
    calls: list[float] = []

    def fake_fetch(timeout: float) -> update.ReleaseInfo:
        calls.append(timeout)
        return update.ReleaseInfo("1.1.0", "v1.1.0", "https://example.test/v1.1.0")

    monkeypatch.setattr(update, "fetch_latest_release", fake_fetch)

    first = update.check_for_update(current="1.0.0", now=1000.0)
    second = update.check_for_update(current="1.0.0", now=1001.0)

    assert first is not None and first.latest == "1.1.0"
    assert second is not None and second.latest == "1.1.0"
    assert len(calls) == 1, "缓存有效期内不应重复访问 GitHub"


def test_update_check_caches_failure(monkeypatch) -> None:
    from bb_sync.core import update

    monkeypatch.delenv(update.DISABLE_ENV, raising=False)
    calls: list[float] = []

    def fake_fetch(timeout: float) -> None:
        calls.append(timeout)
        return None

    monkeypatch.setattr(update, "fetch_latest_release", fake_fetch)

    assert update.check_for_update(current="1.0.0", now=2000.0) is None
    assert update.check_for_update(current="1.0.0", now=2001.0) is None
    assert len(calls) == 1, "检查失败也应缓存，避免离线时反复等待超时"


def test_update_check_can_use_stale_cache_when_offline(monkeypatch) -> None:
    from bb_sync.core import update

    monkeypatch.delenv(update.DISABLE_ENV, raising=False)
    calls: list[float] = []

    def fake_fetch(timeout: float) -> update.ReleaseInfo | None:
        calls.append(timeout)
        if len(calls) == 1:
            return update.ReleaseInfo("1.1.0", "v1.1.0", "https://example.test/v1.1.0")
        return None

    monkeypatch.setattr(update, "fetch_latest_release", fake_fetch)

    assert update.check_for_update(current="1.0.0", now=3000.0) is not None
    stale = update.check_for_update(
        current="1.0.0",
        now=3000.0 + update.CACHE_TTL_SECONDS + 1,
    )
    assert stale is not None and stale.latest == "1.1.0"
    assert len(calls) == 2


def test_update_check_respects_disable_env(monkeypatch) -> None:
    from bb_sync.core import update

    monkeypatch.setenv(update.DISABLE_ENV, "1")
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda timeout: pytest.fail("关闭更新检查后不应访问网络"),
    )

    assert update.check_for_update(current="1.0.0", now=4000.0) is None


# ---------------------------------------------------------------- 异常与退出码


def test_bb_sync_error_carries_message_and_hint() -> None:
    err = ConfigError("出错了", "试试这样")
    assert err.message == "出错了"
    assert err.hint == "试试这样"
    assert str(err) == "出错了"


def test_exit_code_for_maps_known_types() -> None:
    assert exit_code_for(UsageError("")) == ExitCode.USAGE_ERROR
    assert exit_code_for(AuthError("")) == ExitCode.AUTH_ERROR
    assert exit_code_for(ConfigError("")) == ExitCode.CONFIG_ERROR
    assert exit_code_for(NetworkError("")) == ExitCode.NETWORK_ERROR
    assert exit_code_for(NotFoundError("")) == ExitCode.NOT_FOUND
    assert exit_code_for(EnvironmentError_("")) == ExitCode.ENVIRONMENT_ERROR


def test_exit_code_for_generic_and_interrupt() -> None:
    assert exit_code_for(ValueError("x")) == ExitCode.GENERAL_ERROR
    assert exit_code_for(KeyboardInterrupt()) == ExitCode.INTERRUPTED


def test_all_errors_share_base_and_unique_codes() -> None:
    from bb_sync.core.errors import __all__ as _exported  # noqa: F401

    classes = [UsageError, ConfigError, AuthError, NetworkError, NotFoundError, EnvironmentError_]
    for cls in classes:
        assert issubclass(cls, BbSyncError)
    codes = [int(c("").exit_code) for c in classes]
    assert len(set(codes)) == len(codes), "各异常类型的退出码必须互不相同"


# ---------------------------------------------------------------- 下载（浏览器原生）


class _FakeAPIResponse:
    """Playwright ``APIResponse`` 替身：只需 headers / status / body。"""

    def __init__(
        self, *, body: bytes = b"", headers: dict | None = None, status: int = 200
    ) -> None:
        self._body = body
        self.headers = headers or {}
        self.status = status

    def body(self) -> bytes:
        return self._body


class _FakeRequestContext:
    """Playwright ``APIRequestContext`` 替身：分别配置 HEAD 与 GET 的行为。"""

    def __init__(self, *, head=None, get=None) -> None:
        self._head = head
        self._get = get
        self.calls: list[tuple] = []

    def fetch(self, url: str, method: str = "GET", timeout=None, **kwargs):
        self.calls.append(("fetch", method))
        if isinstance(self._head, Exception):
            raise self._head
        if self._head is None:
            raise RuntimeError("HEAD 不可用")
        return self._head

    def get(self, url: str, timeout=None, headers=None, **kwargs):
        self.calls.append(("get", headers))
        if isinstance(self._get, Exception):
            raise self._get
        if self._get is None:
            raise RuntimeError("GET 不可用")
        return self._get


class _FakeDownload:
    """Playwright ``Download`` 替身：save_as 直接写字节。"""

    def __init__(self, body: bytes, *, failure: str | None = None) -> None:
        self._body = body
        self._failure = failure

    def save_as(self, path: str) -> None:
        Path(path).write_bytes(self._body)

    def failure(self) -> str | None:
        return self._failure


class _FakeDownloadInfo:
    def __init__(self, download) -> None:
        self.value = download


class _ExpectDownload:
    """``page.expect_download(...)`` 返回的上下文管理器替身。"""

    def __init__(self, download) -> None:
        self._download = download

    def __enter__(self) -> _FakeDownloadInfo:
        return _FakeDownloadInfo(self._download)

    def __exit__(self, *exc_info) -> bool:
        return False


class _FakePage:
    """只需要 expect_download / evaluate 两个接口的假 Page。"""

    def __init__(self, *, download=None, error: Exception | None = None) -> None:
        self._download = download
        self._error = error
        self.expect_calls = 0
        self.evaluated: list[str | None] = []

    def expect_download(self, timeout=None):
        self.expect_calls += 1
        if self._error is not None:
            raise self._error
        return _ExpectDownload(self._download)

    def evaluate(self, script: str, arg: str | None = None):
        self.evaluated.append(arg)
        return None


def _file_item(
    name: str,
    *,
    category: str = "lectures",
    url: str = "https://bb.cuhk.edu.cn/bbcswebdav/f",
):
    from bb_sync.blackboard.models import FileItem

    return FileItem(name=name, url=url, category=category)


def _head_response(size: int | None, *, disposition: str | None = None) -> _FakeAPIResponse:
    headers: dict[str, str] = {}
    if size is not None:
        headers["content-length"] = str(size)
    if disposition is not None:
        headers["content-disposition"] = disposition
    return _FakeAPIResponse(headers=headers)


def test_build_index_ignores_part_files(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import build_index

    (tmp_path / "done.pdf").write_bytes(b"x")
    (tmp_path / "half.pdf.part").write_bytes(b"y" * 60_000)

    index = build_index(tmp_path)

    assert "done.pdf" in index
    assert not any(path.name.endswith(".part") for path in index.values())


def test_download_skips_existing_without_fetching_body(tmp_path: Path) -> None:
    """已验证过的版本未变化时，下一轮只做 HEAD 就跳过。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\nverified lecture\n"
    head = _head_response(len(body))
    head.headers["etag"] = '"version-1"'
    request = _FakeRequestContext(head=head)
    first_page = _FakePage(download=_FakeDownload(body))
    first_session = DownloadSession(first_page, request)
    first_status, _ = first_session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)
    assert first_status == "downloaded"
    request.calls.clear()

    page = _FakePage(download=_FakeDownload(b"should-not-be-used"))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)

    assert (status, name) == ("exists", "Topic1.pdf")
    assert page.expect_calls == 0
    assert page.evaluated == []
    assert [call[0] for call in request.calls] == ["fetch"]


def test_download_adopts_existing_same_content_file(tmp_path: Path) -> None:
    """没有版本记录的既有文件，内容与远端一致时接管并写入版本记录。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\nsame content\n"
    target = tmp_path / "lectures" / "Topic1.pdf"
    target.parent.mkdir()
    target.write_bytes(body)
    head = _head_response(len(body))
    head.headers["etag"] = '"v1"'
    get = _FakeAPIResponse(headers={"etag": '"v1"'})
    request = _FakeRequestContext(head=head, get=get)
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)

    assert (status, name) == ("exists", "Topic1.pdf")
    assert target.read_bytes() == body
    assert page.expect_calls == 1
    request.calls.clear()
    page2 = _FakePage(download=_FakeDownload(b"unused"))
    status2, name2 = DownloadSession(page2, request).download_item(
        _file_item("Topic1.pdf"), tmp_path, dry_run=False
    )
    assert (status2, name2) == ("exists", "Topic1.pdf")
    assert page2.expect_calls == 0
    assert [call[0] for call in request.calls] == ["fetch"]


@pytest.mark.parametrize("use_index", [False, True])
def test_download_replaces_changed_same_name_file(tmp_path: Path, use_index: bool) -> None:
    """老师用同名文件更新课件时，完整下载新版本后才替换本地旧文件。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"%PDF-1.7\nold lecture\n"
    new_body = b"%PDF-1.7\nexpanded lecture\n" + b"new page\n" * 80
    old_head = _head_response(len(old_body))
    old_head.headers["etag"] = '"v1"'
    first_session = DownloadSession(
        _FakePage(download=_FakeDownload(old_body)), _FakeRequestContext(head=old_head)
    )
    first_status, _ = first_session.download_item(
        _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False
    )
    assert first_status == "downloaded"
    target = tmp_path / "lectures" / "TOPIC 10.pdf"
    index = build_index(tmp_path) if use_index else None

    class ReplacementDownload(_FakeDownload):
        def save_as(self, path: str) -> None:
            assert target.read_bytes() == old_body
            super().save_as(path)
            assert target.read_bytes() == old_body

    new_head = _head_response(len(new_body))
    new_head.headers["etag"] = '"v2"'
    request = _FakeRequestContext(head=new_head)
    page = _FakePage(download=ReplacementDownload(new_body))
    session = DownloadSession(page, request)

    status, _ = session.download_item(
        _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False, index=index
    )

    assert status == "downloaded"
    assert target.read_bytes() == new_body
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.parametrize(
    ("validator", "old_value", "new_value"),
    [
        ("etag", '"version-1"', '"version-2"'),
        (
            "last-modified",
            "Mon, 30 Nov 2026 08:00:00 GMT",
            "Fri, 04 Dec 2026 08:00:00 GMT",
        ),
    ],
)
def test_download_replaces_same_size_file_when_validator_changes(
    tmp_path: Path, validator: str, old_value: str, new_value: str
) -> None:
    """远端版本标识变化时，即使文件大小相同也更新到新内容。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"%PDF-1.7\nlecture version A\n"
    new_body = b"%PDF-1.7\nlecture version B\n"
    first_head = _head_response(len(old_body))
    first_head.headers[validator] = old_value
    first_session = DownloadSession(
        _FakePage(download=_FakeDownload(old_body)), _FakeRequestContext(head=first_head)
    )
    first_session.download_item(_file_item("TOPIC 10.pdf"), tmp_path, dry_run=False)
    updated_head = _head_response(len(new_body))
    updated_head.headers[validator] = new_value
    updated_session = DownloadSession(
        _FakePage(download=_FakeDownload(new_body)), _FakeRequestContext(head=updated_head)
    )

    status, _ = updated_session.download_item(
        _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False, index=build_index(tmp_path)
    )

    assert status == "downloaded"
    assert (tmp_path / "lectures" / "TOPIC 10.pdf").read_bytes() == new_body


def test_download_preserves_unrecorded_existing_file(tmp_path: Path) -> None:
    """升级前没有版本记录的同名文件内容不同时，保留原文件并另存远端版本。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    old_body = b"%PDF-1.7\nlecture version A\n"
    new_body = b"%PDF-1.7\nlecture version B\n"
    target = tmp_path / "lectures" / "TOPIC 10.pdf"
    target.parent.mkdir()
    target.write_bytes(old_body)
    head = _head_response(len(new_body))
    head.headers["etag"] = '"current-version"'
    page = _FakePage(download=_FakeDownload(new_body))
    session = DownloadSession(page, _FakeRequestContext(head=head))

    status, name = session.download_item(
        _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False, index=build_index(tmp_path)
    )

    assert status == "downloaded"
    assert name != "TOPIC 10.pdf"
    assert target.read_bytes() == old_body
    assert (tmp_path / "lectures" / name).read_bytes() == new_body


def test_download_failed_same_name_update_preserves_old_file(tmp_path: Path) -> None:
    """同名课件的新版本未下载完整时，保留旧文件并允许下一轮重试。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index
    from bb_sync.core.errors import NetworkError

    old_body = b"%PDF-1.7\nold lecture\n"
    new_body = b"%PDF-1.7\nexpanded lecture\n" + b"new page\n" * 80
    target = tmp_path / "lectures" / "TOPIC 10.pdf"
    target.parent.mkdir()
    target.write_bytes(old_body)
    request = _FakeRequestContext(head=_head_response(len(new_body)))
    page = _FakePage(download=_FakeDownload(new_body[:30]))
    session = DownloadSession(page, request)

    with pytest.raises(NetworkError):
        session.download_item(
            _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False, index=build_index(tmp_path)
        )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.parametrize(
    ("status_code", "content_type", "body"),
    [
        (404, "application/pdf", b"%PDF-1.7\nmissing remote file\n"),
        (200, "text/html", b"<!doctype html><html>Login required</html>"),
        (200, "text/html", b"\xef\xbb\xbf<!doctype html><html>Login required</html>"),
    ],
)
def test_download_failed_update_response_preserves_old_file(
    tmp_path: Path, status_code: int, content_type: str, body: bytes
) -> None:
    """错误响应或登录网页不能覆盖已有的课件。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index
    from bb_sync.core.errors import NetworkError

    old_body = b"%PDF-1.7\nold lecture\n"
    target = tmp_path / "lectures" / "TOPIC 10.pdf"
    target.parent.mkdir()
    target.write_bytes(old_body)
    request = _FakeRequestContext(
        head=_head_response(len(body)),
        get=_FakeAPIResponse(status=status_code, headers={"content-type": content_type}, body=body),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)

    with pytest.raises(NetworkError):
        session.download_item(
            _file_item("TOPIC 10.pdf"), tmp_path, dry_run=False, index=build_index(tmp_path)
        )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))


def test_download_login_html_preserves_extensionless_file(tmp_path: Path) -> None:
    """HEAD 失效且附件没有扩展名时，登录网页也不能替换已有二进制文件。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index
    from bb_sync.core.errors import NetworkError

    old_body = b"Rar!\x1a\x07\x01\x00old archive"
    target = tmp_path / "lectures" / "Supplementary File"
    target.parent.mkdir()
    target.write_bytes(old_body)
    request = _FakeRequestContext(
        head=_FakeAPIResponse(status=401),
        get=_FakeAPIResponse(
            status=200,
            headers={"content-type": "text/html"},
            body=b"<!doctype html><html>Login required</html>",
        ),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)

    with pytest.raises(NetworkError):
        session.download_item(
            _file_item("Supplementary File"),
            tmp_path,
            dry_run=False,
            index=build_index(tmp_path),
        )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))


def test_download_login_html_preserves_text_attachment(tmp_path: Path) -> None:
    """HEAD 失效且 GET 返回登录网页时，.csv 等文本附件也不能被覆盖。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index
    from bb_sync.core.errors import NetworkError

    old_body = b"name,score\nalice,90\n"
    target = tmp_path / "lectures" / "scores.csv"
    target.parent.mkdir()
    target.write_bytes(old_body)
    request = _FakeRequestContext(
        head=_FakeAPIResponse(status=401),
        get=_FakeAPIResponse(
            status=200,
            headers={"content-type": "text/html"},
            body=b"<!doctype html><html><body>Login required</body></html>",
        ),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)

    with pytest.raises(NetworkError):
        session.download_item(
            _file_item("scores.csv"), tmp_path, dry_run=False, index=build_index(tmp_path)
        )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))


def test_download_allows_normal_html_courseware(tmp_path: Path) -> None:
    """正常的 HTML 课件不应被误判成登录页。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"<!doctype html><html><body>Week 1 notes</body></html>"
    head = _head_response(len(body))
    head.headers["content-type"] = "text/html"
    request = _FakeRequestContext(head=head)
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("slides.html"), tmp_path, dry_run=False)

    assert (status, name) == ("downloaded", "slides.html")
    assert (tmp_path / "lectures" / "slides.html").read_bytes() == body


def test_download_locked_update_preserves_old_file_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧课件被占用时报告可重试的下载错误，解除占用后仍能更新。"""
    from bb_sync.blackboard import downloader
    from bb_sync.core.errors import NetworkError

    old_body = b"%PDF-1.7\nold lecture\n"
    new_body = b"%PDF-1.7\nexpanded lecture\n" + b"new page\n" * 80
    old_head = _head_response(len(old_body))
    old_head.headers["etag"] = '"version-1"'
    first_session = downloader.DownloadSession(
        _FakePage(download=_FakeDownload(old_body)), _FakeRequestContext(head=old_head)
    )
    first_session.download_item(_file_item("TOPIC 10.pdf"), tmp_path, dry_run=False)
    target = tmp_path / "lectures" / "TOPIC 10.pdf"
    new_head = _head_response(len(new_body))
    new_head.headers["etag"] = '"version-2"'
    page = _FakePage(download=_FakeDownload(new_body))
    session = downloader.DownloadSession(page, _FakeRequestContext(head=new_head))
    original_replace = downloader.os.replace

    def replace_with_locked_target(source: str | Path, destination: str | Path) -> None:
        if Path(destination) == target:
            raise PermissionError("课件正被其他程序占用")
        original_replace(source, destination)

    with monkeypatch.context() as locked:
        locked.setattr(downloader.os, "replace", replace_with_locked_target)
        with pytest.raises(NetworkError):
            session.download_item(
                _file_item("TOPIC 10.pdf"),
                tmp_path,
                dry_run=False,
                index=downloader.build_index(tmp_path),
            )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))
    status, _ = session.download_item(
        _file_item("TOPIC 10.pdf"),
        tmp_path,
        dry_run=False,
        index=downloader.build_index(tmp_path),
    )
    assert status == "downloaded"
    assert target.read_bytes() == new_body
    assert page.expect_calls == 2
    assert not list(tmp_path.rglob("*.part"))


def test_download_keeps_local_modification_when_remote_unchanged(tmp_path: Path) -> None:
    """本地批注/修改过的文件，在远端未更新时不能被覆盖。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\noriginal lecture\n"
    head = _head_response(len(body))
    head.headers["etag"] = '"v1"'
    get = _FakeAPIResponse(headers={"etag": '"v1"'})
    first_session = DownloadSession(
        _FakePage(download=_FakeDownload(body)), _FakeRequestContext(head=head, get=get)
    )
    first_status, _ = first_session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)
    assert first_status == "downloaded"
    target = tmp_path / "lectures" / "Topic1.pdf"
    modified = b"%PDF-1.7\nmy annotations\n"
    target.write_bytes(modified)

    request = _FakeRequestContext(head=head, get=get)
    page = _FakePage(download=_FakeDownload(b"should-not-be-used"))
    status, name = DownloadSession(page, request).download_item(
        _file_item("Topic1.pdf"), tmp_path, dry_run=False
    )

    assert (status, name) == ("exists", "Topic1.pdf")
    assert target.read_bytes() == modified
    assert page.expect_calls == 0


def test_download_keeps_both_when_local_modified_and_remote_updated(tmp_path: Path) -> None:
    """本地改过且远端也更新时，两份都保留并提示。"""
    from bb_sync.blackboard.downloader import DownloadSession

    old_body = b"%PDF-1.7\noriginal\n"
    new_body = b"%PDF-1.7\nnew remote version\n"
    old_head = _head_response(len(old_body))
    old_head.headers["etag"] = '"v1"'
    first_session = DownloadSession(
        _FakePage(download=_FakeDownload(old_body)),
        _FakeRequestContext(head=old_head, get=_FakeAPIResponse(headers={"etag": '"v1"'})),
    )
    first_session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)
    target = tmp_path / "lectures" / "Topic1.pdf"
    modified = b"%PDF-1.7\nmy notes\n"
    target.write_bytes(modified)

    new_head = _head_response(len(new_body))
    new_head.headers["etag"] = '"v2"'
    request = _FakeRequestContext(head=new_head, get=_FakeAPIResponse(headers={"etag": '"v2"'}))
    page = _FakePage(download=_FakeDownload(new_body))
    session = DownloadSession(page, request)
    status, name = session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)

    assert status == "downloaded"
    assert name != "Topic1.pdf"
    assert target.read_bytes() == modified
    assert (tmp_path / "lectures" / name).read_bytes() == new_body

    request.calls.clear()
    page2 = _FakePage(download=_FakeDownload(b"unused"))
    status2, name2 = DownloadSession(page2, request).download_item(
        _file_item("Topic1.pdf"), tmp_path, dry_run=False
    )
    assert (status2, name2) == ("exists", f"lectures/{name}")
    assert page2.expect_calls == 0
    assert target.read_bytes() == modified


def test_download_same_name_different_urls_coexist(tmp_path: Path) -> None:
    """不同 URL 的同名附件内容不同时，各自使用稳定文件名并正常增量同步。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index

    body_a = b"%PDF-1.7\nslides A\n"
    body_b = b"%PDF-1.7\nslides B\n"
    head = _head_response(len(body_a))
    head.headers["etag"] = '"v1"'
    get = _FakeAPIResponse(headers={"etag": '"v1"'})
    request = _FakeRequestContext(head=head, get=get)
    index = build_index(tmp_path)
    item_a = _file_item("Slides.pdf", url="https://bb.cuhk.edu.cn/bbcswebdav/a")
    item_b = _file_item("Slides.pdf", url="https://bb.cuhk.edu.cn/bbcswebdav/b")

    status_a, name_a = DownloadSession(
        _FakePage(download=_FakeDownload(body_a)), request
    ).download_item(item_a, tmp_path, dry_run=False, index=index)
    status_b, name_b = DownloadSession(
        _FakePage(download=_FakeDownload(body_b)), request
    ).download_item(item_b, tmp_path, dry_run=False, index=index)

    assert (status_a, name_a) == ("downloaded", "Slides.pdf")
    assert status_b == "downloaded"
    assert name_b != name_a
    assert (tmp_path / "lectures" / name_a).read_bytes() == body_a
    assert (tmp_path / "lectures" / name_b).read_bytes() == body_b

    request.calls.clear()
    page_a = _FakePage(download=_FakeDownload(b"unused"))
    page_b = _FakePage(download=_FakeDownload(b"unused"))
    status_a2, name_a2 = DownloadSession(page_a, request).download_item(
        item_a, tmp_path, dry_run=False, index=index
    )
    status_b2, name_b2 = DownloadSession(page_b, request).download_item(
        item_b, tmp_path, dry_run=False, index=index
    )
    assert (status_a2, name_a2) == ("exists", "Slides.pdf")
    assert (status_b2, name_b2) == ("exists", f"lectures/{name_b}")
    assert page_a.expect_calls == 0
    assert page_b.expect_calls == 0


def test_download_rejects_incomplete_206(tmp_path: Path) -> None:
    """整块 GET 返回不完整的 206 时，不能覆盖已有文件。"""
    from bb_sync.blackboard.downloader import DownloadSession, build_index
    from bb_sync.core.errors import NetworkError

    old_body = b"%PDF-1.7\nold\n"
    target = tmp_path / "lectures" / "doc.pdf"
    target.parent.mkdir()
    target.write_bytes(old_body)
    request = _FakeRequestContext(
        head=_head_response(None),
        get=_FakeAPIResponse(
            status=206,
            headers={"content-range": "bytes 0-4/10", "content-type": "application/pdf"},
            body=b"hello",
        ),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)

    with pytest.raises(NetworkError):
        session.download_item(
            _file_item("doc.pdf"), tmp_path, dry_run=False, index=build_index(tmp_path)
        )

    assert target.read_bytes() == old_body
    assert not list(tmp_path.rglob("*.part"))


def test_download_accepts_complete_206(tmp_path: Path) -> None:
    """覆盖整个文件的 206 响应可以正常落盘。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\nfull\n"
    request = _FakeRequestContext(
        head=_head_response(None),
        get=_FakeAPIResponse(
            status=206,
            headers={"content-range": f"bytes 0-{len(body) - 1}/{len(body)}"},
            body=body,
        ),
    )
    page = _FakePage(error=RuntimeError("浏览器下载不可用"))
    status, name = DownloadSession(page, request).download_item(
        _file_item("doc.pdf"), tmp_path, dry_run=False
    )

    assert (status, name) == ("downloaded", "doc.pdf")
    assert (tmp_path / "lectures" / "doc.pdf").read_bytes() == body


def test_download_prefers_get_validators_over_head(tmp_path: Path) -> None:
    """HEAD 与 GET 版本标识不一致时，记录 GET 侧的标识，避免误写已验证缓存。"""
    from bb_sync.blackboard.downloader import DownloadSession, _read_version, _version_path

    old_body = b"%PDF-1.7\nold version\n"
    new_body = b"%PDF-1.7\nnew version\n"
    head = _head_response(len(old_body))
    head.headers["etag"] = '"v2"'
    item = _file_item("Topic1.pdf")
    request = _FakeRequestContext(
        head=head,
        get=_FakeAPIResponse(
            status=200,
            headers={"etag": '"v1"', "content-type": "application/pdf"},
            body=old_body,
        ),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)
    status, _ = session.download_item(item, tmp_path, dry_run=False)
    assert status == "downloaded"
    record = _read_version(_version_path(tmp_path, item.url))
    assert record is not None
    assert record["etag"] == '"v1"'

    request = _FakeRequestContext(
        head=head,
        get=_FakeAPIResponse(
            status=200,
            headers={"etag": '"v2"', "content-type": "application/pdf"},
            body=new_body,
        ),
    )
    session = DownloadSession(_FakePage(error=RuntimeError("浏览器下载不可用")), request)
    status, _ = session.download_item(item, tmp_path, dry_run=False)
    assert status == "downloaded"
    assert (tmp_path / "lectures" / "Topic1.pdf").read_bytes() == new_body


def test_download_browser_path_confirms_get_validators(tmp_path: Path) -> None:
    """浏览器下载通道通过 GET 侧确认版本标识，不把 HEAD 的新标识写进缓存。"""
    from bb_sync.blackboard.downloader import DownloadSession, _read_version, _version_path

    body = b"%PDF-1.7\nold content\n"
    head = _head_response(len(body))
    head.headers["etag"] = '"v2"'
    request = _FakeRequestContext(head=head, get=_FakeAPIResponse(headers={"etag": '"v1"'}))
    item = _file_item("Topic1.pdf")
    session = DownloadSession(_FakePage(download=_FakeDownload(body)), request)
    status, _ = session.download_item(item, tmp_path, dry_run=False)
    assert status == "downloaded"
    record = _read_version(_version_path(tmp_path, item.url))
    assert record is not None
    assert record["etag"] == '"v1"'


def test_download_verifies_content_when_validators_missing(tmp_path: Path) -> None:
    """服务器没给版本标识时，通过下载内容比对确认未变化，不重写本地文件。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7\nsame body\n"
    head = _head_response(len(body))
    request = _FakeRequestContext(head=head)
    first_session = DownloadSession(_FakePage(download=_FakeDownload(body)), request)
    first_status, _ = first_session.download_item(_file_item("Topic1.pdf"), tmp_path, dry_run=False)
    assert first_status == "downloaded"
    target = tmp_path / "lectures" / "Topic1.pdf"

    page = _FakePage(download=_FakeDownload(body))
    status, name = DownloadSession(page, request).download_item(
        _file_item("Topic1.pdf"), tmp_path, dry_run=False
    )

    assert (status, name) == ("exists", "Topic1.pdf")
    assert target.read_bytes() == body
    assert page.expect_calls == 1


def test_download_uses_browser_channel_and_atomic_write(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7" + b"y" * 5000
    request = _FakeRequestContext(head=_head_response(len(body)))
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("Lecture 1.pdf"), tmp_path, dry_run=False)

    assert (status, name) == ("downloaded", "Lecture 1.pdf")
    target = tmp_path / "lectures" / "Lecture 1.pdf"
    assert target.read_bytes() == body
    assert not list(tmp_path.rglob("*.part"))
    assert page.evaluated == ["https://bb.cuhk.edu.cn/bbcswebdav/f"]


def test_download_falls_back_to_buffered_when_browser_fails(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7 buffered"
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    page = _FakePage(error=RuntimeError("浏览器下载不可用"))
    session = DownloadSession(page, request)

    status, _ = session.download_item(_file_item("doc.pdf"), tmp_path, dry_run=False)

    assert status == "downloaded"
    assert (tmp_path / "lectures" / "doc.pdf").read_bytes() == body


def test_download_stops_trying_browser_after_first_failure(tmp_path: Path) -> None:
    """浏览器通道首次失败即熔断，本轮后续文件不再重复等超时。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7 data"
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    page = _FakePage(error=RuntimeError("浏览器下载不可用"))
    session = DownloadSession(page, request)

    session.download_item(_file_item("a.pdf"), tmp_path, dry_run=False)
    session.download_item(_file_item("b.pdf"), tmp_path, dry_run=False)

    assert session.browser_download_failed is True
    assert page.expect_calls == 1  # 只尝试过一次浏览器下载


def test_download_dry_run_does_not_fetch_body(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession

    request = _FakeRequestContext(head=_head_response(1234))
    page = _FakePage(download=_FakeDownload(b"unused"))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("new.pdf"), tmp_path, dry_run=True)

    assert (status, name) == ("would-download", "new.pdf")
    assert not (tmp_path / "lectures" / "new.pdf").exists()
    assert page.expect_calls == 0


def test_download_sniffs_extension_via_range_peek(tmp_path: Path) -> None:
    """标题没有扩展名时，补一次 Range 读取来嗅探真实类型。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7" + b"z" * 100
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)

    status, name = session.download_item(_file_item("Lec 01"), tmp_path, dry_run=False)

    assert (status, name) == ("downloaded", "Lec 01.pdf")
    assert (tmp_path / "lectures" / "Lec 01.pdf").exists()
    range_calls = [call for call in request.calls if call[0] == "get"]
    assert range_calls and range_calls[0][1] == {"Range": "bytes=0-4095"}


def test_download_extensionless_existing_still_probes(tmp_path: Path) -> None:
    """无扩展名条目仍需 HEAD + Range 嗅探，之后才能匹配本地已有文件。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7" + b"z" * 100
    lectures = tmp_path / "lectures"
    lectures.mkdir()
    (lectures / "Lec 01.pdf").write_bytes(body)
    request = _FakeRequestContext(head=_head_response(len(body)), get=_FakeAPIResponse(body=body))
    session = DownloadSession(_FakePage(download=_FakeDownload(body)), request)

    status, name = session.download_item(_file_item("Lec 01"), tmp_path, dry_run=False)

    assert (status, name) == ("exists", "Lec 01.pdf")
    assert [call[0] for call in request.calls] == ["fetch", "get"]


def test_download_uses_resolved_filename_for_hw_folder(tmp_path: Path) -> None:
    """页面显示名不含编号时，按 Content-Disposition 解析出的真实文件名归入 hwN。"""
    from bb_sync.blackboard.downloader import DownloadSession

    body = b"%PDF-1.7 data"
    request = _FakeRequestContext(
        head=_head_response(len(body), disposition='attachment; filename="HW2.pdf"')
    )
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)

    status, name = session.download_item(
        _file_item("Download", category="assignments"), tmp_path, dry_run=False
    )

    assert (status, name) == ("downloaded", "HW2.pdf")
    assert (tmp_path / "assignments" / "hw2" / "HW2.pdf").read_bytes() == body


def test_download_rejects_incomplete_file(tmp_path: Path) -> None:
    from bb_sync.blackboard.downloader import DownloadSession
    from bb_sync.core.errors import NetworkError

    request = _FakeRequestContext(head=_head_response(1000))
    page = _FakePage(download=_FakeDownload(b"short"))
    session = DownloadSession(page, request)

    with pytest.raises(NetworkError):
        session.download_item(_file_item("doc.pdf"), tmp_path, dry_run=False)

    assert not (tmp_path / "lectures" / "doc.pdf").exists()
    assert not (tmp_path / "lectures" / "doc.pdf.part").exists()


def test_download_updates_index_for_same_run(tmp_path: Path) -> None:
    """同一轮里新落盘的文件要写入索引，供后续不同名同内容的大文件去重。"""
    from bb_sync.blackboard.downloader import SIZE_DEDUP_THRESHOLD, DownloadSession

    size = SIZE_DEDUP_THRESHOLD + 100
    body = b"q" * size
    request = _FakeRequestContext(head=_head_response(size))
    page = _FakePage(download=_FakeDownload(body))
    session = DownloadSession(page, request)
    index: dict = {}

    status1, _ = session.download_item(_file_item("a.pdf"), tmp_path, dry_run=False, index=index)
    status2, name2 = session.download_item(
        _file_item("b.pdf"), tmp_path, dry_run=False, index=index
    )

    assert status1 == "downloaded"
    assert (status2, name2) == ("exists", "lectures/a.pdf")


def test_download_does_not_skip_distinct_same_size_files(tmp_path: Path) -> None:
    """不同链接的文件即使大小和后缀相同，也必须分别核对内容。"""
    from bb_sync.blackboard.downloader import SIZE_DEDUP_THRESHOLD, DownloadSession

    size = SIZE_DEDUP_THRESHOLD + 100
    first_body = b"q" * size
    second_body = b"r" * size
    request = _FakeRequestContext(head=_head_response(size))
    first_session = DownloadSession(_FakePage(download=_FakeDownload(first_body)), request)
    second_session = DownloadSession(_FakePage(download=_FakeDownload(second_body)), request)
    index: dict = {}
    second_item = _file_item("b.pdf")
    second_item.url = "https://bb.cuhk.edu.cn/bbcswebdav/another-file"

    first_status, _ = first_session.download_item(
        _file_item("a.pdf"), tmp_path, dry_run=False, index=index
    )
    second_status, _ = second_session.download_item(
        second_item, tmp_path, dry_run=False, index=index
    )

    assert first_status == "downloaded"
    assert second_status == "downloaded"
    assert (tmp_path / "lectures" / "a.pdf").read_bytes() == first_body
    assert (tmp_path / "lectures" / "b.pdf").read_bytes() == second_body


# ---------------------------------------------------------------- 等待策略


class _FakeWaitPage:
    """只实现 ``_wait_for_content`` 会用到的三个方法，并记录调用顺序。"""

    def __init__(self, *, has_selector: bool = True) -> None:
        self.calls: list[tuple] = []
        self._has_selector = has_selector

    def wait_for_selector(self, selector, timeout=None, state=None):
        self.calls.append(("selector", selector, timeout, state))
        if not self._has_selector:
            from playwright.sync_api import TimeoutError as PWTimeout

            raise PWTimeout("not found")

    def wait_for_load_state(self, state=None, timeout=None):
        self.calls.append(("load_state", state, timeout))

    def wait_for_timeout(self, ms):
        self.calls.append(("settle", ms))


def test_wait_for_content_settles_after_selector() -> None:
    from bb_sync.blackboard.scraper import _wait_for_content

    page = _FakeWaitPage()
    _wait_for_content(page, "a.x", 3500)  # type: ignore[arg-type]

    kinds = [call[0] for call in page.calls]
    assert kinds == ["selector", "load_state", "settle"]
    assert page.calls[0][2] == 3500  # 关键元素等待上限 = 原来的固定等待
    assert page.calls[1][1] == "networkidle"
    assert 0 <= page.calls[1][2] <= 3500  # 网络空闲等待不超过剩余预算
    assert 0 <= page.calls[2][1] <= 300  # settle 不超过剩余预算


def test_wait_for_content_missing_selector_does_not_wait_twice() -> None:
    from bb_sync.blackboard.scraper import _wait_for_content

    page = _FakeWaitPage(has_selector=False)
    _wait_for_content(page, "a.x", 1000)  # type: ignore[arg-type]

    # 选择器未出现时 wait_for_selector 已耗尽 timeout，不能再叠加第二次等待
    assert [call[0] for call in page.calls] == ["selector"]


# ---------------------------------------------------------------- 登录失败兜底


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


# ---------------------------------------------------------------- 断线识别与透传


def _fake_target_closed(
    message: str = "Target page, context or browser has been closed",
) -> Exception:
    """构造与 Playwright 同样模块/类名的断线异常，避免测试必须真实关浏览器。"""
    cls = type(
        "TargetClosedError",
        (Exception,),
        {"__module__": "playwright._impl._errors"},
    )
    return cls(message)


def test_is_target_closed_matches_locked_playwright_class() -> None:
    """按当前安装的 Playwright 核实类名/模块契约，子类沿 MRO 也能识别。"""
    from playwright._impl._errors import TargetClosedError

    from bb_sync.browser.errors import is_target_closed

    assert TargetClosedError.__module__ == "playwright._impl._errors"
    assert is_target_closed(TargetClosedError("closed"))

    class _Subclass(TargetClosedError):
        pass

    assert is_target_closed(_Subclass("closed"))


def test_is_target_closed_rejects_same_name_from_other_module() -> None:
    from bb_sync.browser.errors import is_target_closed

    foreign = type(
        "TargetClosedError",
        (Exception,),
        {"__module__": "some_other_library.errors"},
    )
    assert is_target_closed(foreign("not playwright")) is False
    assert is_target_closed(RuntimeError("other")) is False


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


# ---------------------------------------------------------------- 下载器断线透传


def test_downloader_propagates_target_closed_at_all_boundaries() -> None:
    from bb_sync.blackboard.downloader import DownloadSession
    from bb_sync.blackboard.models import FileItem

    item = FileItem("Tutorial 1", "https://bb/x", "tutorials")

    class _BoomRequest:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def fetch(self, *args, **kwargs):
            raise self.exc

        def get(self, *args, **kwargs):
            raise self.exc

    error = _fake_target_closed()
    session = DownloadSession(object(), _BoomRequest(error))
    with pytest.raises(Exception) as got:
        session.probe(item)
    assert got.value is error
    with pytest.raises(Exception) as got_head:
        session._peek_head(item.url)
    assert got_head.value is error
    with pytest.raises(Exception) as got_buffered:
        session._try_buffered(item.url, Path("unused.part"))
    assert got_buffered.value is error

    class _BoomPage:
        def expect_download(self, **kwargs):
            raise error

    session2 = DownloadSession(_BoomPage(), _BoomRequest(error))
    part = Path("unused2.part")
    with pytest.raises(Exception) as got_browser:
        session2._try_browser_download(item.url, part)
    assert got_browser.value is error
    assert not part.exists()

    # 普通局部异常继续按原有降级逻辑处理。
    ordinary = DownloadSession(object(), _BoomRequest(RuntimeError("network")))
    name, size = ordinary.probe(item)
    assert name == "Tutorial 1" and size is None
    assert ordinary._peek_head(item.url) == b""
    assert ordinary._try_buffered(item.url, Path("unused3.part")) is False


# ---------------------------------------------------------------- 同步编排断线透传


def test_sync_course_propagates_target_closed_and_keeps_ordinary_failure(
    monkeypatch, tmp_path: Path
) -> None:
    from bb_sync.blackboard.models import Course, FileItem
    from bb_sync.core import service
    from bb_sync.core.config import Settings
    from bb_sync.core.output import Console

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    item = FileItem("Tutorial 1", "https://bb/t1", "tutorials")
    monkeypatch.setattr(
        service.scraper,
        "collect_menu_links",
        lambda page, course: [("https://bb/area", "Tutorials")],
    )
    monkeypatch.setattr(service.scraper, "find_files", lambda *args, **kwargs: [item])

    class _FakeDownloads:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def download_item(self, *args, **kwargs):
            raise self.exc

    options = service.SyncOptions(
        settings=Settings(root=str(tmp_path), announcements=False),
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        console=Console(quiet=True),
    )
    error = _fake_target_closed()
    with pytest.raises(Exception) as got:
        service.sync_course(
            object(),
            course,
            tmp_path / "c1",
            options,
            service.SyncStats(),
            _FakeDownloads(error),  # type: ignore[arg-type]
            None,
        )
    assert got.value is error

    stats = service.SyncStats()
    service.sync_course(
        object(),
        course,
        tmp_path / "c2",
        options,
        stats,
        _FakeDownloads(RuntimeError("network")),  # type: ignore[arg-type]
        None,
    )
    assert stats.failed == 1 and stats.downloaded == 0


def test_load_announcements_propagates_target_closed(monkeypatch) -> None:
    from bb_sync.core import service
    from bb_sync.core.output import Console

    error = _fake_target_closed()
    monkeypatch.setattr(
        service.scraper,
        "scrape_announcement_entries",
        lambda page: (_ for _ in ()).throw(error),
    )
    with pytest.raises(Exception) as got:
        service._load_announcements(object(), [], Console(quiet=True))
    assert got.value is error

    monkeypatch.setattr(
        service.scraper,
        "scrape_announcement_entries",
        lambda page: (_ for _ in ()).throw(RuntimeError("announcements down")),
    )
    assert service._load_announcements(object(), [], Console(quiet=True)) is None


def test_scan_due_items_propagates_target_closed_from_todo_and_announcement(
    monkeypatch,
) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    course = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    console = Console(quiet=True)
    error = _fake_target_closed()
    monkeypatch.setattr(
        service.scraper, "scrape_due_items", lambda *args: (_ for _ in ()).throw(error)
    )
    with pytest.raises(Exception) as got:
        service._scan_due_items(object(), [course], console)
    assert got.value is error

    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda *args: [])
    monkeypatch.setattr(
        service.scraper,
        "parse_announcement_due_items",
        lambda *args: (_ for _ in ()).throw(error),
    )
    with pytest.raises(Exception) as got_ann:
        service._scan_due_items(object(), [course], console, {course.bb_id: []})
    assert got_ann.value is error

    monkeypatch.setattr(
        service.scraper,
        "scrape_due_items",
        lambda *args: (_ for _ in ()).throw(RuntimeError("todo down")),
    )
    monkeypatch.setattr(service.scraper, "parse_announcement_due_items", lambda *args: [])
    scan = service._scan_due_items(object(), [course], console, {course.bb_id: []})
    assert scan.todo_failed == 1 and scan.announcement_failed == 0


def test_collect_status_propagates_target_closed_and_keeps_ordinary_degradation(
    monkeypatch, tmp_path: Path
) -> None:
    from bb_sync.blackboard.models import Course
    from bb_sync.core import service
    from bb_sync.core.output import Console

    course_a = Course(bb_id="_1_1", title="CSC5010: Artificial Intelligence")
    course_b = Course(bb_id="_2_1", title="DDA5002: Optimization")
    monkeypatch.setattr(
        service.launcher,
        "browser_session",
        lambda *args, **kwargs: contextlib.nullcontext(object()),
    )
    monkeypatch.setattr(service, "sync_playwright", lambda: contextlib.nullcontext(object()))
    monkeypatch.setattr(
        service.launcher,
        "connect",
        lambda *args, **kwargs: contextlib.nullcontext((object(), object(), object())),
    )
    monkeypatch.setattr(service, "ensure_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        service.scraper, "scrape_courses", lambda page, include, console: [course_a]
    )

    error = _fake_target_closed()
    monkeypatch.setattr(
        service.status_scraper,
        "scrape_course_status",
        lambda *args: (_ for _ in ()).throw(error),
    )
    with pytest.raises(Exception) as got:
        service.collect_status(service.StatusOptions(console=Console(quiet=True)))
    assert got.value is error

    monkeypatch.setattr(
        service.scraper, "scrape_courses", lambda page, include, console: [course_a, course_b]
    )
    calls: list[str] = []

    def fake_status(page, course, console):
        calls.append(course.bb_id)
        if course.bb_id == course_a.bb_id:
            raise RuntimeError("ordinary page error")
        return []

    monkeypatch.setattr(service.status_scraper, "scrape_course_status", fake_status)
    stats = service.collect_status(service.StatusOptions(console=Console(quiet=True)))
    assert stats.failed == 1 and len(calls) == 2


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
