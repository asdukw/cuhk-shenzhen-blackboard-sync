"""合并各来源的待办与截止证据。仅在归属唯一时才将评分日期补给现有任务。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import replace

from bb_sync.blackboard.models import Course, DeadlineEvidence, DueItem
from bb_sync.core.deadline_time import dates_for, resolve_deadline
from bb_sync.core.due_identity import (
    EVENT_KINDS,
    grade_title_key,
    grade_title_keys,
    kind_label,
    legacy_label,
    task_title,
)


def _same_event(left: DueItem, right: DueItem) -> bool:
    """仅在同课程内比较。作业阶段、考试与作业不能仅因日期相同而合并。"""
    if not left.course_id or left.course_id != right.course_id:
        return False
    if left.kind in EVENT_KINDS or right.kind in EVENT_KINDS:
        # To Do 即使同名同日也不能替代考试公告，后续评分行只允许补交付日期。
        return bool(
            left.kind == right.kind
            and left.due_date
            and left.due_date == right.due_date
            and left.title.strip()
            and left.title.strip().casefold() == right.title.strip().casefold()
        )
    if left.content_id and right.content_id:
        return left.content_id == right.content_id
    title = task_title(left.title)
    return bool(title) and title == task_title(right.title)


def _join(primary: DueItem, extra: DueItem, *, content: bool = False) -> DueItem:
    """先保存两条原始依据，再选择展示名称和日期。课程内容入口提供稳定标识。"""
    title = extra.title if content and "todo" not in primary.sources else primary.title
    aliases = primary.aliases
    reasons = (*primary.review_reasons, *extra.review_reasons)
    if not content and task_title(primary.title) != task_title(extra.title):
        aliases = tuple(dict.fromkeys((*aliases, extra.title)))
        reasons += ("To Do 和公告名称不一致，请核对是否为同一份作业",)
    return resolve_deadline(
        replace(
            extra if content else primary,
            title=title,
            aliases=aliases,
            kind=primary.kind,
            due_date=primary.due_date or extra.due_date,
            due_text=primary.due_text if primary.due_date else extra.due_text or primary.due_text,
            sources=tuple(dict.fromkeys((*primary.sources, *extra.sources))),
            deadline_evidence=tuple(dict.fromkeys((*dates_for(primary), *dates_for(extra)))),
            review_reasons=tuple(dict.fromkeys(reasons)),
            evidence=tuple(dict.fromkeys((*primary.evidence, *extra.evidence))),
        )
    )


def _merge_content(merged: list[DueItem], entries: Collection[DueItem]) -> list[DueItem]:
    """同课同 ID 的入口只收一次。跨来源没有共有 ID 时，只允许双方唯一的标题匹配。"""
    content: list[DueItem] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        key = entry.course_id, entry.content_id
        if entry.content_id and key in seen:
            continue
        seen.add(key)
        content.append(entry if entry.sources else replace(entry, sources=("content",)))

    titles = Counter((c.course_id, task_title(c.title)) for c in content)
    for entry in content:
        title = task_title(entry.title)
        candidates = []
        for index, item in enumerate(merged):
            if item.course_id != entry.course_id or item.kind in EVENT_KINDS:
                continue
            if item.content_id:
                if item.content_id == entry.content_id:
                    candidates = [index]
                    break
            elif title and title == task_title(item.title):
                candidates.append(index)
        if not candidates:
            merged.append(entry)
            continue
        index = candidates[0]
        primary = merged[index]
        ambiguous = titles[entry.course_id, title] > 1 and not primary.content_id
        if ambiguous or len(candidates) != 1:
            merged.append(
                replace(entry, review_reasons=(*entry.review_reasons, "存在同名作业，请核对来源"))
            )
        else:
            merged[index] = _join(primary, entry, content=True)
    return merged


def _notice_key(item: DueItem) -> tuple[str, str]:
    return item.course_id, task_title(item.title)


def _collect_notices(announcement_items: list[DueItem], *, with_content: bool) -> list[DueItem]:
    """折叠公告页中的重复场次，同一作业保留所有日期证据。"""
    notices: list[DueItem] = []
    seen: dict[tuple[str, str], int] = {}
    for raw in announcement_items:
        notice = (
            replace(raw, sources=("announcement",)) if with_content and not raw.sources else raw
        )
        # 多批公告可能重复包含同一条记录。标题不同的考试即使同日也分别保留。
        if notice.kind in EVENT_KINDS and notice in notices:
            continue
        key = _notice_key(notice)
        if notice.kind == "assignment" and key[1] and notice.deadline_evidence:
            if key in seen:
                index = seen[key]
                notices[index] = _join(notices[index], notice)
                continue
            seen[key] = len(notices)
        notices.append(notice)

    return notices


def _legacy_match(notice: DueItem, notices: list[DueItem], merged: list[DueItem]) -> list[int]:
    """早期两套作业编号只兼容同日一对一、无来源的旧记录。"""
    if (
        notice.kind != "assignment"
        or not notice.course_id
        or not notice.due_date
        or legacy_label(notice) != "homework assignment"
    ):
        return []
    day = (notice.course_id, notice.due_date)
    same_notices = [
        a for a in notices if (a.course_id, a.due_date) == day and a.kind == "assignment"
    ]
    same_tasks = [
        i for i, t in enumerate(merged) if (t.course_id, t.due_date) == day and t.kind == "task"
    ]
    if (
        len(same_notices) == len(same_tasks) == 1
        and legacy_label(merged[same_tasks[0]]) == "assignment"
    ):
        return same_tasks
    return []


def merge_due_items(
    todo_items: list[DueItem],
    announcement_items: list[DueItem],
    content_items: Collection[DueItem] = (),
) -> list[DueItem]:
    """汇总三类任务。同一作业在多份公告中改期时保留每份日期证据。"""
    merged = [
        replace(x, sources=("todo",)) if content_items and not x.sources else x for x in todo_items
    ]
    notices = _collect_notices(announcement_items, with_content=bool(content_items))
    unmatched = []
    for notice in notices:
        indices = [i for i, t in enumerate(merged) if _same_event(notice, t)]
        if not indices:
            indices = _legacy_match(notice, notices, merged)
        if len(indices) == 1:
            i = indices[0]
            merged[i] = _join(merged[i], notice)
        else:
            unmatched.append(notice)
    merged.extend(unmatched)
    return _merge_content(merged, content_items) if content_items else merged


def _mark_event_conflicts(
    course: Course, merged: list[DueItem], label: str, record: DeadlineEvidence
) -> list[str]:
    """保留同名考试或测验的举行日，在它和评分记录两边标记日期差异。"""
    notes = []
    for i, event in enumerate(merged):
        if event.course_id != course.bb_id or event.kind not in EVENT_KINDS:
            continue
        if not label or grade_title_key(course, event.title) != label:
            continue
        if not event.due_date or event.due_date == record.day:
            continue
        note = (
            f"同名{kind_label(event.kind)}举行日 {event.due_date}，"
            f"My Grades 截止日 {record.day or '未知'}，请分别核对"
        )
        notes.append(note)
        merged[i] = replace(
            event, review_reasons=tuple(dict.fromkeys((*event.review_reasons, note)))
        )
    return notes


def _standalone_grade(
    course: Course, title: str, record: DeadlineEvidence, notes: list[str], *, ambiguous: bool
) -> DueItem:
    """评分记录不能唯一归属时，作为独立候选显示。"""
    reason = (
        "My Grades 存在同名候选，请核对归属" if ambiguous else "仅在 My Grades 找到，请核对作业入口"
    )
    return resolve_deadline(
        DueItem(
            course.bb_id,
            course.code,
            course.title,
            title,
            None,
            source_url=record.url,
            review_reasons=tuple(dict.fromkeys(notes)) or (reason,),
        ),
        record,
    )


def merge_grade_deadlines(
    course: Course,
    items: list[DueItem],
    rows: list[tuple[str, DeadlineEvidence]],
    *,
    unverified_native: Collection[str] = (),
) -> list[DueItem]:
    """只在本课程内按唯一名称补日期。遇到重名保留候选，禁止按行序号猜测。"""
    merged = list(items)

    names = [grade_title_keys(course, title) for title, _ in rows]
    counts = Counter(k for keys in names for k in keys)
    tasks = {}
    for i, task in enumerate(items):
        if task.course_id != course.bb_id or task.kind in EVENT_KINDS:
            continue
        tasks[i] = grade_title_keys(course, task.title)
        if task.content_snapshot and task.content_snapshot.original_title:
            tasks[i] |= grade_title_keys(course, task.content_snapshot.original_title)
    for (title, record), keys in zip(rows, names, strict=True):
        label = grade_title_key(course, title)
        unique = not record.grade_title_ambiguous and all(counts[k] == 1 for k in keys)
        indices = [i for i, aliases in tasks.items() if aliases & keys]
        notes = _mark_event_conflicts(course, merged, label, record)
        if len(indices) == 1 and unique and label:
            i = indices[0]
            task = items[i]
            exact_native = (
                task.provider == "blackboard"
                and task.content_id
                and task.content_snapshot
                and task.content_snapshot.original_title == title
            )
            # 同一入口的原名和显示名也不能分别接收两行不同的成绩日期。
            other_rows = any(counts[k] for k in tasks[i] - keys)
            if (
                not other_rows
                and task.content_id not in unverified_native
                and (exact_native or grade_title_key(course, task.title) == label)
            ):
                merged[i] = resolve_deadline(
                    replace(
                        task,
                        grade_title=title,
                        review_reasons=tuple(dict.fromkeys((*task.review_reasons, *notes))),
                    ),
                    record,
                )
                continue
        merged.append(
            _standalone_grade(course, title, record, notes, ambiguous=bool(indices) or not unique)
        )
    return merged


def conflict_count(items: Collection[DueItem]) -> int:
    """带来源分歧标注的待办数量。"""
    return sum(1 for item in items if item.aliases)


def conflict_note(items: Collection[DueItem]) -> str | None:
    """汇总行里的一句分歧提示；没有分歧时返回 None。"""
    count = conflict_count(items)
    if not count:
        return None
    return f"发现 {count} 处来源分歧（已在 due.md 括号中标注）"
