"""待办的公开入口。仅在扫描完整并通过历史复核后，才以原子替换更新清单。"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from bb_sync.blackboard.models import Course, DueFileStatus, DueItem, EventChange
from bb_sync.core.due_format import BLOCK_BEGIN, BLOCK_END, MANUAL_NOTE, UPDATE_LINE_PREFIX
from bb_sync.core.due_history import (
    covers_pending,
    covers_previous,
    manual_content,
    pending_announcements,
    pending_content_by_course,
    pending_content_details,
    pending_todos,
    read_previous,
    restore_checks,
)
from bb_sync.core.due_history_content import PendingContent
from bb_sync.core.due_history_notices import (
    NoticeKeys,
    announcement_keys,
    missing_announcements,
    observed_notices,
)
from bb_sync.core.due_history_todos import PendingTodos
from bb_sync.core.due_identity import (
    content_task_title,
    grade_title_key,
    grade_title_keys,
    kind_label,
)
from bb_sync.core.due_markdown import (
    build_due_markdown,
    display_date,
    display_title,
    relative_due,
    sort_due_items,
)
from bb_sync.core.due_merge import (
    conflict_count,
    conflict_note,
    merge_due_items,
    merge_grade_deadlines,
)
from bb_sync.core.errors import BbSyncError


def _without_timestamp(text: str) -> str:
    """去掉头部的更新时间行，用于判断待办内容本身有没有变化。"""
    return "\n".join(line for line in text.splitlines() if not line.startswith(UPDATE_LINE_PREFIX))


def _replace_file(path: Path, content: str) -> None:
    """同目录写完再替换，避免写到一半产生残缺清单。"""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as tmp:
            pending = Path(tmp.name)
            tmp.write(content)
        if path.exists():
            pending.chmod(path.stat().st_mode)
        pending.replace(path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def write_due_markdown(
    path: Path,
    courses: list[Course],
    items: list[DueItem],
    *,
    failed: int = 0,
    today: date | None = None,
    generated_at: datetime | None = None,
) -> bool:
    """保持原来的布尔接口，只有实际更新文件才返回 True。"""
    status = update_due_markdown(
        path, courses, items, failed=failed, today=today, generated_at=generated_at
    )
    return status == DueFileStatus.WRITTEN


def update_due_markdown(
    path: Path,
    courses: list[Course],
    items: list[DueItem],
    *,
    failed: int = 0,
    dry_run: bool = False,
    event_changes: Mapping[str, Collection[EventChange]] | None = None,
    today: date | None = None,
    generated_at: datetime | None = None,
) -> DueFileStatus:
    """扫描完整且覆盖原清单时才允许更新。复核原因同步回传入列表，供两个命令展示。"""
    if failed or not courses:
        return DueFileStatus.SKIPPED_INCOMPLETE
    previous = read_previous(path)
    course_ids = {c.bb_id for c in courses}
    if not covers_previous(previous, course_ids):
        return DueFileStatus.SKIPPED_SCOPE
    # 扫描期间清单可能已更新，落盘前重新核对。用户已勾选的撤下任务可以正常退出清单。
    if not covers_pending(previous, items, today, event_changes):
        return DueFileStatus.SKIPPED_INCOMPLETE
    done = restore_checks(courses, items, previous)
    if dry_run:
        return DueFileStatus.DRY_RUN

    content = build_due_markdown(
        courses,
        items,
        today=today,
        generated_at=generated_at,
        done=done,
        event_changes=event_changes,
    )
    scope = f"<!-- bb-sync:courses {' '.join(sorted(course_ids))} -->"
    managed = f"{BLOCK_BEGIN}\n{content.rstrip()}\n{scope}\n{BLOCK_END}"
    manual = manual_content(previous)
    if manual:
        managed = f"{managed}\n\n{MANUAL_NOTE}\n\n{manual}"
    managed += "\n"
    if previous and _without_timestamp(previous) == _without_timestamp(managed):
        return DueFileStatus.UNCHANGED
    try:
        _replace_file(path, managed)
    except OSError as exc:
        raise BbSyncError(f"无法更新待办 {path}（{exc}）") from exc
    return DueFileStatus.WRITTEN


__all__ = [
    "NoticeKeys",
    "PendingContent",
    "PendingTodos",
    "announcement_keys",
    "build_due_markdown",
    "conflict_count",
    "conflict_note",
    "content_task_title",
    "display_date",
    "display_title",
    "grade_title_key",
    "grade_title_keys",
    "kind_label",
    "merge_due_items",
    "merge_grade_deadlines",
    "missing_announcements",
    "observed_notices",
    "pending_announcements",
    "pending_content_by_course",
    "pending_content_details",
    "pending_todos",
    "relative_due",
    "sort_due_items",
    "update_due_markdown",
    "write_due_markdown",
]
