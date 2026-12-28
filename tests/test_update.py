"""更新检查的纯逻辑单元测试：缓存、后台刷新、安装方式检测与静默条件。"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast
from urllib import error as urlerror

import pytest


class _FakeConsole:
    """只记录 warn / hint 文本的 Console 替身。"""

    def __init__(self, *, json_mode: bool = False, quiet: bool = False) -> None:
        self.json_mode = json_mode
        self.quiet = quiet
        self.lines: list[str] = []

    def warn(self, message: str) -> None:
        self.lines.append(f"! {message}")

    def hint(self, message: str) -> None:
        self.lines.append(f"  → {message}")


def _enable(monkeypatch: pytest.MonkeyPatch):
    from bb_sync.core import update

    for name in update.DISABLE_ENVS:
        monkeypatch.delenv(name, raising=False)
    for name in update.CI_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    for name in ("_BB_SYNC_COMPLETE", "COMP_LINE", "COMP_POINT", "COMP_WORDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(update, "_stderr_is_tty", lambda: True)
    return update


def _cache_path() -> Path:
    from bb_sync import paths
    from bb_sync.core import update

    return paths.BB_SYNC_HOME / update.CACHE_NAME


def _write_raw_cache(payload: dict[str, Any]) -> Path:
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_fresh_cache_hit_does_not_fetch_and_notifies(monkeypatch) -> None:
    """24 小时缓存命中时零网络请求，直接按缓存结果提示。"""
    update = _enable(monkeypatch)
    _write_raw_cache(
        {
            "checked_at": 1000.0,
            "latest_version": "1.5.0",
            "tag_name": "v1.5.0",
            "release_url": "https://example.test/v1.5.0",
        }
    )
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda **_: pytest.fail("缓存有效期内不应访问网络"),
    )
    monkeypatch.setattr(update, "detect_install_method", lambda: "uv_tool")

    handle = update.start_update_check(current="1.0.0", now=1000.0)
    assert handle is not None
    assert handle.done.is_set()
    assert handle.thread is None

    console = _FakeConsole()
    info = update.notify_if_outdated(
        cast(Any, console),
        current="1.0.0",
        now=1001.0,
        handle=handle,
    )

    assert info is not None
    assert info.current == "1.0.0"
    assert info.latest == "1.5.0"
    assert "1.0.0 → 1.5.0" in console.lines[0]
    assert "uv tool upgrade bb-sync" in console.lines[1]
    assert "https://example.test/v1.5.0" in console.lines[1]


def test_expired_or_missing_cache_refreshes_in_background_and_writes_cache(monkeypatch) -> None:
    """缓存缺失时后台线程查询并原子写回缓存。"""
    update = _enable(monkeypatch)
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda *, timeout: update.ReleaseInfo("2.0.0", "v2.0.0", "https://example.test/v2.0.0"),
    )

    handle = update.start_update_check(current="1.0.0", now=1000.0)
    assert handle is not None
    assert handle.thread is not None
    assert handle.done.wait(2.0)
    assert handle.release is not None
    assert handle.release.version == "2.0.0"

    cache_path = _cache_path()
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    assert payload["checked_at"] == 1000.0
    assert payload["latest_version"] == "2.0.0"
    assert payload["release_url"] == "https://example.test/v2.0.0"
    assert not any(path.suffix == ".tmp" for path in cache_path.parent.iterdir())


def test_notify_with_slow_stale_refresh_uses_previous_cache_without_blocking(monkeypatch) -> None:
    """过期缓存 + 慢网络时，notify 只用极短等待并回退到上次缓存结果。"""
    update = _enable(monkeypatch)
    _write_raw_cache(
        {
            "checked_at": 1000.0 - update.CACHE_TTL_SECONDS - 1,
            "latest_version": "1.5.0",
            "tag_name": "v1.5.0",
            "release_url": "https://example.test/v1.5.0",
        }
    )
    started = threading.Event()

    def slow_fetch(*, timeout: float) -> Any:
        started.set()
        time.sleep(0.6)
        return update.ReleaseInfo("3.0.0", "v3.0.0", "https://example.test/v3.0.0")

    monkeypatch.setattr(update, "fetch_latest_release", slow_fetch)
    monkeypatch.setattr(update, "detect_install_method", lambda: "pip")

    handle = update.start_update_check(current="1.0.0", now=1000.0)
    assert handle is not None
    assert started.wait(1.0)

    console = _FakeConsole()
    began = time.monotonic()
    info = update.notify_if_outdated(
        cast(Any, console),
        current="1.0.0",
        now=1000.0,
        handle=handle,
    )
    elapsed = time.monotonic() - began

    assert info is not None
    assert info.latest == "1.5.0"
    assert elapsed < 0.4, f"notify 等待慢网络过久：{elapsed:.2f}s"
    assert "python -m pip install --upgrade bb-sync" in console.lines[1]
    if handle.thread is not None:
        handle.thread.join(2.0)
    assert handle.done.is_set()


def test_notify_with_slow_refresh_and_no_previous_cache_returns_none_quickly(
    monkeypatch,
) -> None:
    """没有旧缓存时，慢网络刷新不会在本次命令末尾产生提示或阻塞。"""
    update = _enable(monkeypatch)
    started = threading.Event()

    def slow_fetch(*, timeout: float):
        started.set()
        time.sleep(0.6)
        return update.ReleaseInfo("3.0.0", "v3.0.0", "https://example.test/v3.0.0")

    monkeypatch.setattr(update, "fetch_latest_release", slow_fetch)
    handle = update.start_update_check(current="1.0.0", now=1000.0)
    assert handle is not None
    assert started.wait(1.0)

    console = _FakeConsole()
    began = time.monotonic()
    info = update.notify_if_outdated(
        cast(Any, console),
        current="1.0.0",
        now=1000.0,
        handle=handle,
    )
    elapsed = time.monotonic() - began

    assert info is None
    assert console.lines == []
    assert elapsed < 0.4
    if handle.thread is not None:
        handle.thread.join(2.0)


def test_start_update_check_skips_source_dev_version(monkeypatch) -> None:
    update = _enable(monkeypatch)
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda **_: pytest.fail("开发版不应触发更新检查"),
    )

    assert update.start_update_check(current="0.0.0.dev0", now=1000.0) is None


def test_start_update_check_skips_click_completion_env(monkeypatch) -> None:
    update = _enable(monkeypatch)
    monkeypatch.setenv("_BB_SYNC_COMPLETE", "complete_bash")
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda **_: pytest.fail("补全脚本不应触发更新检查"),
    )

    assert update.start_update_check(current="1.0.0", now=1000.0) is None


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("uv_tool", "uv tool upgrade bb-sync"),
        ("pip", "python -m pip install --upgrade bb-sync"),
        ("pipx", "pipx upgrade bb-sync"),
        ("editable", "git pull && uv sync"),
        ("unknown", "python -m pip install --upgrade bb-sync"),
    ],
)
def test_upgrade_command_mapping(method: str, expected: str) -> None:
    from bb_sync.core import update

    assert update.upgrade_command(method) == expected


class _FakeDistribution:
    """仅实现安装方式检测用到的两个接口。"""

    def __init__(self, direct_url: str | None) -> None:
        self._direct_url = direct_url

    def locate_file(self, path: str) -> Path:
        return Path("C:/Program Files/Python/Lib/site-packages") / path

    def read_text(self, name: str) -> str | None:
        return self._direct_url if name == "direct_url.json" else None


def test_detect_uv_tool_install(monkeypatch) -> None:
    from bb_sync.core import update

    monkeypatch.setattr(sys, "prefix", "/home/u/.local/share/uv/tools/bb-sync")
    monkeypatch.setattr(sys, "executable", "/home/u/.local/share/uv/tools/bb-sync/bin/python")
    monkeypatch.setattr(
        update.metadata,
        "distribution",
        lambda name: _FakeDistribution('{"dir_info":{"editable":true}}'),
    )

    assert update.detect_install_method() == "uv_tool"


def test_detect_pipx_install(monkeypatch) -> None:
    from bb_sync.core import update

    monkeypatch.setattr(sys, "prefix", "/home/u/.local/share/pipx/venvs/bb-sync")
    monkeypatch.setattr(sys, "executable", "/home/u/.local/share/pipx/venvs/bb-sync/bin/python")
    monkeypatch.setattr(update.metadata, "distribution", lambda name: _FakeDistribution(None))

    assert update.detect_install_method() == "pipx"


def test_detect_editable_install(monkeypatch) -> None:
    from bb_sync.core import update

    monkeypatch.setattr(sys, "prefix", "/home/u/project/.venv")
    monkeypatch.setattr(sys, "executable", "/home/u/project/.venv/bin/python")
    monkeypatch.setattr(
        update.metadata,
        "distribution",
        lambda name: _FakeDistribution(
            '{"url":"file:///home/u/project","dir_info":{"editable":true}}'
        ),
    )

    assert update.detect_install_method() == "editable"


def test_detect_pip_install(monkeypatch) -> None:
    from bb_sync.core import update

    monkeypatch.setattr(sys, "prefix", "/usr")
    monkeypatch.setattr(sys, "executable", "/usr/bin/python3")
    monkeypatch.setattr(
        update.metadata,
        "distribution",
        lambda name: _FakeDistribution('{"url":"https://pypi.org/simple/bb-sync/"}'),
    )

    assert update.detect_install_method() == "pip"


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("timed out"),
        OSError("io error"),
        urlerror.URLError("dns failed"),
        ValueError("bad payload"),
        RuntimeError("unexpected"),
    ],
)
def test_fetch_latest_release_swallows_errors(monkeypatch, exc: Exception) -> None:
    from bb_sync.core import update

    def boom(req, timeout: float):
        raise exc

    monkeypatch.setattr(update.request, "urlopen", boom)
    assert update.fetch_latest_release(timeout=0.01) is None


def test_fetch_latest_release_swallows_invalid_json(monkeypatch) -> None:
    from bb_sync.core import update

    monkeypatch.setattr(
        update.request,
        "urlopen",
        lambda req, timeout: io.BytesIO(b"not json"),
    )
    assert update.fetch_latest_release(timeout=0.01) is None


def test_check_for_update_swallows_fetch_exception(monkeypatch) -> None:
    from bb_sync.core import update

    _enable(monkeypatch)
    monkeypatch.setattr(
        update,
        "fetch_latest_release",
        lambda **_: (_ for _ in ()).throw(RuntimeError("network failure")),
    )

    assert update.check_for_update(current="1.0.0", now=500.0) is None
    payload = json.loads(_cache_path().read_text(encoding="utf-8"))
    assert payload["checked_at"] == 500.0
    assert payload["latest_version"] is None


def test_update_module_import_does_not_load_heavy_dependencies(tmp_path: Path) -> None:
    """导入 CLI 与 update 模块不得拖入 rich / playwright / pydantic / keyring。"""
    src = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import sys\n"
        "import bb_sync.cli\n"
        "import bb_sync.core.update\n"
        "bad = sorted(\n"
        "    {m.split('.')[0] for m in sys.modules}\n"
        "    & {'playwright', 'pydantic', 'rich', 'keyring'}\n"
        ")\n"
        "print(','.join(bad))\n"
    )
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(src) + (os.pathsep + existing if existing else "")
    env["BB_SYNC_HOME"] = str(tmp_path / ".bb-sync")
    env["BB_SYNC_NO_UPDATE_CHECK"] = "1"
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
