"""渲染待办正文，提供命令行和清单共用的日期、标题与排序规则。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta

from bb_sync.blackboard.models import BASE, Course, DueItem, EventChange
from bb_sync.core.deadline_time import SOURCE_NAMES
from bb_sync.core.due_format import (
    CHECK_REVIEW,
    UPDATE_LINE_PREFIX,
    check_key,
    content_marker,
    course_and_title,
    escape_markdown,
)
from bb_sync.core.due_identity import EVENT_KINDS, KIND_LABELS, task_title
from bb_sync.core.due_merge import conflict_count

#: 分组顺序就是学生处理任务的优先级；「已过期事件」只是留档回看，所以排最后。
_BUCKET_LABELS = {
    "conflict": "截止时间冲突，请优先核对",
    "overdue": "已逾期",
    "window": "交付区间内",
    "today": "今天",
    "tomorrow": "明天",
    "next_7_days": "未来 7 天",
    "future": "之后",
    "unknown": "日期未知",
    "past_content": "日期已过，提交状态待核实",
    "past_events": "已过期事件",
}


def _is_past_event(item: DueItem, today: date) -> bool:
    """公告里的一次性事件（测验 / 考试）日期已过：它只能回看，没法再「做」。

    与 ``overdue`` 的区别：To Do 模块的逾期任务意味着「还没交」，仍然要行动；
    考完的测验 / 考试已是历史，混进待办里只会淹没真正要做的事。
    """
    return item.kind in EVENT_KINDS and item.due_date is not None and item.due_date < today


def display_date(item: DueItem) -> str:
    """保留老师给出的交付区间，不把起止日期之一当作精确截止日。"""
    if item.due_date is not None:
        return item.due_date.isoformat()
    if item.due_window:
        return f"{item.due_window[0]} 至 {item.due_window[1]}"
    return "日期未知"


def _first_date(item: DueItem) -> date | None:
    """没有单一截止日时按最早可能交付日排序。"""
    return item.due_date or (item.due_window[0] if item.due_window else None)


def _bucket(item: DueItem, today: date) -> str:
    """按剩余时间归类，日期已过的 Content 项不能据此断定尚未提交。"""
    if item.date_conflict:
        return "conflict"
    first = _first_date(item)
    if first is None:
        return "unknown"
    if _is_past_event(item, today):
        return "past_events"
    if not item.due_date and item.due_window and first <= today <= item.due_window[1]:
        return "window"
    if first < today:
        return (
            "past_content"
            if any(s in item.sources for s in ("grades", "content", "announcement"))
            else "overdue"
        )
    if first == today:
        return "today"
    if first == today + timedelta(days=1):
        return "tomorrow"
    if first <= today + timedelta(days=7):
        return "next_7_days"
    return "future"


def relative_due(item: DueItem, today: date) -> str:
    """生成截止日期旁的中文提示。"""
    if item.due_date is None:
        if item.due_window:
            start, end = item.due_window
            if today < start:
                return f"距最早交付日还有 {(start - today).days} 天"
            return "交付区间内" if today <= end else "交付区间已过"
        return item.due_text or "日期未知"
    delta = (item.due_date - today).days
    if delta < 0:
        if item.kind in EVENT_KINDS or any(
            s in item.sources for s in ("grades", "content", "announcement")
        ):
            return f"已过 {-delta} 天"
        return f"逾期 {-delta} 天"
    if delta == 0:
        return "今天"
    if delta == 1:
        return "明天"
    return f"还有 {delta} 天"


def _sort_key(item: DueItem) -> tuple[date, str, str]:
    return (_first_date(item) or date.max, item.course_label, item.title)


def sort_due_items(items: list[DueItem]) -> list[DueItem]:
    """按截止日期、课程和任务名返回稳定排序的新列表。"""
    return sorted(items, key=_sort_key)


def display_title(item: DueItem) -> str:
    """待办在人读输出里的标题：有来源分歧时附上公告里的另一种叫法。

    ``due.md`` 与终端的待办明细共用这一个函数，两处措辞不会走偏。
    """
    if not item.aliases:
        return item.title
    return f"{item.title}（公告称 {'、'.join(item.aliases)}）"


def _content_details(item: DueItem, marker: str, done: Collection[str]) -> list[str]:
    """只链接当前课程的 Content 列表页。原始第三方入口可能包含临时参数。"""
    link = item.source_url
    prefix = (
        f"{BASE}/webapps/blackboard/content/listContent.jsp?course_id={item.course_id}&content_id="
    )
    label = "Content"
    if re.fullmatch(r"_\d+_1", item.course_id) and re.fullmatch(
        re.escape(prefix) + r"_\d+_1", link
    ):
        label = f"[Content]({link})"
    if item.provider == "veriguide":
        label += "（VeriGuide）"
    labels = {**SOURCE_NAMES, "content": label}
    sources = "、".join(labels[key] for key in item.sources if key in labels)
    lines = []
    for step in item.deliverables:
        text = escape_markdown(step)
        box = "[x]" if marker and f"{marker} {text}" in done else "[ ]"
        lines.append(f"  - {box} {text}")
    lines.append(f"  - 来源 · {sources} · 提交状态未核实")
    if item.content_due_text and item.content_due_text not in item.deliverables:
        lines.append("  - 时间原文 · " + escape_markdown(item.content_due_text))
    elif (
        item.due_date and not item.content_due_text and item.due_text and not item.deadline_evidence
    ):
        origin = "To Do" if "todo" in item.sources else "公告"
        lines.append(f"  - 日期来自{origin} · " + escape_markdown(item.due_text))
    if item.due_date and item.due_window:
        lines.append(f"  - Content 交付区间 · {item.due_window[0]} 至 {item.due_window[1]}")
    if item.requirements:
        lines.append("  - 要求")
        lines.extend(f"    - {escape_markdown(rule)}" for rule in item.requirements)

    return lines


def _group_items(items: list[DueItem], day: date) -> dict[str, list[DueItem]]:
    grouped: dict[str, list[DueItem]] = defaultdict(list)
    for item in items:
        grouped[_bucket(item, day)].append(item)
    for bucket_items in grouped.values():
        bucket_items.sort(key=_sort_key)
    return grouped


def _header(
    courses: list[Course],
    items: list[DueItem],
    day: date,
    generated: datetime,
    *,
    past_events: int,
    failed: int,
) -> list[str]:
    # 过期事件单独成区，汇总行也不把它算进「待办」，否则「测验 2 项」里混着考完的。
    kind_counts = Counter(
        item.kind
        for item in items
        if not _is_past_event(item, day) and ("announcement" in item.sources or not item.sources)
    )
    # 只统计公告整理出的待办，按 KIND_LABELS 的固定顺序列出（测验 → 考试）。
    announcement_parts = [
        f"{label} {kind_counts[kind]} 项"
        for kind, label in KIND_LABELS.items()
        if kind_counts[kind]
    ]
    lines = [
        "# Blackboard 待办",
        "",
        f"{UPDATE_LINE_PREFIX}{generated.strftime('%Y-%m-%d %H:%M')}（本地时间）",
        f"> 已检查 {len(courses)} 门课程，发现 {len(items) - past_events} 项待办，按优先级和截止日期排列。",
    ]
    if announcement_parts:
        lines.append(f"> 其中公告里的{'、'.join(announcement_parts)}已一并作为待办列出。")
    if count := sum("content" in item.sources for item in items):
        lines.append(f"> 其中 {count} 项有 Content 来源。勾选仅记录个人进度，不代表已提交。")
    if past_events:
        lines.append(f"> 另有 {past_events} 项公告里的测验/考试日期已过，列在最后仅供回看。")
    if failed:
        lines.append(f"> 注意：{failed} 门课程抓取失败，结果可能不完整。")
    if items:
        lines.append("> 完成一项就在前面打勾（`- [ ]` → `- [x]`），下次同步会保留完成状态。")
    if conflict_count(items):
        lines.append(
            "> 括号里的「公告称 …」表示 To Do 名称与公告写法对不上，两个名字都来自 Blackboard。"
        )
    lines.append("")
    return lines


def _event_lines(
    courses: list[Course], event_changes: Mapping[str, Collection[EventChange]]
) -> list[str]:
    lines = ["## 测验与考试变更", ""]
    for course in courses:
        label = escape_markdown(course.code or course.title)
        for change in event_changes.get(course.bb_id, ()):
            old = str(change.old_date or "原日期未注明")
            new = "已取消" if change.cancelled else str(change.new_date or "新日期待确认")
            lines.append(
                f"- {label} · {escape_markdown(change.title)} · {old} → {new}"
                f" · {escape_markdown(change.text)}"
            )
    lines.append("")
    return lines


def _evidence_lines(item: DueItem) -> list[str]:
    lines: list[str] = []
    if item.review_reasons:
        lines.append("  - **待核对** · " + "，".join(map(escape_markdown, item.review_reasons)))
    for e in item.deadline_evidence:
        if (
            item.date_conflict
            or (e.source == "todo" and item.needs_review)
            or e.source in ("grades", "detail", "columns", "announcement")
        ):
            lines.append(f"  - {SOURCE_NAMES[e.source]} · {escape_markdown(e.display_text)}")
    return lines


def _task_lines(item: DueItem, day: date, done: Collection[str]) -> list[str]:
    due = display_date(item)
    marker = content_marker(item)
    checked = check_key(item) in done
    box = "[x]" if checked else "[ ]"
    relative = escape_markdown(relative_due(item, day))
    if item.date_conflict:
        relative = "截止时间冲突，日期仅供排序"
    elif item.due_time:
        relative = f"{item.due_time} · {relative}"
    if item.year_unverified:
        relative = f"年份为推断 · {relative}"
    suffix = f"（{relative}）" if relative != due else ""
    label = course_and_title(item, display_title(item))
    lines = [f"- {box} **{due}**{suffix} — {label}" + (f" {marker}" if marker else "")]
    if "content" in item.sources:
        lines.extend(_content_details(item, marker, done))
    elif "grades" in item.sources:
        lines.append("  - 来源 · " + "、".join(SOURCE_NAMES[key] for key in item.sources))
    lines.extend(_evidence_lines(item))
    return lines


def _task_sections(
    grouped: dict[str, list[DueItem]], day: date, done: Collection[str]
) -> list[str]:
    lines: list[str] = []
    for bucket, label in _BUCKET_LABELS.items():
        bucket_items = grouped.get(bucket, [])
        if not bucket_items:
            continue
        lines.extend([f"## {label}（{len(bucket_items)}）", ""])
        for item in bucket_items:
            lines.extend(_task_lines(item, day, done))
        lines.append("")
    return lines


def build_due_markdown(
    courses: list[Course],
    items: list[DueItem],
    *,
    failed: int = 0,
    today: date | None = None,
    generated_at: datetime | None = None,
    done: Collection[str] = (),
    completed: Collection[tuple[str, str]] = (),
    event_changes: Mapping[str, Collection[EventChange]] | None = None,
) -> str:
    """生成全局 ``due.md`` 文本。

    输出按交付日期、区间和来源分组，日期已过的 Content 任务单独列出；
    同一分组内再按日期、课程和任务名稳定排序。

    ``done`` 只接收已核对的签名。旧接口的 ``completed`` 仅含课程代码和标题，
    不足以确定学期，保留未勾选并提示核对。
    """
    if completed:
        names = {(code, task_title(title)) for code, title in completed}
        items = [
            replace(t, review_reasons=(*t.review_reasons, CHECK_REVIEW))
            if (t.course_code, task_title(t.title)) in names and check_key(t) not in done
            else t
            for t in items
        ]
    day = today or date.today()
    generated = generated_at or datetime.now().astimezone()
    grouped = _group_items(items, day)
    lines = _header(
        courses,
        items,
        day,
        generated,
        past_events=len(grouped.get("past_events", ())),
        failed=failed,
    )
    if event_changes:
        lines.extend(_event_lines(courses, event_changes))

    if items:
        lines.extend(_task_sections(grouped, day, done))
    elif failed:
        lines.extend(["本次未读取到待办，但由于部分课程抓取失败，结果可能不完整。", ""])
    elif event_changes:
        lines.extend(["请核对以上变更，当前没有其他待办。", ""])
    else:
        lines.extend(["## Congratulations! 🎉", "", "当前没有待办事项。", ""])
    return "\n".join(lines)
