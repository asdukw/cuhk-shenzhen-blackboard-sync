"""仅针对临时的只读请求失败。认证、页面结构和重定向异常留给调用方处理。"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Hashable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Concatenate, ParamSpec, TypeVar

from playwright.sync_api import Error as PWError
from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import NetworkError

_NETWORK_FAILURE = re.compile(
    r"net::ERR_(?:CONNECTION_(?:RESET|CLOSED|TIMED_OUT|ABORTED)|TIMED_OUT|NETWORK_CHANGED|EMPTY_RESPONSE)\b"
)


_P = ParamSpec("_P")
_T = TypeVar("_T")


class ReadCoverage:
    """只保留同一页已见的标识和重数，绝不把前一帧数据拼进当前结果。"""

    def __init__(self) -> None:
        self._seen: Counter[Hashable] = Counter()

    def covers(self, keys: Iterable[Hashable]) -> bool:
        # 也可传入已计数的 Counter，避免按分组声明数构造重复标识。
        current = Counter(keys)
        complete = self._seen <= current
        self._seen |= current
        return complete


# 同一次重新导航不能忘记先前见过的分组和条目。下一页、并发和嵌套读取各自隔离。
_coverage: ContextVar[ReadCoverage | None] = ContextVar("bb_page_coverage", default=None)


def read_coverage() -> ReadCoverage:
    """每次读取在轮询开始前调用一次。直接调用抓取函数时也能独立使用。"""
    return _coverage.get() or ReadCoverage()


@dataclass
class PageReader:
    """一次只重读一页。只用于无副作用、返回前不向外部追加数据的读取。"""

    page: Page
    retries: int = 0

    def read(
        self, fn: Callable[Concatenate[Page, _P], _T], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T:
        return self.read_attempt(lambda page, _: fn(page, *args, **kwargs))

    def read_attempt(
        self, fn: Callable[Concatenate[Page, bool, _P], _T], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T:
        """第二个参数指示本次是否为重试，供目录页在最后一次读取时保留可用的链接。"""
        token = _coverage.set(ReadCoverage())
        try:
            try:
                return fn(self.page, False, *args, **kwargs)
            except Exception as exc:
                if not is_transient(exc):
                    raise
            self.page.wait_for_timeout(500)
            self.retries += 1
            return fn(self.page, True, *args, **kwargs)
        finally:
            _coverage.reset(token)


class TransientReadError(NetworkError):
    """当前页暂时不可用，可再次发起相同的只读请求。"""


def http_error(status: int) -> NetworkError:
    """仅重试请求超时和临时服务故障，不自动重试限流、登录或权限错误。"""
    if status in {408, 500, 502, 503, 504}:
        return TransientReadError(f"HTTP {status}")
    return NetworkError(f"HTTP {status}")


def is_transient(exc: Exception) -> bool:
    if is_target_closed(exc):
        return False
    if isinstance(exc, (TransientReadError, PWTimeout, TimeoutError, ConnectionError)):
        return True
    return isinstance(exc, PWError) and bool(_NETWORK_FAILURE.search(str(exc)))


def stable_view(
    page: Page, read: Callable[[], _T | None], settled: bool, *, attempts: int = 6
) -> _T:
    """等待连续一致的完整快照。网络未空闲时多确认一帧，未就绪的帧打断连续计数。"""
    previous = None
    consecutive = 0
    for attempt in range(attempts):
        if attempt:
            page.wait_for_timeout(300)
        current = read()
        if current is not None:
            consecutive = consecutive + 1 if previous == current else 1
            if consecutive >= (2 if settled else 3):
                return current
        previous = current
    raise TransientReadError("页面未就绪或内容持续变化，无法确认读取完整")
