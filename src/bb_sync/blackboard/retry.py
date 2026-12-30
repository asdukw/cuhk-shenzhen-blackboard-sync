"""仅针对临时的只读请求失败。认证、页面结构和重定向异常留给调用方处理。"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Hashable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from typing import Concatenate, ParamSpec, TypeVar

from playwright.sync_api import Error as PWError
from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PWTimeout

from bb_sync.blackboard.models import DueItem
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.deadline_time import clock_coverage
from bb_sync.core.errors import NetworkError
from bb_sync.core.timeouts import POLL_INTERVAL_MS

# 允许按来源降级的外部故障。捕获后须优先透传断线，是否重读仍由 is_transient 判断。
PAGE_READ_ERRORS = (PWError, TimeoutError, ConnectionError, NetworkError)

_READ_RETRY_DELAY_MS = 500
_DEFAULT_SNAPSHOT_ATTEMPTS = 6
# 门户、课程菜单、目录和公告使用相同的列表取样上限。
LIST_SNAPSHOT_ATTEMPTS = 12

_NETWORK_FAILURE = re.compile(
    r"net::ERR_(?:CONNECTION_(?:RESET|CLOSED|TIMED_OUT|ABORTED)|TIMED_OUT|NETWORK_CHANGED|EMPTY_RESPONSE)\b"
)


_P = ParamSpec("_P")
_T = TypeVar("_T")


class ReadCoverage:
    """只保留同一页已见的标识和重数，绝不把前一帧数据拼进当前结果。"""

    def __init__(self) -> None:
        self._seen: Counter[Hashable] = Counter()
        # 同一次 To Do 读取（含重新导航）中，每个分组最多尝试展开一次。
        self.attempted_expansions: set[str] = set()
        # 仅在同一次主页访问内比较完整的分区快照。跨导航只保留覆盖记录和展开记录。
        self.todo_snapshot: object | None = None
        # 尚无计数和叶子行的组必须在后续取样中得到确认，已确认的空组可正常撤下。
        self.pending_groups: set[tuple[str, str]] = set()
        self._todo_counts: Counter[tuple[str, str]] = Counter()
        self._todo_clocks: dict[tuple[str, date], tuple[int, int]] = {}

    def missing_todos(self, items: list[DueItem]) -> list[str]:
        """核对同一课程去重后的 To Do。改期可换日，同日可改时但不能少读时刻。"""
        counts: Counter[tuple[str, str]] = Counter()
        lost: set[str] = set()
        for item in items:
            counts[item.title, "total"] += 1
            if not item.due_date:
                continue
            counts[item.title, "dated"] += 1
            # 同名同日的冲突会合成一项，展示时刻为空。核对原始的独立钟点和秒级数量。
            clocks = {e.time for e in item.deadline_evidence if e.source == "todo" and e.time}
            if item.due_time:
                clocks.add(item.due_time)
            key = item.title, item.due_date
            previous, seconds = self._todo_clocks.get(key, (0, 0))
            distinct, precise = clock_coverage(clocks)
            if distinct < previous or precise < seconds:
                lost.add(item.title)
            self._todo_clocks[key] = max(previous, distinct), max(seconds, precise)
        lost.update(title for title, _ in self._todo_counts - counts)
        self._todo_counts |= counts
        return sorted(lost)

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
    # 共用课程主页时，菜单的重新导航也要延续 To Do 已见的条目与点击记录。
    coverage: ReadCoverage | None = None
    allow_retry: bool = True

    def read(
        self, fn: Callable[Concatenate[Page, _P], _T], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T:
        return self.read_attempt(lambda page, _: fn(page, *args, **kwargs))

    def read_attempt(
        self, fn: Callable[Concatenate[Page, bool, _P], _T], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T:
        """第二个参数指示本次是否为重试，供目录页在最后一次读取时保留可用的链接。"""
        token = _coverage.set(self.coverage or ReadCoverage())
        try:
            try:
                return fn(self.page, False, *args, **kwargs)
            except PAGE_READ_ERRORS as exc:
                if not self.allow_retry or not is_transient(exc):
                    raise
            self.page.wait_for_timeout(_READ_RETRY_DELAY_MS)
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
    page: Page,
    read: Callable[[], _T | None],
    settled: bool,
    *,
    attempts: int = _DEFAULT_SNAPSHOT_ATTEMPTS,
) -> _T:
    """等待连续一致的完整快照。网络未空闲时多确认一帧，未就绪的帧打断连续计数。"""
    previous = None
    consecutive = 0
    for attempt in range(attempts):
        if attempt:
            page.wait_for_timeout(POLL_INTERVAL_MS)
        current = read()
        if current is not None:
            consecutive = consecutive + 1 if previous == current else 1
            if consecutive >= (2 if settled else 3):
                return current
        previous = current
    raise TransientReadError("页面未就绪或内容持续变化，无法确认读取完整")
