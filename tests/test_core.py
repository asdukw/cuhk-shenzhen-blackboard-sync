"""凭据管理、版本更新检查、异常退出码、登录兜底与同步编排断线透传的单元测试。"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest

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
        service.content,
        "scan_content_tree",
        lambda *args, **kwargs: service.ContentScan(files=[item], pages=1),
    )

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
        service._scan_due_items(object(), [course], console, content_scans={})
    assert got.value is error

    monkeypatch.setattr(service.scraper, "scrape_due_items", lambda *args: [])
    monkeypatch.setattr(
        service.scraper,
        "parse_announcement_due_items",
        lambda *args: (_ for _ in ()).throw(error),
    )
    with pytest.raises(Exception) as got_ann:
        service._scan_due_items(
            object(),
            [course],
            console,
            {course.bb_id: []},
            content_scans={course.bb_id: service.ContentScan(pages=1)},
        )
    assert got_ann.value is error

    monkeypatch.setattr(
        service.scraper,
        "scrape_due_items",
        lambda *args: (_ for _ in ()).throw(RuntimeError("todo down")),
    )
    monkeypatch.setattr(service.scraper, "parse_announcement_due_items", lambda *args: [])
    scan = service._scan_due_items(
        object(),
        [course],
        console,
        {course.bb_id: []},
        content_scans={course.bb_id: service.ContentScan(pages=1)},
    )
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
        "open_page",
        lambda *args, **kwargs: contextlib.nullcontext(object()),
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
