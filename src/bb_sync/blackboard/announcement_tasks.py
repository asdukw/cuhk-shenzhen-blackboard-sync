"""合并公告内的作业截止依据，解析测验与考试场次并处理改期。"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, timedelta

from bb_sync.blackboard import events
from bb_sync.blackboard.announcement_text import (
    PROJECT_SCOPE,
    clean_announcement_text,
    extract_assignment_deadlines,
    plain_announcement_text,
)
from bb_sync.blackboard.content_text import body_evidence
from bb_sync.blackboard.models import (
    PAST_EVENT_RETENTION_DAYS,
    Course,
    DeadlineEvidence,
    DueItem,
    EventChange,
)
from bb_sync.core.deadline_text import event_dates, find_dated_parts, find_dates
from bb_sync.core.deadline_time import content_day, resolve_deadline
from bb_sync.core.submission import PAPER_RE

_EVALUATION_RE = re.compile(r"\b(?:CTE|teaching evaluation)\b|评教", re.I)

_VIDEO_NOTE = "公告未给出视频对应的作业入口，请核对视频要求及提交状态"


def parse_announcement_date(text: str, *, reference: date | None = None) -> date | None:
    """解析公告文本里的第一个日期；缺年份时用 reference（默认今天）补全。"""
    if not text:
        return None
    dates = find_dates(text, reference or date.today())
    return dates[0][1] if dates else None


def _project_references(items: list[DueItem]) -> list[DueItem]:
    """公告明确写出组合入口时，将同项目同日的报告简称作为补充依据。

    只在本课程公告内部比对。入口名、项目名和交付物都必须匹配，候选不唯一
    时保留各行，不把同日的视频或其他项目并入报告。
    """
    result = list(items)
    linked: set[int] = set()
    for index, item in enumerate(items):
        if item.kind != "assignment" or not item.due_date:
            continue
        scope, sep, name = item.title.partition(" · ")
        if not sep or not PROJECT_SCOPE.fullmatch(scope) or not PAPER_RE.fullmatch(name):
            continue
        destination = re.compile(
            rf"{re.escape(scope)}\s*[-–—:：]\s*{re.escape(name)}(?:\s+(?:and|&)\s+.+)?", re.I
        )
        candidates = [
            n
            for n, other in enumerate(items)
            if other.kind == "assignment"
            and other.due_date == item.due_date
            and destination.fullmatch(other.title)
        ]
        if len(candidates) == 1:
            n = candidates[0]
            target = result[n]
            result[n] = replace(
                target,
                evidence=tuple(dict.fromkeys((*target.evidence, *item.evidence))),
                deadline_evidence=tuple(
                    dict.fromkeys((*target.deadline_evidence, *item.deadline_evidence))
                ),
            )
            linked.add(index)
    return [item for i, item in enumerate(result) if i not in linked]


def parse_announcement_due_items(
    entries: list[dict[str, str]],
    course: Course,
    *,
    today: date | None = None,
    changes: list[EventChange] | None = None,
) -> list[DueItem]:
    """把公告里可预期的日期整理成待办条目。

    两类来源：

    - **测验 / 考试**：先逐场匹配编号和日期，再分别过滤过期事件；
    - **作业截止**：识别作业编号、项目阶段、论文或报告名。只有提交动作、
      交付对象和期限而缺少可靠名称时，保留原文并标为待核对。

    七天回看限制仅适用于测验和考试，已过期的明确作业日期仍用于核对历史记录。
    """
    day = today or date.today()
    oldest = day - timedelta(days=PAST_EVENT_RETENTION_DAYS)
    schedule = events.Schedule()
    items: list[DueItem] = []
    seen: dict[tuple[str, date | None, str], int] = {}
    for entry in entries:
        title = clean_announcement_text(str(entry.get("title") or "")).replace("\n", " ").strip()
        body = clean_announcement_text(str(entry.get("body_markdown") or entry.get("body") or ""))
        if not title and not body:
            continue
        posting = find_dated_parts(str(entry.get("posted_on") or ""), day)
        posted = posting[0][1] if posting else None

        if not _EVALUATION_RE.search(title):
            schedule.read(
                plain_announcement_text(title),
                plain_announcement_text(body),
                posted,
                lambda text, reference=posted or day: event_dates(text, reference),
                len(items),
            )

        # 同一公告里的同名交付物先收齐日期再去重，以免不同日期的同一时刻互相覆盖。
        assignments: dict[tuple[str, bool], list[DeadlineEvidence]] = {}
        for label, deadline in extract_assignment_deadlines(title, body, posted or day):
            due_date = deadline.day
            if due_date and deadline.year_inferred:
                if posting and not posting[0][2]:
                    deadline = replace(deadline, year_inferred=False)
                else:
                    due_date = content_day(course.title, day, due_date)
                    deadline = replace(deadline, day=due_date)
            # 相同的 Reminder 标题可能对应不同交付物，不可仅按公告标题合并勾选。
            name = label or f"未命名提交 · {deadline.text}"
            assignments.setdefault((name, label is None), []).append(deadline)
        for (label, uncertain), stamps in assignments.items():
            days = {stamp.day for stamp in stamps}
            due_date = stamps[0].day if len(days) == 1 else None
            for stamp in stamps:
                _append_announcement_item(
                    items,
                    seen,
                    course,
                    label,
                    due_date,
                    "assignment",
                    stamp,
                    title,
                    uncertain=uncertain,
                )
    # 在去重和回看过滤之前先处理改期。较早的场次过期不应影响后面的编号与日期。
    for position, event in reversed(schedule.resolve(oldest, changes)):
        items.insert(
            position,
            DueItem(
                course.bb_id,
                course.code,
                course.title,
                event.title,
                event.day,
                kind=event.kind,
                sources=("announcement",),
            ),
        )
    return [resolve_deadline(item) for item in _project_references(items)]


def _append_announcement_item(
    items: list[DueItem],
    seen: dict[tuple[str, date | None, str], int],
    course: Course,
    label: str,
    due_date: date | None,
    kind: str,
    deadline: DeadlineEvidence | None = None,
    title: str = "",
    *,
    uncertain: bool = False,
) -> None:
    """同日同名作业只列一次，但保留不同公告的时间依据，避免漏掉时刻冲突。"""
    key = (kind, due_date, label.casefold())
    evidence = (plain_announcement_text(title)[:240],) if title else ()
    video = label.endswith(" · 视频提交")
    if key in seen:
        index = seen[key]
        item = items[index]
        if deadline and (video or " · " in label and PROJECT_SCOPE.match(label)):
            # 同一项目可能有多条不同交付说明，不按时间去重原文。
            items[index] = replace(
                item,
                evidence=tuple(dict.fromkeys((*item.evidence, *evidence))),
                deadline_evidence=tuple(dict.fromkeys((*item.deadline_evidence, deadline))),
            )
            return
        # 标题常只有日期，正文才有时刻。同日同名的重复说明优先保留含时刻的原句。
        by_time = {
            (stamp.day, stamp.time, stamp.clock_unparsed): stamp for stamp in item.deadline_evidence
        }
        if deadline:
            when = deadline.day, deadline.time, deadline.clock_unparsed
            prior = by_time.get(when)
            if not prior or (prior.year_inferred and not deadline.year_inferred):
                by_time[when] = deadline
            if any(day == deadline.day and clock for day, clock, _ in by_time):
                by_time.pop((deadline.day, "", False), None)
        items[index] = replace(
            item,
            evidence=tuple(dict.fromkeys((*item.evidence, *evidence))),
            deadline_evidence=tuple(by_time.values()),
        )
        return
    seen[key] = len(items)
    reasons = ("公告未明确作业名称，请核对交付要求",) if uncertain else ()
    if video:
        reasons = (_VIDEO_NOTE,)
    items.append(
        DueItem(
            course_id=course.bb_id,
            course_code=course.code,
            course_title=course.title,
            title=label,
            due_date=due_date,
            kind=kind,
            sources=("announcement",),
            evidence=evidence,
            deadline_evidence=(deadline,) if deadline else (),
            review_reasons=reasons,
        )
    )


def announcement_evidence(body: str) -> tuple[str, ...]:
    """按类型记录单页重绘前后需要保留的场次和作业数。"""
    text = plain_announcement_text(body)
    signals = body_evidence(text)
    if "date" not in signals:
        return signals

    # 同日的课程和测验、并列作业都可能共用一个日期。按正文实际安排分类型计数，
    # 同一任务的重复提醒只算一次，跨帧不固定名称或日期，允许改写和改期。
    reference = date.today()
    schedule = events.Schedule()
    # 固定中性标题，避免同日无编号场次因提醒措辞不同而重复计数。
    schedule.read("公告", text, None, lambda part: event_dates(part, reference), 0)
    kinds = [event.kind for _, event in schedule.resolve(date.min, None)]
    if "action" in signals:
        labels = {
            re.sub(r"[\s#]+", "", label.casefold())
            for label, _ in extract_assignment_deadlines("", text, reference)
            if label
        }
        kinds.extend("assignment" for _ in labels)
    return (*signals, *kinds)
