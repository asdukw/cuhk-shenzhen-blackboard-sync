"""浏览器测试共用的路径隔离和断线模拟。"""

from __future__ import annotations

from pathlib import Path

import pytest


def launcher_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """把 launcher 的运行期文件指到临时目录，避免碰真实 profile / 状态文件。"""
    from bb_sync.browser import launcher

    monkeypatch.setattr(launcher, "PROFILE_ROOT", tmp_path / "profile")
    monkeypatch.setattr(launcher, "STATE_FILE", tmp_path / "session.json")
    monkeypatch.setattr(launcher, "BROWSER_LOG", tmp_path / "browser.log")
    return launcher


def fake_target_closed(
    message: str = "Target page, context or browser has been closed",
) -> Exception:
    """构造与 Playwright 同样模块/类名的断线异常，避免测试必须真实关浏览器。"""
    cls = type(
        "TargetClosedError",
        (Exception,),
        {"__module__": "playwright._impl._errors"},
    )
    return cls(message)
