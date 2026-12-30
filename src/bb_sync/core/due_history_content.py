"""核对旧清单中的课程正文、交付步骤、日期和冲突证据。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from bb_sync.blackboard.models import DueItem
from bb_sync.core.content_tasks import delivery_time_loss, missing_delivery, saved_content_steps
from bb_sync.core.deadline_time import SOURCE_NAMES, dates_for, extract_time
from bb_sync.core.due_format import CONTENT_MARK, RELATIVE_TIME_RE, conflict_dates, managed_content


@dataclass
class PendingContent:
    """按旧清单中的交付步骤与时间摘录核对信息是否减少，允许改期。"""

    window: bool = False
    rules: int = 0
    day: date | None = None
    delivery: list[str] = field(default_factory=list)
    excerpt: str = ""
    clock: str = ""
    external: set[str] = field(default_factory=set)
    conflict: bool = False
    conflict_sources: set[str] = field(default_factory=set)
    conflict_clocks: dict[tuple[str, date], int] = field(default_factory=dict)

    def reduced(self, item: DueItem, *, merged: bool = False) -> bool:
        if (
            (self.excerpt and not item.content_due_text)
            or missing_delivery(self.delivery, item)
            or self.rules > len(item.requirements)
        ):
            return True

        # 混合期限没有统一的主日期。独立成绩、公告等来源也不能替代正文中的某一步。
        mixed = False
        dated = False
        current = item.content_snapshot.steps if item.content_snapshot else ()
        if self.delivery or self.excerpt:
            previous = saved_content_steps(
                self.delivery, self.excerpt, self.day or date.today(), item.course_title
            )
            if delivery_time_loss(previous, current):
                return True
            windows = {(s.day, s.end) for s in current if s.end}
            mixed = len(windows) > 1 or bool(windows and any(not s.end for s in current))
            dated = any(not s.end and s.day == self.day for s in previous)
        if self.window and not (item.due_window or mixed):
            return True
        if not merged:
            return False
        return self._merged_reduced(item, mixed=mixed, dated=dated)

    def _merged_reduced(self, item: DueItem, *, mixed: bool, dated: bool) -> bool:
        """合并后的日期还要逐一核对其他来源和原时刻的精度。"""
        current = item.content_snapshot.steps if item.content_snapshot else ()
        # 各方修订到同一日期可解除冲突，丢失其中一种来源则不行。
        if self.conflict:
            records = dates_for(item)
            sources = {e.source for e in records if e.day}
            if mixed:
                sources.add("content")
            if not item.date_conflict and self.conflict_sources - sources:
                return True
            # 即使仍有别的日期冲突，同一来源留在原日的时刻也不能降级。
            for (source, day), precision in self.conflict_clocks.items():
                same_day = [e for e in records if e.source == source and e.day == day]
                if same_day and max(len(e.time) for e in same_day) < precision:
                    return True
        # 外部来源补出的单日不能退回正文区间。同日允许改时刻，但不能丢掉分钟或秒。
        # 时间冲突时主行不显示时刻，改用各来源保留的实际证据。
        if self.clock and self.day == item.due_date and len(item.due_time) < len(self.clock):
            records = [e for e in dates_for(item) if e.day]
            if not any(
                (e.day != self.day and e.source in self.external)
                or (e.day == self.day and len(e.time) >= len(self.clock))
                for e in records
            ):
                # 单日和区间并存时，单日时刻只保存在正文步骤中。
                return not any(
                    not s.end and s.day == self.day and len(s.time) >= len(self.clock)
                    for s in current
                )
        if self.day and not (item.due_date or item.date_conflict):
            # 仅在旧主日期有正文依据、且未依赖外部来源时允许新增区间。
            return not (mixed and dated and not self.external)
        return False


def _read_detail(active: PendingContent, line: str) -> None:
    """读取正文任务下的交付步骤、日期来源和冲突依据。"""
    if active.conflict:
        for key, label in SOURCE_NAMES.items():
            if line.startswith(f"  - {label} · "):
                active.conflict_sources.add(key)
    if line.startswith("  - Content 交付区间 · "):
        active.window = True
    elif line.startswith("  - 来源 · "):
        sources = line.removeprefix("  - 来源 · ").partition(" · ")[0].split("、")
        active.external = {
            key for key, label in SOURCE_NAMES.items() if key != "content" and label in sources
        }
    elif line.startswith("  - **待核对** · "):
        # 空白 To Do 等只提供入口，不是旧主日期的依据。
        active.external = {
            key for key in active.external if f"{SOURCE_NAMES[key]} 的日期待确认" not in line
        }
        # 旧冲突行没有主时刻，只能逐来源读结构化提示，不解析公告或评分原文。
        if active.conflict:
            for key in active.external:
                for stamp, clock in conflict_dates(line, key):
                    if clock:
                        clocks = active.conflict_clocks
                        clocks[key, stamp] = max(clocks.get((key, stamp), 0), len(clock))
    elif line.startswith("  - 时间原文 · "):
        active.excerpt = line.removeprefix("  - 时间原文 · ")
    elif line.startswith(("  - [ ] ", "  - [x] ", "  - [X] ")):
        active.delivery.append(line[len("  - [ ] ") :])
    elif line.startswith("    - "):
        active.rules += 1


def parse_pending_content(markdown: str) -> dict[str, dict[str, PendingContent]]:
    """只读生成区内未勾选的主任务，已勾选的子步骤仍参与日期核对。"""
    pending: dict[str, dict[str, PendingContent]] = {}
    active = None
    for line in managed_content(markdown).splitlines():
        if not line.startswith("  "):
            active = None
            if line.startswith("- [ ] ") and (match := CONTENT_MARK.search(line.rstrip())):
                active = PendingContent(
                    conflict="截止时间冲突，日期仅供排序" in line,
                    window=bool(
                        re.match(r"- \[ \] \*\*\d{4}-\d\d-\d\d 至 \d{4}-\d\d-\d\d\*\*", line)
                    ),
                )
                if day := re.match(r"- \[ \] \*\*(\d{4}-\d\d-\d\d)\*\*", line):
                    try:
                        active.day = date.fromisoformat(day[1])
                        if relative := RELATIVE_TIME_RE.search(line):
                            active.clock = extract_time(relative[0])
                    except ValueError:
                        active.day = None
                pending.setdefault(match[1], {})[match[2]] = active
        elif active is not None:
            _read_detail(active, line)
    return pending
