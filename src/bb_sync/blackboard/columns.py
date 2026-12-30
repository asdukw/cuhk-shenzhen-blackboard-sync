"""只读课程评分列，无法确认单页完整时由调用方改读作业详情。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from bb_sync.blackboard.models import BASE, Course
from bb_sync.browser.errors import is_target_closed
from bb_sync.core.errors import NetworkError, UsageError

_ID = re.compile(r"_[0-9]+_1")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_BEIJING = timezone(timedelta(hours=8))
_LIMIT = 100
_COLUMNS_TIMEOUT_MS = 10_000


@dataclass(frozen=True)
class GradeColumn:
    """同一课程下的评分列。总分等列可以没有内容 ID，作业也可以未设置日期。"""

    column_id: str
    content_id: str
    due_at: datetime | None
    raw: str


def _deadline(raw: str) -> datetime:
    # 不接受缺少时区或只有日期的值，避免以系统时区推断、补出午夜。
    if not _TIMESTAMP.fullmatch(raw):
        raise NetworkError("评分列截止时间格式不明确")
    try:
        return datetime.fromisoformat(raw).astimezone(_BEIJING)
    except (OverflowError, ValueError):
        raise NetworkError("评分列截止时间无效") from None


def _parse(data: object, course_id: str) -> list[GradeColumn]:
    if not isinstance(data, dict):
        raise NetworkError("评分列响应结构异常")
    rows, paging = data.get("results"), data.get("paging")
    if not isinstance(rows, list) or not isinstance(paging, dict):
        raise NetworkError("评分列缺少记录或分页信息")

    # 满页也可能是截断结果。只处理确定读全的单页，不访问服务端返回的分页链接。
    if (
        not all(type(paging.get(k)) is int for k in ("count", "offset", "limit"))
        or paging["offset"] != 0
        or paging["count"] != len(rows)
        or not len(rows) < paging["limit"] <= _LIMIT
        or any(paging.get(k) not in (None, "") for k in ("nextPage", "previousPage"))
        or any(paging.get(k, len(rows)) != len(rows) for k in ("total", "totalCount"))
    ):
        raise NetworkError("评分列无法确认已读全")

    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("courseId") != course_id:
            raise NetworkError("评分列课程归属异常")
        key, content, raw = row.get("id"), row.get("contentId"), row.get("dueDate")
        if not isinstance(key, str) or not _ID.fullmatch(key) or key in seen:
            raise NetworkError("评分列 ID 异常或重复")
        seen.add(key)
        if content is None:
            content = ""
        if not isinstance(content, str) or (content and not _ID.fullmatch(content)):
            raise NetworkError("评分列内容 ID 异常")
        if raw is None:
            raw = ""
        if not isinstance(raw, str):
            raise NetworkError("评分列截止时间类型异常")
        result.append(GradeColumn(key, content, _deadline(raw) if raw else None, raw))
    return result


def read_columns(page: Page, course: Course) -> list[GradeColumn]:
    """复用当前 BB 会话，只请求课程评分列，不访问个人成绩或回执。"""
    if not _ID.fullmatch(course.bb_id):
        raise UsageError("课程 ID 不合法，无法读取评分列")
    try:
        response = page.context.request.get(
            f"{BASE}/learn/api/v1/courses/{course.bb_id}/gradebook/columns",
            params={"limit": _LIMIT},
            headers={"Accept": "application/json", "Referer": f"{BASE}/"},
            max_redirects=0,
            timeout=_COLUMNS_TIMEOUT_MS,
        )
        try:
            mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if response.status != 200 or mime != "application/json":
                raise NetworkError("评分列接口不可用")
            try:
                data = response.json()
            except ValueError:
                raise NetworkError("评分列返回无效 JSON") from None
        finally:
            response.dispose()
    except PlaywrightError as exc:
        if is_target_closed(exc):
            raise
        raise NetworkError("评分列请求失败") from None
    return _parse(data, course.bb_id)
