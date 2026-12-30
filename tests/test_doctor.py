"""离线核对运行环境检查与诊断提示。"""

from __future__ import annotations

from pathlib import Path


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
