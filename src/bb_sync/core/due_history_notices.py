"""核对未完成公告、独立测验和考试的场次、改期及取消。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta

from bb_sync.blackboard.models import PAST_EVENT_RETENTION_DAYS, DueItem, EventChange
from bb_sync.core.deadline_time import (
    clock_coverage,
    dates_for,
    extract_time,
    extract_times,
    has_unparsed_clock,
)
from bb_sync.core.due_format import (
    ALIAS_NOTE_RE,
    NOTICE_KINDS,
    conflict_dates,
    escape_markdown,
    former_notice_titles,
    managed_rows,
)
from bb_sync.core.due_identity import EVENT_KINDS, KIND_LABELS, task_title
from bb_sync.core.submission import RESULT_RELEASE

# 同课的同名事件可能有多场。保留重数，允许改期，但不能用同日的其他任务顶替。
NoticeKeys = Counter[tuple[str, str]]


@dataclass(frozen=True)
class PendingNotice:
    kind: str
    title: str
    excerpts: frozenset[str]
    day: date | None = None
    checked: bool = False
    timed: bool = False
    result_excerpt: str = ""
    seconds: bool = False


def _notice_title(kind: str, title: str) -> str:
    """测验与考试须按完整标题比对，不能套用作业编号或项目阶段别名。"""
    return title.strip().casefold() if kind in EVENT_KINDS else task_title(title)


def _missing_events(
    prior: list[PendingNotice], active: Counter[date | None], changes: set[EventChange]
) -> int:
    """先为同日旧场次预留位置，包括仍在列的已勾选项，再逐条核实变更。"""
    old = Counter(row.day for row in prior)
    for row in prior:
        if row.checked and active[row.day]:
            active[row.day] -= 1
    pending = Counter(row.day for row in prior if not row.checked)
    unmatched = pending - active
    spare = active - pending
    if not changes:
        # 兼容仅修订日期、未写“改期”的公告。
        return max(0, unmatched.total() - spare.total())
    for day, count in list(unmatched.items()):
        if day is None or old[day] != 1 or count != 1:
            continue
        matching = [c for c in changes if c.old_date == day or (not c.old_date and len(prior) == 1)]
        if len(matching) != 1 or not matching[0].text.strip():
            continue
        change = matching[0]
        if change.cancelled:
            if change.old_date == day and not change.new_date:
                del unmatched[day]
        elif change.new_date and spare[change.new_date]:
            spare[change.new_date] -= 1
            del unmatched[day]
    return unmatched.total()


def observed_notices(items: Collection[DueItem]) -> list[PendingNotice]:
    """将同轮首读的公告任务按旧清单的规则核对，不依赖磁盘上已有该记录。"""
    return [
        PendingNotice(
            item.kind,
            _notice_title(item.kind, escape_markdown(item.title)),
            frozenset(),
            item.due_date,
            timed=bool(item.due_time),
        )
        for item in items
    ]


def _lost_notice_times(
    course_id: str, expected: list[PendingNotice], items: Collection[DueItem]
) -> set[str]:
    """同一作业同日失去公告时刻须复查，不能借另一来源的时刻掩盖。改期可不再给出钟点。"""
    timed = {
        (r.title, r.day) for r in expected if r.timed and not r.checked and r.kind == "assignment"
    }
    if not timed:
        return set()
    lost = set()
    for item in items:
        if item.course_id != course_id or item.kind in EVENT_KINDS:
            continue
        title = _notice_title("assignment", escape_markdown(item.title))
        days = [e for e in dates_for(item) if e.source == "announcement" and e.day]
        if days and all((title, e.day) in timed and not e.time for e in days):
            # 仅当原公告逐字未变且唯一时刻确为成绩发布时间，才纠正旧版误记。
            if (
                len(days) == 1
                and not days[0].clock_unparsed
                and all(
                    r.result_excerpt and r.result_excerpt == escape_markdown(days[0].display_text)
                    for r in expected
                    if r.timed and r.title == title and r.day == days[0].day
                )
            ):
                continue
            lost.add(title)
    return lost


def _multiple_notice_dates(
    course_id: str, title: str, rows: list[PendingNotice], items: Collection[DueItem]
) -> bool:
    """旧版把不同截止日写成多行。新版允许合成一行，但每个日期仍需独立的公告依据。"""
    available: dict[date, list[str]] = defaultdict(list)
    for item in items:
        if item.course_id != course_id or item.kind in EVENT_KINDS:
            continue
        if _notice_title("assignment", escape_markdown(item.title)) != title:
            continue
        for record in dates_for(item):
            if record.source == "announcement" and record.day:
                available[record.day].append(record.time)
    for day in {r.day for r in rows if not r.checked}:
        if day is None or day not in available:
            return False
        old = [r for r in rows if r.day == day and not r.checked]
        distinct, precise = clock_coverage(available[day])
        if len(old) > max(1, distinct) or sum(r.timed for r in old) > distinct:
            return False
        if sum(r.seconds for r in old) > precise:
            return False
    return True


def _match_legacy_assignments(
    course_id: str,
    expected: list[PendingNotice],
    items: Collection[DueItem],
    required: NoticeKeys,
    missing: NoticeKeys,
) -> None:
    """按原文核实旧任务拆分后的所有交付物，每条新记录最多抵扣一行。"""
    remaining = [
        item
        for item in items
        if item.course_id == course_id
        and item.kind not in EVENT_KINDS
        and "announcement" in item.sources
        and ("assignment", task_title(escape_markdown(item.title))) not in required
    ]
    for row in expected:
        key = row.kind, row.title
        if row.checked or not missing[key] or not row.excerpts or required[key] != 1:
            continue
        matches = [item for item in remaining if row.title in former_notice_titles(item)]
        texts = {
            escape_markdown(e.display_text)
            for item in matches
            for e in item.deadline_evidence
            if e.source == "announcement"
        }
        if row.excerpts <= texts:
            del missing[key]
            remaining = [item for item in remaining if item not in matches]


def missing_announcements(
    course_id: str,
    expected: list[PendingNotice],
    items: Collection[DueItem],
    changes: Collection[EventChange] = (),
) -> NoticeKeys:
    """先保留精确匹配。旧项目拆分后，须在同课的新公告项中找齐原有摘录。

    不允许同一条新记录同时抵扣旧清单的两行。细分后的项目再丢掉某个阶段，
    不能由另一阶段的同名报告顶替。
    """
    required = Counter((row.kind, row.title) for row in expected if not row.checked)
    seen = announcement_keys(items).get(course_id, Counter())
    missing = required - seen
    for name in _lost_notice_times(course_id, expected, items):
        missing["assignment", name] = max(1, missing["assignment", name])
    for key in required:
        kind, title = key
        prior = [r for r in expected if (r.kind, r.title) == key]
        if kind not in EVENT_KINDS:
            # 原始公告与最终归并后的清单共用这一判断。重复的相同摘录不能补足另一日期。
            if len(prior) > 1 and all(r.day for r in prior):
                if _multiple_notice_dates(course_id, title, prior, items):
                    missing.pop(key, None)
                else:
                    missing[key] = max(1, missing[key])
            continue
        active = Counter(
            t.due_date
            for t in items
            if t.course_id == course_id
            and t.kind == kind
            and ("announcement" in t.sources or not t.sources)
            and _notice_title(kind, escape_markdown(t.title)) == title
        )
        revisions = {
            c
            for c in changes
            if c.kind == kind and _notice_title(kind, escape_markdown(c.title)) == title
        }
        if lost := _missing_events(prior, active, revisions):
            missing[key] = lost
        else:
            missing.pop(key, None)
    if missing:
        _match_legacy_assignments(course_id, expected, items, required, missing)
    return missing


def parse_pending_announcements(markdown: str, today: date) -> dict[str, list[PendingNotice]]:
    """已勾选行用于区分同名、不同日期的旧记录，不要求它们继续出现。"""
    pending: dict[str, list[PendingNotice]] = {}
    oldest = today - timedelta(days=PAST_EVENT_RETENTION_DAYS)
    for row in managed_rows(markdown):
        if row.content_id and row.marker_course_id != row.course_id:
            continue
        detail = row.detail
        checked = row.checked
        # 公告归并到 To Do、正文或成绩后，来源标识和类别可能变化。先核对冲突依据。
        stamps = conflict_dates(detail, "announcement")
        if len(stamps) > 1:
            title = _notice_title("assignment", ALIAS_NOTE_RE.sub("", row.title))
            pending.setdefault(row.course_id, []).extend(
                PendingNotice(
                    "assignment", title, frozenset(), d, checked, bool(t), seconds=len(t) > 5
                )
                for d, t in stamps
            )
            continue
        if row.content_id or re.search(r"^  - 来源 · ", detail, re.M):
            continue
        if not (kind := NOTICE_KINDS.get(row.badge)):
            continue
        day = row.day
        if kind in EVENT_KINDS and day and day < oldest:
            continue
        clock = re.search(r"(\d\d:\d\d(?::\d\d)?) · ", row.relative) if day else None
        title = _notice_title(kind, row.title)
        excerpts = frozenset()
        result_excerpt = ""
        if kind == "assignment":
            texts = re.findall(r"^  - 公告 · (.+)$", detail, re.M)
            if "project" in title or title.startswith("未命名提交 · "):
                excerpts = frozenset(texts)
            if clock and len(texts) == 1 and (release := RESULT_RELEASE.search(texts[0])):
                before = texts[0][: release.start()]
                if (
                    not extract_times(before)
                    and not has_unparsed_clock(texts[0])
                    and extract_time(texts[0][release.start() :]) == clock[1]
                ):
                    result_excerpt = texts[0]
        pending.setdefault(row.course_id, []).append(
            PendingNotice(kind, title, excerpts, day, checked, bool(clock), result_excerpt)
        )
    return pending


def announcement_keys(items: Collection[DueItem]) -> dict[str, NoticeKeys]:
    """按公告来源验收。汇入 To Do 或 Content 后，仍须有公告依据。"""
    result: dict[str, NoticeKeys] = {}
    for item in items:
        if "announcement" not in item.sources and (item.sources or item.kind not in KIND_LABELS):
            continue
        kind = item.kind if item.kind in EVENT_KINDS else "assignment"
        key = kind, _notice_title(kind, escape_markdown(item.title))
        result.setdefault(item.course_id, Counter())[key] += 1
    return result
