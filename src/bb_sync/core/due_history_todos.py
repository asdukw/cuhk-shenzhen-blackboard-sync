"""按课程和任务身份核对 To Do、成绩记录及多来源合并的截止证据。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date

from bb_sync.blackboard.models import Course, DeadlineEvidence, DueItem
from bb_sync.core.deadline_time import SOURCE_NAMES, clock_coverage, dates_for, extract_times
from bb_sync.core.due_format import (
    ALIAS_NOTE_RE,
    GRADE_ONLY_LINE,
    NOTICE_KINDS,
    conflict_dates,
    escape_markdown,
    managed_rows,
)
from bb_sync.core.due_identity import EVENT_KINDS, grade_title_key, grade_title_keys, task_title


@dataclass(frozen=True)
class _TodoRow:
    title: str  # 保留转义后的原名，区分同一规范名下的 Assignment 1 和 HW 1
    day: date | None
    clocks: tuple[int, int] = (0, 0)

    @classmethod
    def from_item(cls, item: DueItem) -> _TodoRow:
        title = escape_markdown(item.title)
        if "todo" in item.sources and (item.deadline_evidence or len(item.sources) > 1):
            # 原始截止栏的 TBD 也有意义。不能让成绩页或 Content 补出的日期改变该行身份。
            records = [e for e in item.deadline_evidence if e.source == "todo"]
            days = {e.day for e in records}
            day = next(iter(days)) if len(days) == 1 else None
            return cls(title, day, clock_coverage(e.time for e in records))
        # 唯一来源迁移可接受明确的改期，但交付区间的起点只是排序依据。
        if "grades" in item.sources:
            records = [e for e in item.deadline_evidence if e.source != "grades" and e.day]
            if not any(e.day == item.due_date for e in records):
                return cls(title, None)
            return cls(
                title,
                item.due_date,
                clock_coverage(e.time for e in records if e.day == item.due_date),
            )
        return cls(title, item.due_date, clock_coverage([item.due_time]))


def _covers_todos(
    required: list[_TodoRow], reserved: list[_TodoRow], current: list[_TodoRow]
) -> bool:
    """同课同规范标题下，每条新记录只能使用一次。先匹配原名，再考虑等价名称。"""
    available = current.copy()
    pending = required.copy()
    retired = reserved.copy()
    for exact in (True, False):
        for group in (retired, pending):
            for old in group.copy():
                matches = [
                    row
                    for row in available
                    if row.day == old.day and (not exact or row.title == old.title)
                ]
                if not matches:
                    continue
                # 不能猜测多个别名中哪一行是原任务，或把已完成项的时刻借给未完成项。
                if len(set(matches)) != 1:
                    return False
                row = matches[0]
                if (
                    group is pending
                    and old.day
                    and any(a > b for a, b in zip(old.clocks, row.clocks, strict=True))
                ):
                    return False
                available.remove(row)
                group.remove(old)
        if exact and retired:
            # 同一个规范标题下可能同时存在多个原名。优先识别原名改期，避免已勾选的
            # Assignment 1 改期后冒充 HW 1，也避免 HW 1 改期到旧日期时被误扣。
            retired_only = {r.title for r in retired} - {r.title for r in pending}
            available = [r for r in available if r.title not in retired_only]
            for old in sorted(pending, key=lambda r: r.day is None):
                match = next(
                    (r for r in available if r.title == old.title and (r.day or not old.day)), None
                )
                if match:
                    available.remove(match)
                    pending.remove(old)

    # 同日行已逐个消耗。余下允许改期和给待定项补日期，不能把明确日期改为待定。
    return len(available) >= len(pending) and sum(r.day is not None for r in available) >= sum(
        r.day is not None for r in pending
    )


@dataclass
class _MixedTask:
    """无 Content ID 的合并行。汇总日期不能当作每个来源都提供的日期。"""

    name: str
    sources: set[str]
    day: date | None
    clock: str
    conflict: dict[str, list[tuple[date, str]]]
    clock_sources: set[str]
    undated: set[str]

    def lost_evidence(self, source: str, records: Collection[DeadlineEvidence]) -> bool:
        """冲突双方可各自改期，但每一方都要给出日期，且同日不能丢失时刻。"""
        old = self.conflict.get(source)
        dates = [e for e in records if e.source == source and e.day]
        if not old:
            if not self.day or self.conflict:
                return False
            if not dates:
                return source not in self.undated
            return source in self.clock_sources and all(
                e.day == self.day and len(e.time) < len(self.clock) for e in dates
            )
        if not dates:
            return True
        for day in {d for d, _ in old}:
            current = [e.time for e in dates if e.day == day]
            prior = clock_coverage(t for d, t in old if d == day)
            if current and any(a > b for a, b in zip(prior, clock_coverage(current), strict=True)):
                return True
        return False

    def missing(self, item: DueItem | None) -> set[str]:
        if item is None:
            return self.sources - {"grades"}
        records = dates_for(item)
        if self.conflict:
            return {s for s in self.conflict if self.lost_evidence(s, records)}
        if self.day:
            if not item.due_date and not item.date_conflict:
                return self.sources - {"grades"}
            expected = self.sources - self.undated - {"grades"}
            if expected and {e.source for e in records if e.day} == {"grades"}:
                return expected
            if self.day == item.due_date and len(self.clock) > max(
                (len(e.time) for e in records if e.day == self.day), default=len(item.due_time)
            ):
                return self.sources - {"grades"}
        return set()


def _mixed_task(
    name: str, badge: str, detail: str, day: date | None, clock: str
) -> _MixedTask | None:
    # 旧清单仅在含成绩时展示来源行。普通 To Do 合并公告后只有公告摘录，没有【作业】。
    label = re.search(r"^  - 来源 · (.+)$", detail, re.M)
    names = label[1].split("、") if label else []
    sources = {s for s, text in SOURCE_NAMES.items() if text in names}
    if not badge and not label and re.search(r"^  - 公告 · ", detail, re.M):
        sources = {"todo", "announcement"}
    if len(sources) < 2 or not sources <= {"todo", "announcement", "grades"}:
        return None
    conflict = {s: dates for s in sources if (dates := conflict_dates(detail, s))}
    # 无冲突时原文只用于选择需要复查的页面，最终精度仍按合并后的实际证据判断。
    clocks = set()
    if clock:
        for source in sources:
            texts = re.findall(rf"^  - {SOURCE_NAMES[source]} · (.*)$", detail, re.M)
            if any(clock in extract_times(text) for text in texts):
                clocks.add(source)
        if not clocks and "todo" in sources:
            clocks.add("todo")
    review = next(
        (line for line in detail.splitlines() if line.startswith("  - **待核对** · ")), ""
    )
    undated = {s for s in sources if f"{SOURCE_NAMES[s]} 的日期待确认" in review}
    return _MixedTask(name, sources, day, clock, conflict, clocks, undated)


@dataclass
class PendingTodos:
    """按课程、规范标题分组，保留各条原名、原始日期和同日时刻精度。"""

    required: dict[str, list[_TodoRow]] = field(default_factory=dict)
    reserved: dict[str, list[_TodoRow]] = field(default_factory=dict)
    other: set[str] = field(default_factory=set)
    content_ids: set[str] = field(default_factory=set)
    mixed: dict[str, _MixedTask] = field(default_factory=dict)
    grades: list[_TodoRow] = field(default_factory=list)
    checked_grades: set[tuple[str, date]] = field(default_factory=set)
    content_dates: dict[str, tuple[str, _TodoRow]] = field(default_factory=dict)

    def _missing_grades(
        self, rows: list[_TodoRow], *, standalone: Collection[_TodoRow] = ()
    ) -> list[str]:
        """先核对同日的评分证据，再允许剩余独立项改期。每条记录只用一次。"""
        available = [(r, False) for r in rows] + [(r, True) for r in standalone]
        unmatched = []
        missing = []
        for old in sorted(self.grades, key=lambda r: r.clocks, reverse=True):
            same = [
                (r, single) for r, single in available if r.title == old.title and r.day == old.day
            ]
            if not same:
                unmatched.append(old.title)
                continue
            for row, single in same:
                if all(a <= b for a, b in zip(old.clocks, row.clocks, strict=True)):
                    available.remove((row, single))
                    break
            else:
                missing.append(old.title)
        # 迁移到原生入口的另一项、仍在的已勾选记录，都不能替代失踪的独立评分项。
        revised = Counter(
            r.title
            for r, single in available
            if single and r.day and (r.title, r.day) not in self.checked_grades
        )
        return missing + list((Counter(unmatched) - revised).elements())

    def recheck_source(self, source: str, items: Collection[DueItem]) -> bool:
        """首读按来源发现缺口，最终是否允许迁移留给合并后的核对。"""
        for origin, prior in self.content_dates.values():
            if source != origin:
                continue
            if not any(
                e.source == source
                and e.day
                and (e.day != prior.day or clock_coverage([e.time]) >= prior.clocks)
                for item in items
                if task_title(escape_markdown(item.title)) == prior.title
                for e in dates_for(item)
            ):
                return True
        for title, old in self.mixed.items():
            if source not in old.sources:
                continue
            matching = [
                t
                for t in items
                if t.kind not in EVENT_KINDS and task_title(escape_markdown(t.title)) == title
            ]
            if not matching or old.lost_evidence(
                source, [e for t in matching for e in dates_for(t)]
            ):
                return True
        return False

    def recheck_grades(self, course: Course, rows: list[tuple[str, DeadlineEvidence]]) -> bool:
        # Markdown 把课程号后的下划线转义了，需先还原再剥离课程前缀。
        names = [(escape_markdown(name).replace(r"\_", "_"), e) for name, e in rows]
        if self.grades and self._missing_grades(
            [
                _TodoRow(
                    grade_title_key(course, name),
                    e.day,
                    clock_coverage(extract_times(e.text) or [e.time]),
                )
                for name, e in names
                if e.day
            ]
        ):
            return True
        for old in self.mixed.values():
            if "grades" not in old.sources:
                continue
            title = old.name.replace(r"\_", "_")
            keys = grade_title_keys(course, title)
            matches = [(name, e) for name, e in names if grade_title_keys(course, name) & keys]
            if (
                len(matches) != 1
                or grade_title_key(course, matches[0][0]) != grade_title_key(course, title)
                or matches[0][1].grade_title_ambiguous
                or old.lost_evidence("grades", [matches[0][1]])
            ):
                return True
        return False

    def missing_mixed(self, course_id: str, items: Collection[DueItem]) -> dict[str, list[str]]:
        """核对同课的唯一任务。独立成绩行、同名测验或分散在不同条目中的证据不能补缺。"""
        missing: dict[str, list[str]] = defaultdict(list)
        if self.grades:
            standalone, merged = [], []
            for task in items:
                if task.course_id != course_id or "grades" not in task.sources:
                    continue
                records = [e for e in dates_for(task) if e.source == "grades" and e.day]
                if not records:
                    continue
                course = Course(course_id, task.course_code)
                name = escape_markdown(task.grade_title or task.title).replace(r"\_", "_")
                row = _TodoRow(
                    grade_title_key(course, name),
                    records[0].day,
                    clock_coverage(e.time for e in records),
                )
                (standalone if task.sources == ("grades",) else merged).append(row)
            if lost := self._missing_grades(merged, standalone=standalone):
                missing["grades"].extend(lost)
        for title, old in self.mixed.items():
            matching = [
                t
                for t in items
                if t.course_id == course_id
                and t.kind not in EVENT_KINDS
                and task_title(escape_markdown(t.title)) == title
                and t.content_id not in self.content_ids
                and (t.content_id or "todo" in t.sources or "announcement" in t.sources)
            ]
            item = matching[0] if len(matching) == 1 else None
            for source in sorted(old.missing(item)):
                missing[source].append(old.name)
        return dict(missing)

    def missing(self, course_id: str, items: Collection[DueItem]) -> list[str]:
        active: dict[str, list[_TodoRow]] = defaultdict(list)
        migrated: dict[str, list[_TodoRow]] = defaultdict(list)
        for item in items:
            if item.course_id != course_id or item.kind in EVENT_KINDS:
                continue
            row = _TodoRow.from_item(item)
            title = task_title(row.title)
            if title not in self.required:
                continue
            if "todo" in item.sources or (not item.sources and item.kind == "task"):
                active[title].append(row)
            elif title not in self.other and (item.content_id or "announcement" in item.sources):
                migrated[title].append(row)

        missing = []
        for title, required in self.required.items():
            # 只允许唯一旧项迁移到唯一新入口。评分记录和同名考试均不能作证。
            if len(required) == len(migrated[title]) == 1:
                active[title].extend(migrated[title])
            if not _covers_todos(required, self.reserved.get(title, []), active[title]):
                missing.append(required[0].title)
        return missing


def _external_date_source(detail: str, clocks: list[str]) -> str | None:
    """正文之外只有一个可复查的日期来源时，才重读该页。"""
    label = re.search(r"^  - 来源 · (.+)$", detail, re.M)
    sources = label[1].partition(" · ")[0].split("、") if label else []
    external = [s for s, text in SOURCE_NAMES.items() if text in sources and s != "content"]
    if (
        len(external) == 1
        and external[0] in ("announcement", "todo")
        and f"{SOURCE_NAMES[external[0]]} 的日期待确认" not in detail
        and not any(
            clock in extract_times(text)
            for text in detail.splitlines()
            if text.startswith(("  - 时间原文 · ", "  - ["))
            for clock in clocks
        )
    ):
        return external[0]
    return None


def parse_pending_todos(markdown: str, today: date) -> dict[str, PendingTodos]:
    """恢复 To Do、独立成绩与合并任务。课程范围按链接中的 ID 区分。"""
    groups: dict[str, PendingTodos] = defaultdict(PendingTodos)
    for row in managed_rows(markdown):
        detail = row.detail
        group = groups[row.course_id]
        if row.content_id:
            group.content_ids.add(row.content_id)
        if NOTICE_KINDS.get(row.badge) in EVENT_KINDS:
            continue
        name = ALIAS_NOTE_RE.sub("", row.title)
        title = task_title(name)
        day = row.day
        clocks = list(extract_times(row.relative)) if day and row.relative else []
        if not row.content_id and detail.partition("\n")[0].rstrip() == GRADE_ONLY_LINE:
            # 独立评分行不占同名 To Do 的迁移名额，但其未完成日期仍需逐条核对。
            if day:
                course = Course(row.course_id, row.course)
                key = grade_title_key(course, name.replace(r"\_", "_"))
                if not row.checked:
                    group.grades.append(_TodoRow(key, day, clock_coverage(clocks)))
                else:
                    group.checked_grades.add((key, day))
            continue
        if row.content_id or row.badge or re.search(r"^  - (?:来源|公告) · ", detail, re.M):
            group.other.add(title)
            # 仅在正文之外有唯一可复查的日期来源时重读该页。最终保护仍按内容 ID
            # 和全部来源核对，不能用标题判断一项作业是否已撤下。
            if (
                row.content_id
                and not row.checked
                and day
                and (clocks or "  - Content 交付区间 · " in detail)
                and (source := _external_date_source(detail, clocks))
            ):
                group.content_dates[row.content_id] = (
                    source,
                    _TodoRow(title, day, clock_coverage(clocks)),
                )
            if not row.content_id and not row.checked:
                mixed = _mixed_task(name, row.badge, detail, day, max(clocks, key=len, default=""))
                if mixed:
                    group.mixed[title] = mixed
            continue
        # 同日时刻冲突时，标题行不显示时刻，只能从 To Do 原始证据核对。
        for text in re.findall(r"^  - To Do · (.*)$", detail, re.M):
            clocks.extend(extract_times(text))
        retired = row.checked or (day and day < today)
        target = group.reserved if retired else group.required
        target.setdefault(title, []).append(_TodoRow(name, day, clock_coverage(clocks)))
    return {
        cid: group
        for cid, group in groups.items()
        if group.required or group.mixed or group.grades or group.content_dates
    }
