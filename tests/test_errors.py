"""语义化异常、退出码与浏览器断线识别。"""

from __future__ import annotations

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
