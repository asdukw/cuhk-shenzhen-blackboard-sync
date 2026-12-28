"""评分列只替代有独立证据的详情读取，不按标题关联，也不生成新作业。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from bb_sync.blackboard.columns import GradeColumn
from bb_sync.blackboard.models import DeadlineEvidence, DueItem
from bb_sync.core.deadline_time import resolve_deadline


@dataclass
class ColumnPlan:
    status: str = "skipped"
    dates: int = 0
    notes: list[str] = field(default_factory=list)
    ready: dict[str, DeadlineEvidence] = field(default_factory=dict)
    conflicts: dict[str, DeadlineEvidence] = field(default_factory=dict)
    matched: dict[str, DeadlineEvidence] = field(default_factory=dict)
    unmatched: list[GradeColumn] = field(default_factory=list)


def plan_columns(native: list[DueItem], rows: list[GradeColumn], grade_dates: int) -> ColumnPlan:
    """入参均已限定在同一课程。只有读全且归属明确的评分列才能跳过详情。"""
    dated = [row for row in rows if row.due_at is not None]
    plan = ColumnPlan(status="ok", dates=len(dated))
    counts = Counter(item.content_id for item in native)
    column_counts = Counter(row.content_id for row in rows if row.content_id)
    indexed = {row.content_id: row for row in rows if row.content_id}
    plan.unmatched = [row for row in dated if row.content_id and row.content_id not in counts]
    if (
        any(n != 1 for n in counts.values())
        or any(n != 1 for n in column_counts.values())
        or len(dated) != grade_dates
        or plan.unmatched
        or any(not row.content_id for row in dated)
    ):
        plan.status = "inconsistent"
        plan.notes.append("评分列与原生入口或 My Grades 的日期数量、归属不一致，逐项读详情")
        for row in plan.unmatched:
            plan.notes.append(
                f"评分列 {row.column_id} 未找到原生入口 {row.content_id}（{row.raw}）"
            )

    # 整课停用加速时仍要核对能唯一关联的记录，避免遗漏其他作业的截止时间冲突。
    for item in native:
        key = item.content_id
        if counts[key] != 1 or column_counts[key] > 1:
            continue
        row = indexed.get(key)
        if row is None or row.due_at is None:
            plan.notes.append(f"{key} 缺少评分列或系统截止时间")
            continue
        stamp = row.due_at

        # 接口整分的 :00 可能是自动补零。非整分保留到秒，供正文和详情分别核对。
        subminute = bool(stamp.second or stamp.microsecond)
        clock = stamp.strftime("%H:%M:%S" if subminute else "%H:%M")
        record = DeadlineEvidence("columns", stamp.date(), row.raw, clock)
        plan.matched[key] = record
        compared = resolve_deadline(item, record)
        if compared.date_conflict:
            plan.conflicts[key] = record
            plan.notes.append(f"{key} 评分列与其他来源日期或时刻不一致（{row.raw}）")
            continue
        grades = [e for e in item.deadline_evidence if e.source == "grades"]
        if (
            len(grades) != 1
            or not grades[0].day
            or item.needs_review
            or compared.needs_review
            or item.date_conflict
        ):
            plan.notes.append(f"{key} 缺少独立日期或已有待核对项")
        elif subminute or any(
            len(e.time) > 5 and e.time != clock + ":00" for e in item.deadline_evidence
        ):
            plan.notes.append(f"{key} 需核对秒级时间（{row.raw}）")
        elif plan.status == "ok":
            plan.ready[key] = record
    return plan
