"""自动更新提示的 CLI 端到端测试。

更新检查默认关闭在 ``tests/conftest.py`` 的隔离装置里；本文件显式恢复更新开关、
模拟交互式 stderr 与后台网络，验证 gh 风格提示的通道隔离、静默条件、非阻塞退出、
安装方式对应的升级命令与网络异常兜底。缓存/版本比较等纯逻辑在 ``tests/test_update.py``。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest


def _enable_notifications(monkeypatch: pytest.MonkeyPatch):
    """打开更新提示所需的测试条件：清理禁用/CI 环境变量并伪造 TTY。"""
    from bb_sync.core import update

    for name in update.DISABLE_ENVS:
        monkeypatch.delenv(name, raising=False)
    for name in update.CI_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    for name in ("_BB_SYNC_COMPLETE", "COMP_LINE", "COMP_POINT", "COMP_WORDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(update, "_stderr_is_tty", lambda: True)
    return update


def _cache_file() -> Path:
    from bb_sync import paths
    from bb_sync.core import update

    return paths.BB_SYNC_HOME / update.CACHE_NAME


def _seed_cache(
    *,
    latest: str = "999.0.0",
    tag: str | None = None,
    url: str = "https://example.test/releases/v999.0.0",
    checked_at: float | None = None,
) -> Path:
    payload = {
        "checked_at": time.time() if checked_at is None else checked_at,
        "latest_version": latest,
        "tag_name": tag or f"v{latest}",
        "release_url": url,
    }
    path = _cache_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_successful_command_reports_available_update(cli, monkeypatch) -> None:
    """普通命令成功后，更新提示走 stderr，stdout 保持干净。"""
    from bb_sync import __version__

    update = _enable_notifications(monkeypatch)
    _seed_cache(latest="999.0.0", url="https://example.test/v999.0.0")
    monkeypatch.setattr(update, "detect_install_method", lambda: "uv_tool")
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda *a, **k: pytest.fail("新鲜缓存命中时不应访问网络"),
    )

    result = cli(["config", "path"])

    assert result.exit_code == 0
    new_version_line, upgrade_line = result.stderr.strip().splitlines()
    assert "bb-sync 有新版本" in new_version_line
    assert f"{__version__} → 999.0.0" in new_version_line
    assert "uv tool upgrade bb-sync" in upgrade_line
    assert "https://example.test/v999.0.0" in upgrade_line
    assert "新版本" not in result.stdout
    assert result.stdout.strip().endswith("config.yaml")


@pytest.mark.parametrize(
    ("method", "expected_command"),
    [
        ("uv_tool", "uv tool upgrade bb-sync"),
        ("pip", "python -m pip install --upgrade bb-sync"),
        ("pipx", "pipx upgrade bb-sync"),
        ("editable", "git pull && uv sync"),
    ],
)
def test_update_hint_uses_detected_install_method(
    cli, monkeypatch, method: str, expected_command: str
) -> None:
    """提示里的升级命令随安装方式变化，且仍是可直接复制的一行。"""
    update = _enable_notifications(monkeypatch)
    _seed_cache()
    monkeypatch.setattr(update, "detect_install_method", lambda: method)

    result = cli(["config", "path"])

    assert result.exit_code == 0
    assert expected_command in result.stderr
    assert "新版本" not in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        ["--help"],
        ["--version"],
        ["run", "--help"],
        ["config", "get", "--help"],
    ],
)
def test_early_exit_does_not_check_update(cli, monkeypatch, args: list[str]) -> None:
    """帮助 / 版本查询保持冷启动，不应为更新检查访问网络。"""
    update = _enable_notifications(monkeypatch)
    monkeypatch.setattr(
        update,
        "start_update_check",
        lambda **_: pytest.fail("--help / --version 不应触发更新检查"),
    )
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda *a, **k: pytest.fail("--help / --version 不应访问网络"),
    )

    result = cli(args)

    assert result.exit_code == 0


def test_quiet_suppresses_update_check(cli, monkeypatch) -> None:
    """``--quiet`` 是脚本模式，不应触发额外的网络检查/提示。"""
    update = _enable_notifications(monkeypatch)
    _seed_cache()
    calls: list[float] = []
    monkeypatch.setattr(
        update,
        "start_update_check",
        lambda **_: pytest.fail("--quiet 不应触发更新检查"),
    )
    monkeypatch.setattr(update, "fetch_latest_release", lambda **kw: calls.append(kw["timeout"]))

    result = cli(["--quiet", "config", "path"])

    assert result.exit_code == 0
    assert calls == []
    assert "新版本" not in result.stderr


def test_json_mode_suppresses_update_check_and_keeps_stdout_clean(
    cli, monkeypatch, config_file: Path
) -> None:
    """``--json`` 下不检查也不提示，stdout 仍是唯一一个合法 JSON 文档。"""
    update = _enable_notifications(monkeypatch)
    config_file.write_text("root: x\n", encoding="utf-8")
    _seed_cache()
    calls: list[float] = []
    monkeypatch.setattr(
        update,
        "start_update_check",
        lambda **_: pytest.fail("--json 不应触发更新检查"),
    )
    monkeypatch.setattr(update, "fetch_latest_release", lambda **kw: calls.append(kw["timeout"]))

    result = cli(["--json", "config", "show"])

    assert result.exit_code == 0
    assert isinstance(result.json(), dict)
    assert calls == []
    assert "新版本" not in result.stdout
    assert "新版本" not in result.stderr


def test_non_tty_stderr_suppresses_update_check(cli, monkeypatch) -> None:
    """stderr 被重定向 / 管道时完全静默，也不发起请求。"""
    from bb_sync.core import update

    for name in update.DISABLE_ENVS:
        monkeypatch.delenv(name, raising=False)
    for name in update.CI_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(update, "_stderr_is_tty", lambda: False)
    calls: list[float] = []
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda **kw: calls.append(kw["timeout"]),
    )

    result = cli(["config", "path"])

    assert result.exit_code == 0
    assert calls == []
    assert "新版本" not in result.stderr
    assert not _cache_file().exists()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CI", "true"),
        ("GITHUB_ACTIONS", "true"),
        ("GITLAB_CI", "true"),
        ("CIRCLECI", "true"),
        ("BUILDKITE", "true"),
        ("JENKINS_URL", "http://jenkins.example.test"),
    ],
)
def test_ci_environment_suppresses_update_check(cli, monkeypatch, name: str, value: str) -> None:
    """常见 CI 环境变量为真值时静默跳过更新检查，不发请求。"""
    update = _enable_notifications(monkeypatch)
    monkeypatch.setenv(name, value)
    calls: list[float] = []
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda **kw: calls.append(kw["timeout"]),
    )

    result = cli(["config", "path"])

    assert result.exit_code == 0
    assert calls == []
    assert "新版本" not in result.stderr
    assert not _cache_file().exists()


@pytest.mark.parametrize(
    "env_name",
    ["BB_SYNC_NO_UPDATE_CHECK", "BB_SYNC_NO_UPDATE_NOTIFIER", "NO_UPDATE_NOTIFIER"],
)
def test_disable_env_vars_suppress_update_check(cli, monkeypatch, env_name: str) -> None:
    """现有禁用变量与 gh/通用兼容别名都应静默跳过检查。"""
    update = _enable_notifications(monkeypatch)
    monkeypatch.setenv(env_name, "1")
    calls: list[float] = []
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda **kw: calls.append(kw["timeout"]),
    )

    result = cli(["config", "path"])

    assert result.exit_code == 0
    assert calls == []
    assert "新版本" not in result.stderr
    assert not _cache_file().exists()


def test_completion_environment_suppresses_update_check(cli, monkeypatch) -> None:
    """shell 补全脚本运行时静默且不发请求。"""
    update = _enable_notifications(monkeypatch)
    monkeypatch.setenv("COMP_LINE", "bb-sync config ")
    calls: list[float] = []
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda **kw: calls.append(kw["timeout"]),
    )

    result = cli(["config", "path"])

    assert result.exit_code == 0
    assert calls == []
    assert "新版本" not in result.stderr


def test_failed_command_does_not_report_update(cli, monkeypatch, config_file: Path) -> None:
    """失败命令不在报错信息后追加升级提示。"""
    update = _enable_notifications(monkeypatch)
    config_file.write_text("root: x\n", encoding="utf-8")
    _seed_cache()
    monkeypatch.setattr(update, "detect_install_method", lambda: "uv_tool")

    result = cli(["config", "get", "no_such_key"])

    assert result.exit_code == 6
    assert "新版本" not in result.stderr
    assert "uv tool upgrade bb-sync" not in result.stderr
    assert "配置里没有" in result.stderr
    assert result.stdout == ""


def test_slow_background_check_does_not_block_command_exit(cli, monkeypatch) -> None:
    """过期/缺失缓存触发慢网络后台刷新时，主命令远早于超时退出。"""
    update = _enable_notifications(monkeypatch)
    started = threading.Event()

    def slow_fetch(*, timeout: float):
        started.set()
        time.sleep(2.0)
        return update.ReleaseInfo("999.0.0", "v999.0.0", "https://example.test/v999.0.0")

    monkeypatch.setattr(update, "fetch_latest_release", slow_fetch)

    began = time.monotonic()
    result = cli(["config", "path"])
    elapsed = time.monotonic() - began

    assert result.exit_code == 0
    assert elapsed < 0.8, f"主命令被后台更新检查阻塞了 {elapsed:.2f}s"
    assert started.wait(1.0), "后台线程应已发起更新检查"
    assert "新版本" not in result.stderr
    assert "新版本" not in result.stdout


def test_stale_cache_falls_back_without_waiting_for_slow_refresh(cli, monkeypatch) -> None:
    """缓存过期但已有旧结果时，慢网络刷新期间仍用上次缓存提示并快速退出。"""
    update = _enable_notifications(monkeypatch)
    _seed_cache(
        latest="999.0.0",
        url="https://example.test/releases/v999.0.0",
        checked_at=time.time() - update.CACHE_TTL_SECONDS - 60,
    )
    monkeypatch.setattr(update, "detect_install_method", lambda: "uv_tool")
    started = threading.Event()

    def slow_fetch(*, timeout: float):
        started.set()
        time.sleep(2.0)
        return update.ReleaseInfo("1000.0.0", "v1000.0.0", "https://example.test/v1000.0.0")

    monkeypatch.setattr(update, "fetch_latest_release", slow_fetch)

    began = time.monotonic()
    result = cli(["config", "path"])
    elapsed = time.monotonic() - began

    assert result.exit_code == 0
    assert elapsed < 0.8, f"主命令被慢网络刷新阻塞了 {elapsed:.2f}s"
    assert started.wait(1.0), "过期缓存应触发后台刷新"
    assert "999.0.0" in result.stderr
    assert "uv tool upgrade bb-sync" in result.stderr


def test_network_failure_is_silent_and_keeps_exit_code(cli, monkeypatch) -> None:
    """后台检查遇到网络/系统异常时静默吞掉，不打印报错也不改退出码。"""
    update = _enable_notifications(monkeypatch)
    ran = threading.Event()

    def broken_fetch(*, timeout: float):
        ran.set()
        raise OSError("network is down")

    monkeypatch.setattr(update, "fetch_latest_release", broken_fetch)

    result = cli(["config", "path"])

    assert result.exit_code == 0
    assert ran.wait(1.0)
    time.sleep(0.05)
    assert "新版本" not in result.stderr
    assert "network is down" not in result.stderr
    assert "Traceback" not in result.stderr
    assert "✗" not in result.stderr
    assert result.stdout.strip().endswith("config.yaml")
