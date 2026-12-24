"""Playwright 断线异常识别（不导入 Playwright，守住入口冷启动红线）。

Playwright 的 ``TargetClosedError`` 定义在 ``playwright._impl._errors``。入口
``cli.py`` 不允许为了做 ``isinstance`` 在顶层导入 Playwright，且项目里可能有
自定义同名异常；因此按异常类 MRO 中的「类名 + 所属模块」识别，不依赖导入。
"""

from __future__ import annotations

_TARGET_CLOSED_NAME = "TargetClosedError"
_PLAYWRIGHT_ERRORS_MODULE = "playwright._impl._errors"
_PLAYWRIGHT_MODULE_PREFIX = "playwright."


def is_target_closed(exc: BaseException) -> bool:
    """判断异常是否为 Playwright 的浏览器/页面已关闭异常。"""
    for cls in type(exc).__mro__:
        if cls.__name__ != _TARGET_CLOSED_NAME:
            continue
        module = getattr(cls, "__module__", "")
        if module == _PLAYWRIGHT_ERRORS_MODULE or module.startswith(_PLAYWRIGHT_MODULE_PREFIX):
            return True
    return False


__all__ = ["is_target_closed"]
